"""A person's own tool rules: tools they want asked about first, or switched off, in every chat of theirs.

A person's rule only tightens what the admin set (F6): it may deny or ask first, never allow; the API refuses
an ``allow`` and the gateway's database refuses one too (``ck_tool_rule_user``). The gateway reads a
person's rules with the tenant's on every call (``governance.ToolRules.for_tenant``), so a rule holds for
the next call. Who it is for comes from the sign-in, never from the request (ASVS 5.0 V8.2.1); each change
is audited (ASVS 5.0 V16.2.1).

A person's rule is stored with ``tenant_id`` ``user:<their id>`` (gateway ``ck_tool_rule_user_tenant``), a
value no tenant has: 0.7.4.1 reads rules by tenant alone, so run against this database it never takes one
person's rule for an admin's rule of the whole tenant. The gateway reads a person's rules by ``scope`` and
``user_id``.
"""

from __future__ import annotations

import json
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.audit_dao import AuditDAO
from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.containers import AuditResult
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.tool_patterns import check_pattern

router = APIRouter(prefix="/users/me/tool-rules", tags=["users"])

#: The rules one person may keep: enough for any real list, and a bound on what each call reads.
MAX_RULES = 100
_COLUMNS = "id, tool_pattern, action, agent_id, created_at, updated_at"

Me = Annotated[User, Depends(current_active_user)]
Backend = Annotated[AsyncSession, Depends(get_db_session)]


class MyToolRuleIn(BaseModel):
    """A rule of one's own: a tool name or glob, and ask first or deny; optionally for one agent only."""

    tool_pattern: str = Field(min_length=1, max_length=256)
    #: Never ``allow``: a person's rule only tightens what the admin set.
    action: Literal["deny", "approval_required"]
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("tool_pattern")
    @classmethod
    def _pattern(cls, value: str) -> str:
        return check_pattern(value)

    @field_validator("action", mode="before")
    @classmethod
    def _never_allow(cls, action: object) -> object:
        if action == "allow":
            msg = "Your own rules ask first or switch a tool off; only an administrator can allow a tool."
            raise ValueError(msg)
        return action


def _gateway(request: Request) -> Any:
    factory = getattr(request.app.state, "llm_graph_trace_session_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Gateway DB is not configured.",
        )
    return factory


def _row(row: Any) -> dict[str, Any]:
    out = dict(row._mapping)  # noqa: SLF001
    out["id"] = str(out["id"])
    for key in ("created_at", "updated_at"):
        out[key] = out[key].isoformat() if out.get(key) else None
    return out


async def _audit(session: AsyncSession, me: User, action: str, rule_id: str, *, old: Any, new: Any) -> None:
    await AuditDAO(session).log(
        action=action, target_type="user_tool_rule", target_id=rule_id, result=AuditResult.ALLOW,
        actor_id=me.id,
        metadata_json=json.dumps({"user_id": str(me.id), "old": old, "new": new}, default=str),
    )


@router.get("", name="my_tool_rules")
async def list_my_tool_rules(request: Request, me: Me) -> dict[str, Any]:
    """The signed-in person's own rules, newest last."""
    async with _gateway(request)() as db:
        rows = await db.execute(
            text(
                f"SELECT {_COLUMNS} FROM llm_gateway_tool_rule "  # noqa: S608 - fixed column list
                "WHERE scope = 'user' AND user_id = :user_id ORDER BY created_at",
            ),
            {"user_id": str(me.id)},
        )
        return {"data": [_row(r) for r in rows]}


@router.post("", name="my_tool_rule_create", status_code=status.HTTP_201_CREATED)
async def create_my_tool_rule(
    body: MyToolRuleIn, request: Request, me: Me, session: Backend,
) -> dict[str, Any]:
    """Add a rule of one's own; audited. 409 past :data:`MAX_RULES`."""
    async with _gateway(request)() as db:
        held = (await db.execute(
            text("SELECT count(*) FROM llm_gateway_tool_rule WHERE scope = 'user' AND user_id = :user_id"),
            {"user_id": str(me.id)},
        )).scalar_one()
        if held >= MAX_RULES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=f"At most {MAX_RULES} rules of your own.",
            )
        row = (await db.execute(
            text(
                "INSERT INTO llm_gateway_tool_rule "  # noqa: S608 - fixed column list
                "(id, tenant_id, name, tool_pattern, action, message, category, priority, enabled, scope, "
                "user_id, agent_id, created_by, updated_by, created_at, updated_at) VALUES (:id, :tenant_id, "
                ":tool_pattern, :tool_pattern, :action, '', 'user_tool_rule', 100, true, 'user', :user_id, "
                f":agent_id, :user_id, :user_id, NOW(), NOW()) RETURNING {_COLUMNS}",
            ),
            {"id": uuid.uuid4(), "tenant_id": f"user:{me.id}", "user_id": str(me.id), **body.model_dump()},
        )).one()
        await db.commit()
        made = _row(row)
    await _audit(session, me, "governance.user_tool_rule.create", made["id"], old=None, new=made)
    return made


@router.delete("/{rule_id}", name="my_tool_rule_delete", status_code=status.HTTP_204_NO_CONTENT)
async def delete_my_tool_rule(rule_id: uuid.UUID, request: Request, me: Me, session: Backend) -> None:
    """Remove a rule of one's own; another person's or an admin's is not found. Audited."""
    async with _gateway(request)() as db:
        row = (await db.execute(
            text(
                "DELETE FROM llm_gateway_tool_rule "  # noqa: S608 - fixed column list
                f"WHERE id = :id AND scope = 'user' AND user_id = :user_id RETURNING {_COLUMNS}",
            ),
            {"id": rule_id, "user_id": str(me.id)},
        )).one_or_none()
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such rule.")
        await db.commit()
    await _audit(session, me, "governance.user_tool_rule.delete", str(rule_id), old=_row(row), new=None)
