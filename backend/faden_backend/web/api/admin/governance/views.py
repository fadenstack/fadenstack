"""Governance for admins: tool rules, tool classes, the decisions checks made, and the grants running.

What ran under a grant (its calls, with their places, arguments and results, which the gateway decrypts for the
read) is for holders of the role ``approvals_auditor`` only, whatever else they are, and each read is in the
audit trail (sdk/09 L-64, L-65).

All live in the gateway's database (``llm_gateway_tool_rule``,
``llm_gateway_policy_decision``, ``approval_grant``). The gateway reads the tool rules on every call, so a
rule changed holds for the next call; it reads the tool classes at most 30 s old.

Each change to tool rules, tool classes or accepted SDK tools is audited before it is committed in the
gateway's database (:func:`_audited`, ``services/tool_rule_audit.py``): no change goes live without its entry,
and a commit that fails leaves the real outcome on file (F11, ASVS 5.0 V16.2.1). Whoever holds
``governance.tools`` without being a superuser works in this server's tenant only (:func:`_own_tenant`); no
tenant is named ``user:...``, where people's own rules are kept (``tool_patterns.check_tenant_id``).

A rule's ``message`` is what users are told; its ``name`` is for admins. The
decision log holds no text: a refused prompt or answer shows as an HMAC
under the tenant's key, which says "the same text again" and nothing more.
The policy's name in a decision (the auditor's view) is EE.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.agents_dao import AgentsDAO
from faden_backend.db.dao.audit_dao import AuditDAO
from faden_backend.db.dao.rbac_dao import APPROVALS_EVIDENCE_AUDIT, RbacDAO
from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.api_tokens import ACCOUNT_TENANT
from faden_backend.db.models.containers import AuditResult
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services import tool_defaults, tool_rule_audit
from faden_backend.services.agents import sdk_tools
from faden_backend.services.tool_patterns import check_allow_pattern, check_pattern, check_tenant_id
from faden_backend.settings import settings
from faden_backend.web.api.admin.dependencies import require_superuser
from faden_backend.web.api.rbac import require_permission

router = APIRouter()
logger = logging.getLogger(__name__)

Admin = Annotated[User, Depends(require_superuser)]
#: Tool classes and the SDK tools an admin accepts: checked on every request (ASVS 5.0 V8.2.1). Superusers
#: pass; anyone else needs the permission through a role, and no role holds it unless an admin grants it.
ToolsReader = Annotated[User, Depends(require_permission("governance.tools", "read"))]
ToolsWriter = Annotated[User, Depends(require_permission("governance.tools", "write"))]
Backend = Annotated[AsyncSession, Depends(get_db_session)]


def _change(
    actor: User, action: str, *, target: tuple[str, str], tenant_id: str, old: dict[str, Any] | None,
    new: dict[str, Any] | None,
) -> tool_rule_audit.Change:
    """An audit entry for a change to how tools are classified or allowed: who, when, which, old and new.

    Each entry carries what an investigation needs: when, where (the tenant), who and what changed (ASVS 5.0
    V16.2.1).
    """
    return tool_rule_audit.Change(
        actor_id=actor.id, action=action, target_type=target[0], target_id=target[1],
        metadata={"tenant_id": tenant_id, "old": old, "new": new},
    )


async def _audited(
    db: Any, session: AsyncSession, actor: User, action: str, *, target: tuple[str, str], tenant_id: str,
    old: dict[str, Any] | None, new: dict[str, Any] | None, read_back: tool_rule_audit.ReadBack,
) -> None:
    """Write the change's audit entry, then commit the change in the gateway's database (F11).

    ``tool_rule_audit.commit``: when the entry cannot be written, nothing is committed; when the commit fails
    after it, *read_back* tells whether the change holds, and a second entry says so when it does not.
    """
    await tool_rule_audit.commit(
        db, session, _change(actor, action, target=target, tenant_id=tenant_id, old=old, new=new),
        read_back=read_back, new=new,
    )


def _own_tenant(actor: User, tenant_id: str) -> str:
    """*tenant_id*, when *actor* may work in it: a superuser in any, anyone else in this server's only.

    The routes take the tenant from the request; a role that holds ``governance.tools`` does not reach another
    tenant's rules with it (F2, ASVS 5.0 V8.2.1).
    """
    if not actor.is_superuser and tenant_id != ACCOUNT_TENANT:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your tenant.")
    return tenant_id


async def _rule_agent(session: AsyncSession, tenant_id: str, ref: str | None) -> str | None:
    """The agent a rule holds for, as the gateway compares it: the agent's id, in lower case.

    The admin may name the agent by its slug or its id, in any case. An agent the tenant does not have is
    refused: a rule bound to it would match no request, and a deny would protect nothing (ASVS 5.0 V2.2.1).
    """
    if ref is None:
        return None
    agent = await AgentsDAO(session).get(tenant_id, ref.strip())
    if agent is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="No agent by that slug or ID. Leave the agent empty for every agent.",
        )
    return str(agent.id)


class ToolRuleIn(BaseModel):
    """A tool rule, as an admin writes it: deny, "Ask first", or allow.

    The gateway decides with it (``tool_classes.permit``, ``governance.ToolRuleCheck``): a matching deny
    wins, then "Ask first", whatever the priority. An ``allow`` lets a read or write tool run without the
    tool mode's question, the open-world question below Auto included; it never shows a tool the mode hides,
    never lifts the question for a destructive or unknown tool outside a Bypass grant, and never an agent
    author's.
    """

    tenant_id: str = Field(default="default", max_length=128)
    name: str = Field(min_length=1, max_length=256)
    #: A glob over tool names: ``mcp.github.*``, ``own-planner__add_task`` (``services/tool_patterns.py``).
    tool_pattern: str = Field(min_length=1, max_length=256)
    action: Literal["deny", "approval_required", "allow"]
    #: What the user is told (the gateway adds which rule it is).
    message: str = Field(min_length=1, max_length=2000)
    category: str = Field(default="tool_rule", max_length=64)
    #: Orders rules of the same action (the first gives the message); a matching deny wins over
    #: "Ask first", whatever the priority.
    priority: int = Field(default=100, ge=0, le=100_000)
    enabled: bool = True
    #: The rule holds for this agent only; ``None``: for every agent and plain chats.
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("tool_pattern")
    @classmethod
    def _pattern(cls, value: str) -> str:
        return check_pattern(value)

    @field_validator("tenant_id")
    @classmethod
    def _tenant(cls, value: str) -> str:
        return check_tenant_id(value)

    @model_validator(mode="after")
    def _named_allow(self) -> ToolRuleIn:
        """An ``allow`` names its tools: one for nearly every tool would lift every read and write ask."""
        if self.action == "allow":
            check_allow_pattern(self.tool_pattern)
        return self


def _gateway(request: Request) -> Any:
    factory = getattr(request.app.state, "llm_graph_trace_session_factory", None)
    if factory is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Gateway DB is not configured.",
        )
    return factory


_RULE_COLUMNS = (
    "id, tenant_id, name, tool_pattern, action, message, category, priority, enabled, agent_id, "
    "disabled_reason, created_by, updated_by, created_at, updated_at"
)


def _rule(row: Any) -> dict[str, Any]:
    out = dict(row._mapping)  # noqa: SLF001
    out["id"] = str(out["id"])
    for key in ("created_at", "updated_at"):
        out[key] = out[key].isoformat() if out.get(key) else None
    return out


def _tool_rule(row: Any) -> dict[str, Any]:
    """A rule as the console gets it; ``disabled_reason`` ``legacy_allow``: an allow the upgrade put off."""
    return _rule(row)


async def _admin_rule(db: Any, rule_id: uuid.UUID) -> dict[str, Any] | None:
    """An admin's rule by id; ``None`` for no rule or a person's own (not the admin API's to change)."""
    row = (await db.execute(
        text(
            f"SELECT {_RULE_COLUMNS} FROM llm_gateway_tool_rule "  # noqa: S608 - fixed column list
            "WHERE id = :id AND scope = 'tenant'",
        ),
        {"id": rule_id},
    )).one_or_none()
    return _tool_rule(row) if row is not None else None


@router.get("/tool-rules", name="governance_tool_rules")
async def list_tool_rules(
    request: Request, admin: ToolsReader, tenant_id: str = "default",
) -> dict[str, Any]:
    """The tenant's admin rules, by priority. People's own rules are theirs, and not listed here."""
    _own_tenant(admin, tenant_id)
    async with _gateway(request)() as db:
        rows = await db.execute(
            text(
                f"SELECT {_RULE_COLUMNS} FROM llm_gateway_tool_rule "  # noqa: S608 - fixed column list
                "WHERE tenant_id = :tenant_id AND scope = 'tenant' ORDER BY priority, created_at",
            ),
            {"tenant_id": tenant_id},
        )
        return {"data": [_tool_rule(r) for r in rows]}


@router.post("/tool-rules", name="governance_tool_rule_create", status_code=status.HTTP_201_CREATED)
async def create_tool_rule(
    body: ToolRuleIn, request: Request, admin: ToolsWriter, session: Backend,
) -> dict[str, Any]:
    """Add a rule; audited. An agent named by slug or id is kept as its id."""
    _own_tenant(admin, body.tenant_id)
    agent_id = await _rule_agent(session, body.tenant_id, body.agent_id)
    async with _gateway(request)() as db:
        row = (await db.execute(
            text(
                "INSERT INTO llm_gateway_tool_rule "  # noqa: S608 - a fixed column list
                "(id, tenant_id, name, tool_pattern, action, message, category, priority, enabled, agent_id, "
                "scope, created_by, updated_by, created_at, updated_at) VALUES (:id, :tenant_id, :name, "
                ":tool_pattern, :action, :message, :category, :priority, :enabled, :agent_id, 'tenant', "
                f":actor, :actor, NOW(), NOW()) RETURNING {_RULE_COLUMNS}",
            ),
            {"id": uuid.uuid4(), **body.model_dump(), "agent_id": agent_id, "actor": str(admin.id)},
        )).one()
        made = _tool_rule(row)
        await _audited(db, session, admin, "governance.tool_rule.create", target=("tool_rule", made["id"]),
                       tenant_id=body.tenant_id, old=None, new=made,
                       read_back=lambda fresh: _admin_rule(fresh, uuid.UUID(made["id"])))
    return made


@router.put("/tool-rules/{rule_id}", name="governance_tool_rule_update")
async def update_tool_rule(
    rule_id: uuid.UUID, body: ToolRuleIn, request: Request, admin: ToolsWriter, session: Backend,
) -> dict[str, Any]:
    """Change a rule; audited. Switching one on clears why the system had switched it off."""
    _own_tenant(admin, body.tenant_id)
    agent_id = await _rule_agent(session, body.tenant_id, body.agent_id)
    async with _gateway(request)() as db:
        old = await _admin_rule(db, rule_id)
        if old is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such rule.")
        _own_tenant(admin, old["tenant_id"])
        row = (await db.execute(
            text(
                "UPDATE llm_gateway_tool_rule SET tenant_id = :tenant_id, name = :name, "  # noqa: S608
                "tool_pattern = :tool_pattern, action = :action, message = :message, category = :category, "
                "priority = :priority, enabled = :enabled, agent_id = :agent_id, updated_by = :actor, "
                "disabled_reason = CASE WHEN CAST(:enabled AS BOOLEAN) THEN NULL ELSE disabled_reason END, "
                "updated_at = NOW() "
                f"WHERE id = :id AND scope = 'tenant' RETURNING {_RULE_COLUMNS}",
            ),
            {"id": rule_id, **body.model_dump(), "agent_id": agent_id, "actor": str(admin.id)},
        )).one()
        new = _tool_rule(row)
        await _audited(db, session, admin, "governance.tool_rule.update", target=("tool_rule", str(rule_id)),
                       tenant_id=body.tenant_id, old=old, new=new,
                       read_back=lambda fresh: _admin_rule(fresh, rule_id))
    return new


@router.delete(
    "/tool-rules/{rule_id}", name="governance_tool_rule_delete", status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_tool_rule(
    rule_id: uuid.UUID, request: Request, admin: ToolsWriter, session: Backend,
) -> None:
    """Remove a rule; audited."""
    async with _gateway(request)() as db:
        old = await _admin_rule(db, rule_id)
        if old is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such rule.")
        _own_tenant(admin, old["tenant_id"])
        await db.execute(
            text("DELETE FROM llm_gateway_tool_rule WHERE id = :id AND scope = 'tenant'"), {"id": rule_id},
        )
        await _audited(db, session, admin, "governance.tool_rule.delete", target=("tool_rule", str(rule_id)),
                       tenant_id=old["tenant_id"], old=old, new=None,
                       read_back=lambda fresh: _admin_rule(fresh, rule_id))


class ToolClassIn(BaseModel):
    """What a tool does, as an admin says it (the classes: gateway ``services/gateway/tool_classes.py``)."""

    tenant_id: str = Field(default="default", max_length=128)
    #: A glob over tool names: ``mcp.github.*``, ``read_page`` (``services/tool_patterns.py``).
    tool_pattern: str = Field(min_length=1, max_length=256)
    #: ``annotations``: trust what these tools' MCP server says about them.
    tool_class: Literal["read", "write", "destructive", "annotations"]
    #: Reaches outside the organisation: below Auto, such a tool asks where the mode would run it.
    open_world: bool | None = None
    note: str | None = Field(default=None, max_length=2000)
    priority: int = Field(default=100, ge=0, le=100_000)

    @field_validator("tool_pattern")
    @classmethod
    def _pattern(cls, value: str) -> str:
        return check_pattern(value)

    @field_validator("tenant_id")
    @classmethod
    def _tenant(cls, value: str) -> str:
        return check_tenant_id(value)


#: ``origin``: ``admin`` (an admin's rule), ``default`` (core's seeded word on one of the SDKs' own tools) or
#: ``sdk`` (an SDK's tool an admin accepted for the agent ``agent_id``; ``declared_by``: the SDK that declared
#: it).
_CLASS_COLUMNS = (
    "id, tenant_id, tool_pattern, tool_class, open_world, note, priority, origin, agent_id, declared_by, "
    "created_by, updated_by, created_at, updated_at"
)


@router.post("/tool-classes/defaults", name="governance_tool_defaults_seed")
async def seed_tool_defaults(
    request: Request, admin: ToolsWriter, session: Backend, tenant_id: str = "default",
) -> dict[str, Any]:
    """Give the tenant core's defaults it was not given yet, as rows to change or delete; audited.

    The console asks for it when it opens the tool classes (``services/tool_defaults.py``); the gateway uses
    the same defaults from its code until then. A POST, so the cross-site request check covers it and no read
    writes anything (ASVS 5.0 V3.5.3). ``seeded``: whether the tenant got any now.
    """
    _own_tenant(admin, _named_tenant(tenant_id))
    async with _gateway(request)() as db:
        seeded = await tool_defaults.seed(db, tenant_id)
        if seeded:
            await _audited(db, session, admin, "governance.tool_defaults.seed",
                           target=("tool_defaults", tenant_id), tenant_id=tenant_id, old=None,
                           new={"version": tool_defaults.VERSION},
                           read_back=lambda fresh: _seed_marker(fresh, tenant_id))
    return {"seeded": seeded}


def _named_tenant(tenant_id: str) -> str:
    """*tenant_id* from the query, when a tenant may be named so (``check_tenant_id``); else 422."""
    try:
        return check_tenant_id(tenant_id)
    except ValueError as refused:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(refused)) from None


async def _seed_marker(db: Any, tenant_id: str) -> dict[str, Any] | None:
    """The version of core's defaults the tenant was given, as the seed's audit entry says it."""
    found = await db.execute(text(tool_defaults.SEEDED_SQL), {"tenant_id": tenant_id})
    version = found.scalar_one_or_none()
    return {"version": version} if version is not None else None


@router.get("/tool-classes", name="governance_tool_classes")
async def list_tool_classes(
    request: Request, admin: ToolsReader, tenant_id: str = "default",
) -> dict[str, Any]:
    """The tenant's classification rows by priority: the admin's rules, core's defaults, accepted SDK tools.

    The gateway tries the admin's rules first, then its own tools, the agent's contract, an SDK tool accepted
    for the agent, and core's default (``tool_classes.Classifier``). A tool none of them classifies is
    ``unknown``: it waits for the user in Ask, Auto and Bypass without a grant, and is hidden in Read only.

    Core's defaults show here once the tenant was given them (``POST .../tool-classes/defaults``).
    """
    _own_tenant(admin, tenant_id)
    async with _gateway(request)() as db:
        rows = await db.execute(
            text(
                f"SELECT {_CLASS_COLUMNS} FROM llm_gateway_tool_classification "  # noqa: S608 - fixed columns
                "WHERE tenant_id = :tenant_id ORDER BY priority, created_at",
            ),
            {"tenant_id": tenant_id},
        )
        return {"data": [_rule(r) for r in rows]}


async def _class_row(db: Any, rule_id: uuid.UUID) -> dict[str, Any] | None:
    row = (await db.execute(
        text(f"SELECT {_CLASS_COLUMNS} FROM llm_gateway_tool_classification WHERE id = :id"),  # noqa: S608
        {"id": rule_id},
    )).one_or_none()
    return _rule(row) if row is not None else None


@router.post("/tool-classes", name="governance_tool_class_create", status_code=status.HTTP_201_CREATED)
async def create_tool_class(
    body: ToolClassIn, request: Request, admin: ToolsWriter, session: Backend,
) -> dict[str, Any]:
    """Classify tools: an admin's rule (``origin`` ``admin``), tried before anything else."""
    _own_tenant(admin, body.tenant_id)
    async with _gateway(request)() as db:
        row = (await db.execute(
            text(
                "INSERT INTO llm_gateway_tool_classification "  # noqa: S608 - a fixed column list
                "(id, tenant_id, tool_pattern, tool_class, open_world, note, priority, origin, created_by, "
                "updated_by, created_at, updated_at) VALUES (:id, :tenant_id, :tool_pattern, :tool_class, "
                ":open_world, :note, :priority, 'admin', :by, :by, NOW(), NOW()) "
                f"RETURNING {_CLASS_COLUMNS}",
            ),
            {"id": uuid.uuid4(), "by": str(admin.id), **body.model_dump()},
        )).one()
        made = _rule(row)
        await _audited(db, session, admin, "governance.tool_class.create", target=("tool_class", made["id"]),
                       tenant_id=made["tenant_id"], old=None, new=made,
                       read_back=lambda fresh: _class_row(fresh, uuid.UUID(made["id"])))
    return made


@router.put("/tool-classes/{rule_id}", name="governance_tool_class_update")
async def update_tool_class(
    rule_id: uuid.UUID, body: ToolClassIn, request: Request, admin: ToolsWriter, session: Backend,
) -> dict[str, Any]:
    """Change a classification row.

    Core's default for an SDK tool whose name, class or open-world mark changes becomes the admin's rule
    (``origin`` ``admin``): it is then tried first, before the agent's contract. One whose note or priority
    alone changes stays core's default, in its place after the contract. An SDK tool accepted for an agent
    keeps its name and agent: only its class, open-world mark and note change (to give it another name, accept
    that one).
    """
    _own_tenant(admin, body.tenant_id)
    async with _gateway(request)() as db:
        old = await _class_row(db, rule_id)
        if old is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such rule.")
        _own_tenant(admin, old["tenant_id"])
        fields = body.model_dump()
        if old["origin"] == "sdk":
            if body.tool_pattern != old["tool_pattern"] or body.tenant_id != old["tenant_id"]:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="An accepted SDK tool keeps its name and tenant. Accept the other name instead.",
                )
            if body.tool_class == "annotations":
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="An SDK tool is read, write or destructive.",
                )
        same_word = all(
            fields[k] == old[k] for k in ("tenant_id", "tool_pattern", "tool_class", "open_world")
        )
        kept = old["origin"] == "sdk" or (old["origin"] == "default" and same_word)
        origin = old["origin"] if kept else "admin"
        row = (await db.execute(
            text(
                "UPDATE llm_gateway_tool_classification SET tenant_id = :tenant_id, "  # noqa: S608
                "tool_pattern = :tool_pattern, tool_class = :tool_class, open_world = :open_world, "
                "note = :note, priority = :priority, origin = :origin, updated_by = :by, "
                f"updated_at = NOW() WHERE id = :id RETURNING {_CLASS_COLUMNS}",
            ),
            {"id": rule_id, "origin": origin, "by": str(admin.id), **fields},
        )).one()
        new = _rule(row)
        await _audited(db, session, admin, "governance.tool_class.update", target=("tool_class", new["id"]),
                       tenant_id=new["tenant_id"], old=old, new=new,
                       read_back=lambda fresh: _class_row(fresh, rule_id))
    return new


@router.delete(
    "/tool-classes/{rule_id}", name="governance_tool_class_delete", status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_tool_class(
    rule_id: uuid.UUID, request: Request, admin: ToolsWriter, session: Backend,
) -> None:
    """Remove a classification row. Core's default deleted, the tool is unknown and is not seeded again."""
    async with _gateway(request)() as db:
        old = await _class_row(db, rule_id)
        if old is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such rule.")
        _own_tenant(admin, old["tenant_id"])
        await db.execute(text("DELETE FROM llm_gateway_tool_classification WHERE id = :id"), {"id": rule_id})
        await _audited(db, session, admin, "governance.tool_class.delete", target=("tool_class", old["id"]),
                       tenant_id=old["tenant_id"], old=old, new=None,
                       read_back=lambda fresh: _class_row(fresh, rule_id))


class SdkToolAccept(BaseModel):
    """An SDK's own tool an admin accepts for one agent, with the class that counts."""

    tenant_id: str = Field(default="default", max_length=128)
    agent_id: str = Field(min_length=1, max_length=128)
    #: The tool's exact name, as a current app's SDK declares it.
    name: str = Field(min_length=1, max_length=64)
    #: The admin's class, whatever the SDK proposed. To leave it unknown, accept nothing.
    tool_class: Literal["read", "write", "destructive"]
    open_world: bool | None = None

    @field_validator("name")
    @classmethod
    def _exact(cls, value: str) -> str:
        return check_pattern(value, exact=True)

    @field_validator("tenant_id")
    @classmethod
    def _tenant(cls, value: str) -> str:
        return check_tenant_id(value)


_SDK_ACCEPTED_SQL = (
    f"SELECT {_CLASS_COLUMNS} FROM llm_gateway_tool_classification "  # noqa: S608 - fixed columns
    "WHERE tenant_id = :tenant_id AND origin = 'sdk' ORDER BY agent_id, tool_pattern"
)


async def _sdk_review(db: Any, tenant_id: str) -> list[sdk_tools.SdkTool]:
    since = datetime.now(UTC) - timedelta(days=sdk_tools.CURRENT_DAYS)
    manifests = (await db.execute(
        text(sdk_tools.SDK_MANIFEST_SQL), {"tenant_id": tenant_id, "since": since},
    )).mappings().all()
    accepted = (await db.execute(text(_SDK_ACCEPTED_SQL), {"tenant_id": tenant_id})).mappings().all()
    holding = (await db.execute(text(tool_defaults.COVERING_SQL), {"tenant_id": tenant_id})).scalars().all()
    seeded = (await db.execute(text(tool_defaults.SEEDED_SQL), {"tenant_id": tenant_id})).scalar_one_or_none()
    return sdk_tools.review(manifests, accepted, tool_defaults.covered(holding, seeded))


@router.get("/sdk-tools", name="governance_sdk_tools")
async def list_sdk_tools(request: Request, admin: ToolsReader, tenant_id: str = "default") -> dict[str, Any]:
    """The SDKs' own tools the tenant's current apps declare, per agent, and the ones an admin accepted.

    A declaration is a proposal: it changes nothing until an admin accepts it (``POST .../sdk-tools/accept``).
    """
    _own_tenant(admin, tenant_id)
    async with _gateway(request)() as db:
        return {"data": [t.as_dict() for t in await _sdk_review(db, tenant_id)]}


@router.post("/sdk-tools/accept", name="governance_sdk_tool_accept")
async def accept_sdk_tool(
    body: SdkToolAccept, request: Request, admin: ToolsWriter, session: Backend,
) -> dict[str, Any]:
    """Accept an SDK's own tool for one agent, by its exact name, with the admin's class.

    The gateway gives the tool that class for that agent from then on (at most 30 s later on every worker); a
    renamed tool, or the same name in another agent, stays unknown. Accepting it again changes the class.
    Only a tool a current app declares can be accepted. Withdraw it by deleting its row (tool classes).

    Refused in 0.7.5, whatever the name (``sdk_tools.ACCEPTING``): another tool may carry the name. The
    refusal is audited too (result ``deny``).
    """
    _own_tenant(admin, body.tenant_id)
    if not sdk_tools.ACCEPTING:
        refused = _change(
            admin, "governance.sdk_tool.accept", target=("sdk_tool", f"{body.agent_id}:{body.name}"),
            tenant_id=body.tenant_id, old=None, new=body.model_dump(),
        )
        await tool_rule_audit.entry(session, refused, result=AuditResult.DENY)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=sdk_tools.ACCEPT_REFUSED)
    async with _gateway(request)() as db:
        reviewed = await _sdk_review(db, body.tenant_id)
        declared = sdk_tools.declared_by_current_app(reviewed, body.agent_id, body.name)
        if declared is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="No current app of this agent declares an SDK tool by that name.",
            )
        old = await _class_row(db, uuid.UUID(declared.accepted_id)) if declared.accepted_id else None
        values = {
            "tenant_id": body.tenant_id, "agent_id": body.agent_id, "name": body.name,
            "tool_class": body.tool_class, "open_world": body.open_world, "by": str(admin.id),
            "declared_by": ", ".join(declared.declared_by)[:64] or None,
        }
        if old is None:
            row = (await db.execute(
                text(
                    "INSERT INTO llm_gateway_tool_classification "  # noqa: S608 - a fixed column list
                    "(id, tenant_id, tool_pattern, tool_class, open_world, note, priority, origin, agent_id, "
                    "declared_by, created_by, updated_by, created_at, updated_at) VALUES (:id, :tenant_id, "
                    ":name, :tool_class, :open_world, NULL, 1000, 'sdk', :agent_id, :declared_by, :by, :by, "
                    f"NOW(), NOW()) RETURNING {_CLASS_COLUMNS}",
                ),
                {"id": uuid.uuid4(), **values},
            )).one()
        else:
            row = (await db.execute(
                text(
                    "UPDATE llm_gateway_tool_classification SET tool_class = :tool_class, "  # noqa: S608
                    "open_world = :open_world, declared_by = :declared_by, updated_by = :by, "
                    "updated_at = NOW() "
                    f"WHERE id = :id RETURNING {_CLASS_COLUMNS}",
                ),
                {"id": uuid.UUID(old["id"]), **values},
            )).one()
        new = _rule(row)
        await _audited(db, session, admin, "governance.sdk_tool.accept", target=("sdk_tool", new["id"]),
                       tenant_id=new["tenant_id"], old=old, new=new,
                       read_back=lambda fresh: _class_row(fresh, uuid.UUID(new["id"])))
    return new


@router.get("/decisions", name="governance_decisions")
async def list_decisions(
    request: Request,
    _admin: Admin,
    tenant_id: str = "default",
    stage: Literal["input", "output", "tool"] | None = None,
    outcome: str | None = None,
    user_id: str | None = None,
    agent_id: str | None = None,
    since: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """What the checks decided, newest first -- never the text, and not the policy's name (EE).

    With a person's answer to a call that waited: what it covered (``answer_scope``) and the call's
    arguments' SHA-256 as their device hashed them (``arguments_sha256``, sdk/51 8.10), which matches the
    device's own audit log.
    """
    async with _gateway(request)() as db:
        rows = await db.execute(
            text(
                "SELECT id, user_id, agent_id, session_id, request_id, stage, outcome, policy_id, category, "
                'message, "check", content_hmac, tool_id, answer_scope, arguments_sha256, created_at '
                "FROM llm_gateway_policy_decision "

                "WHERE tenant_id = :tenant_id "
                "AND (CAST(:stage AS TEXT) IS NULL OR stage = :stage) "
                "AND (CAST(:outcome AS TEXT) IS NULL OR outcome = :outcome) "
                "AND (CAST(:user_id AS TEXT) IS NULL OR user_id = :user_id) "
                "AND (CAST(:agent_id AS TEXT) IS NULL OR agent_id = :agent_id) "
                "AND (CAST(:since AS TIMESTAMPTZ) IS NULL OR created_at >= :since) "
                "ORDER BY created_at DESC LIMIT :limit",
            ),
            {"tenant_id": tenant_id, "stage": stage, "outcome": outcome, "user_id": user_id,
             "agent_id": agent_id, "since": since, "limit": limit},
        )
        data = []
        for row in rows:
            item = dict(row._mapping)  # noqa: SLF001
            item["id"] = str(item["id"])
            item["created_at"] = item["created_at"].isoformat()
            data.append(item)
        return {"data": data}


def _grant(row: Any) -> dict[str, Any]:
    out = dict(row._mapping)  # noqa: SLF001
    out["id"] = str(out["id"])
    if isinstance(out.get("scope"), str):
        out["scope"] = json.loads(out["scope"])
    for key in ("issued_at", "expires_at", "paused_at", "step_up_at"):
        out[key] = out[key].isoformat() if out.get(key) else None
    return out


@router.get("/grants", name="governance_grants")
async def list_grants(request: Request, _admin: Admin, tenant_id: str = "default") -> dict[str, Any]:
    """The grants running now (sdk/38 §6, D9): active or paused, not ended, not spent; the newest first.

    What a person let an agent on one of their devices do for a while without asking: one tool, reads and
    writes in named places, or -- Bypass -- whatever the chat's mode would ask about. The time left is the
    database's, as the gateway counts it. ``flags``: calls of a Bypass session where the device's report and
    the gateway's record differ (L-61). ``step_up_method``, ``step_up_provider``, ``step_up_at``: how and when
    the person signed in again to switch Bypass on (sdk/41, L-59).
    """
    async with _gateway(request)() as db:
        rows = await db.execute(
            text(
                "SELECT id, kind, status, user_id, agent_id, agent_version, device_id, conversation_id, "
                "scope, issued_at, expires_at, paused_at, max_calls, calls_used, "
                "step_up_method, step_up_provider, step_up_at, "
                "GREATEST(0, EXTRACT(EPOCH FROM expires_at - clock_timestamp()))::int AS remaining_s, "
                "(SELECT count(*) FROM approval_grant_flag f WHERE f.grant_id = approval_grant.id)::int "
                "AS flags "
                "FROM approval_grant WHERE tenant_id = :tenant_id AND status IN ('active', 'paused') "
                "AND expires_at > clock_timestamp() AND (max_calls IS NULL OR calls_used < max_calls) "
                "ORDER BY issued_at DESC LIMIT 500",
            ),
            {"tenant_id": tenant_id},
        )
        return {"data": [_grant(row) for row in rows]}


@router.delete(
    "/grants/{grant_id}", name="governance_grant_revoke", status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_grant(grant_id: uuid.UUID, request: Request, admin: Admin) -> None:
    """End a running grant from its next call on (D9); a call already running finishes.

    The grant keeps who ended it (``revoked_by`` ``admin``) and when; which admin goes to the security log
    (ASVS 5.0 16.3.2: authorization decisions are logged).
    """
    async with _gateway(request)() as db:
        ended = await db.execute(
            text(
                "UPDATE approval_grant SET status = 'revoked', revoked_at = clock_timestamp(), "
                "revoked_by = 'admin' WHERE id = :id AND status <> 'revoked' "
                "AND expires_at > clock_timestamp() RETURNING tenant_id",
            ),
            {"id": grant_id},
        )
        tenant = ended.scalar_one_or_none()
        if tenant is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such running grant.")
        await db.commit()
    logger.info("Admin %s revoked grant %s of tenant %s", admin.id, grant_id, tenant)


def _recorded_call(row: Any) -> dict[str, Any]:
    out = dict(row._mapping)  # noqa: SLF001
    out["id"] = str(out["id"])
    for key in ("created_at", "reported_at"):
        out[key] = out[key].isoformat() if out.get(key) else None
    return out


async def _evidence(grant_id: uuid.UUID, reader: uuid.UUID, tenant_id: str) -> dict[str, Any] | None:
    """The grant's calls with their places, arguments, outcomes and summaries, as the gateway decrypts them.

    ``None`` when the gateway does not hand them over: the list then shows what this database holds.
    """
    from faden_backend.services.chat.gateway_client import EvidenceUnavailable, shared_client  # noqa: PLC0415

    try:
        return await shared_client().grant_evidence(
            {"grant": str(grant_id), "part": "calls"}, reader=str(reader), tenant_id=tenant_id,
            secret=settings.users_secret,
        )
    except EvidenceUnavailable as exc:
        logger.warning("The evidence of grant %s could not be read from the gateway: %s", grant_id, exc)
        return None


@router.get("/grants/{grant_id}/calls", name="governance_grant_calls")
async def grant_calls(
    grant_id: uuid.UUID,
    request: Request,
    user: Annotated[User, Depends(current_active_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict[str, Any]:
    """Every call recorded under one grant: tool, side, time, whether the device reported it (L-64).

    With each call its place, arguments, outcome and the start of its result, as far as the grant recorded
    them: they stay encrypted under the gateway's own key (``grant-evidence``), so the gateway decrypts them
    for this read (``evidence``: ``unavailable`` when it could not). Only for holders of
    ``approvals.evidence:audit`` through a role (``approvals_auditor``); superuser status alone does not count
    (L-65: a dedicated audit permission). Every read and every refusal is in the audit trail (ASVS 5.0
    16.3.2), with the grant and whose it was, before anything is decrypted.
    """
    allowed = await RbacDAO(session).has_permission(user.id, *APPROVALS_EVIDENCE_AUDIT)
    async with _gateway(request)() as db:
        grant = (await db.execute(
            text(
                "SELECT id, user_id, kind, tenant_id, step_up_method, step_up_provider, step_up_at "
                "FROM approval_grant WHERE id = :id",
            ),
            {"id": grant_id},
        )).first()
        if grant is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such grant.")
        await AuditDAO(session).log(
            action="approvals.evidence.view", target_type="approval_grant", target_id=str(grant_id),
            result=AuditResult.ALLOW if allowed else AuditResult.DENY, actor_id=user.id, severity="high",
            metadata_json=json.dumps(
                {"person_id": grant.user_id, "kind": grant.kind,
                 **({"arguments": True} if allowed else {"refused": "not_auditor"})},
            ),
        )
        if not allowed:
            # The audit row goes in with the refusal (the session commits it on the way out).
            await session.commit()
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Reading what ran under a grant needs the role approvals_auditor.",
            )
        await session.commit()  # the read is recorded before the gateway decrypts anything
        rows = await db.execute(
            text(
                "SELECT c.id, c.request_id, c.call_id, c.tool_id, c.side, c.created_at, "
                "c.reported_at, (SELECT f.kind FROM approval_grant_flag f WHERE f.grant_id = c.grant_id "
                "AND f.call_id = c.call_id LIMIT 1) AS flag "
                "FROM approval_grant_call c WHERE c.grant_id = :id ORDER BY c.created_at LIMIT 5000",
            ),
            {"id": grant_id},
        )
        device_only = await db.execute(
            text(
                "SELECT call_id, created_at FROM approval_grant_flag WHERE grant_id = :id "
                "AND kind = 'device_only' ORDER BY created_at",
            ),
            {"id": grant_id},
        )
        calls = [_recorded_call(row) for row in rows]
        flagged = [{"call_id": r.call_id, "created_at": r.created_at.isoformat()} for r in device_only]
    found = await _evidence(grant_id, user.id, grant.tenant_id)
    decrypted = {c["id"]: c for c in (found or {}).get("calls") or ()}
    for call in calls:
        held = decrypted.get(call["id"])
        if held is not None:
            call.update({k: held.get(k) for k in ("target", "arguments", "outcome", "result", "result_at")})
    return {
        "data": calls,
        "device_only": flagged,
        "kind": grant.kind,
        "evidence": "unavailable" if found is None else "shown",
        "evidence_level": (found or {}).get("evidence_level"),
        "reason": (found or {}).get("reason"),
        # How and when the person signed in again to switch Bypass on (sdk/41).
        "step_up": (
            {
                "method": grant.step_up_method, "provider": grant.step_up_provider,
                "at": grant.step_up_at.isoformat() if grant.step_up_at else None,
            }
            if grant.step_up_method else None
        ),
    }
