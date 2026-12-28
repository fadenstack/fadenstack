"""A person's own tool rules: tools they want asked about first, or switched off, in every chat of theirs.

A person's rule only tightens what the admin set (F6): it may deny or ask first, never allow; the API refuses
an ``allow`` and the gateway's database refuses one too (``ck_tool_rule_user``). The gateway reads a
person's rules with the tenant's on every call (``governance.ToolRules.for_tenant``), so a rule holds for
the next call. Who it is for comes from the sign-in, never from the request (ASVS 5.0 V8.2.1); each change
is audited (ASVS 5.0 V16.2.1).

Each change is audited before it is committed, and a commit that fails leaves the real outcome on file
(``services/tool_rule_audit.py``, as for the admins' rules: F11).

A person's rule is stored with ``tenant_id`` ``user:<their id>`` (gateway ``ck_tool_rule_user_tenant``), a
value no tenant may have (``tool_patterns.check_tenant_id``): 0.7.4.1 reads rules by tenant alone, so run
against this database it never takes one person's rule for an admin's rule of the whole tenant. The gateway
reads a person's rules by ``scope`` and ``user_id``.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.agents_dao import AgentsDAO
from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.api_tokens import ACCOUNT_TENANT
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services import tool_rule_audit
from faden_backend.services.agents import access
from faden_backend.services.tool_patterns import PERSON_TENANT_PREFIX, check_pattern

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


async def _mine(db: Any, me: User, rule_id: uuid.UUID) -> dict[str, Any] | None:
    """*me*'s own rule by id; ``None`` for no rule, another person's or an admin's."""
    row = (await db.execute(
        text(
            f"SELECT {_COLUMNS} FROM llm_gateway_tool_rule "  # noqa: S608 - fixed column list
            "WHERE id = :id AND scope = 'user' AND user_id = :user_id",
        ),
        {"id": rule_id, "user_id": str(me.id)},
    )).one_or_none()
    return _row(row) if row is not None else None


async def _audited(
    db: Any, session: AsyncSession, me: User, action: str, rule_id: uuid.UUID, *, old: Any, new: Any,
) -> None:
    """The entry first, then the commit; a failed commit's outcome on file (``tool_rule_audit.commit``)."""
    change = tool_rule_audit.Change(
        actor_id=me.id, action=action, target_type="user_tool_rule", target_id=str(rule_id),
        metadata={"user_id": str(me.id), "old": old, "new": new},
    )
    await tool_rule_audit.commit(
        db, session, change, read_back=lambda fresh: _mine(fresh, me, rule_id), new=new,
    )


async def _my_agent(session: AsyncSession, me: User, ref: str | None) -> str | None:
    """The agent a person's rule holds for, as the gateway compares it: the agent's id, in lower case.

    By its slug or id, in any case; only an agent the person may use. One they may not use, or one that does
    not exist, is refused alike: a rule bound to it would match nothing (ASVS 5.0 V2.2.1).
    """
    if ref is None:
        return None
    dao = AgentsDAO(session)
    agent = await dao.get(ACCOUNT_TENANT, ref.strip())
    if agent is None or not (await access.decide(dao, agent, me)).allowed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="No agent you use by that slug or ID. Leave the agent empty for all your agents.",
        )
    return str(agent.id)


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
    """Add a rule of one's own; audited before it is committed. 409 past :data:`MAX_RULES`.

    A lock per person, held to the commit, makes two adds at once take turns, so the count holds.
    """
    agent_id = await _my_agent(session, me, body.agent_id)
    async with _gateway(request)() as db:
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"user_tool_rule:{me.id}"},
        )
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
            {
                "id": uuid.uuid4(), "tenant_id": f"{PERSON_TENANT_PREFIX}{me.id}", "user_id": str(me.id),
                **body.model_dump(), "agent_id": agent_id,
            },
        )).one()
        made = _row(row)
        # The entry first: when it cannot be written, the rule is not committed (F11).
        await _audited(db, session, me, "governance.user_tool_rule.create", uuid.UUID(made["id"]), old=None,
                       new=made)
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
        # The entry first: when it cannot be written, the rule stays (F11).
        await _audited(db, session, me, "governance.user_tool_rule.delete", rule_id, old=_row(row), new=None)
