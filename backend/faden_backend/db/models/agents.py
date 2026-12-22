"""Agents: tenant-level assistants that SDK integrations run under.

An agent is what an add-in in TIA Portal, EPLAN or Office points at. Its
instructions, model and tool contract live here, versioned, so changing them
does not mean redeploying the add-in; who may use it is decided by grants to
users and teams (default deny). A chat project stays the user's own
workspace; an agent belongs to the tenant.

Per-agent settings of Enterprise extensions (token lifetimes, a local MCP
filter, device-only PII, ...) go into ``AgentVersion.extensions``, one key per
extension: core stores and snapshots them without knowing their shape.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, INET, JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from faden_backend.db.base import Base

#: An agent's approval levels without its own: conversations start in Ask and may go up to Auto, as before.
DEFAULT_APPROVALS: dict[str, Any] = {"default_level": "ask", "max_level": "auto"}


class AgentStatus(enum.StrEnum):
    """Where an agent is in its life."""

    DRAFT = "draft"
    PUBLISHED = "published"
    RETIRED = "retired"


class LocalMcpMode(enum.StrEnum):
    """Local MCP servers an SDK may attach for this agent (core modes)."""

    DISABLE = "disable"
    ALLOW = "allow"


class LocalMcpPlainHttp(enum.StrEnum):
    """Whether an SDK may reach a local MCP server over plain http on the local network (sdk/51 F05).

    Off unless the agent's author allows it: what goes to and from such a server crosses the network
    unencrypted (ASVS 5.0 V12.2.1, V12.3.1). Developer mode does not override it. The gateway only reports it
    in the agent's profile; the SDK keeps to it.
    """

    DENY = "deny"
    ALLOW = "allow"


class LocalSkillsMode(enum.StrEnum):
    """Whether an SDK may run the person's own skills, kept on their device, for this agent (sdk/50 R3-7).

    Off unless the agent's author allows them. The gateway only reports it in the agent's profile: local
    skills run in the client.
    """

    DISABLE = "disable"
    ALLOW = "allow"


class PrincipalType(enum.StrEnum):
    """Who a grant is for."""

    USER = "user"
    GROUP = "group"


class AgentMemberRole(enum.StrEnum):
    """What a member does for an agent. EE adds ``auditor``."""

    MAINTAINER = "maintainer"


class AgentPairingStatus(enum.StrEnum):
    """Where a pairing is: waiting, decided in the console, used for its tokens, or run out."""

    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    CONSUMED = "consumed"
    EXPIRED = "expired"


def _now_column() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Agent(Base):
    """An agent of the tenant, addressed by its slug."""

    __tablename__ = "agents"
    __table_args__ = (UniqueConstraint("tenant_id", "slug", name="uq_agents_tenant_slug"),)

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, default="default", index=True)
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[AgentStatus] = mapped_column(
        Enum(AgentStatus, name="agent_status", values_callable=lambda e: [m.value for m in e]),
        nullable=False,
        default=AgentStatus.DRAFT,
    )
    published_version_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey(
            "agent_versions.id",
            ondelete="SET NULL",
            use_alter=True,
            name="fk_agents_published_version",
        ),
        nullable=True,
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = _now_column()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    #: Restrictions an extension keeps on the agent beyond its grants, by name (Enterprise: ``exclusions``),
    #: set by the extension. One no installed extension enforces closes the agent to all but its maintainers,
    #: as settings of its version do (``services/agents/access.py``).
    restricted_by: Mapped[list[str]] = mapped_column(
        ARRAY(String(64)), nullable=False, default=list, server_default="{}",
    )
    #: When someone who manages the agent turned it off (sdk/51 8.3): its apps are refused with
    #: ``agent_disabled`` until it is turned on again; its sign-ins stay. ``None``: on.
    turned_off_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    turned_off_by: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )

    @property
    def enabled(self) -> bool:
        """Whether the agent is on (not turned off)."""
        return self.turned_off_at is None


class AgentVersion(Base):
    """One version of an agent's definition. Immutable once published."""

    __tablename__ = "agent_versions"
    __table_args__ = (UniqueConstraint("agent_id", "version", name="uq_agent_versions_agent_version"),)

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    instructions: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: The model alias every request of this agent uses; None lets the client pick.
    model_alias: Mapped[str | None] = mapped_column(String(256), nullable=True)
    #: Knowledge collection ids the agent may search.
    knowledge: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    #: Gateway-run tools the model may be offered (names or ``fnmatch``
    #: patterns); None offers what a chat would get.
    server_tools: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    #: Tools the host application provides: [{name, schema_sha256?, risk?, approval?}].
    #: Empty means the agent does not restrict the caller's tools.
    host_tool_contract: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    local_mcp_mode: Mapped[LocalMcpMode] = mapped_column(
        Enum(LocalMcpMode, name="agent_local_mcp_mode", values_callable=lambda e: [m.value for m in e]),
        nullable=False,
        default=LocalMcpMode.DISABLE,
    )
    #: Whether a local MCP server may be reached over plain http on the local network (``LocalMcpPlainHttp``).
    local_mcp_plain_http: Mapped[LocalMcpPlainHttp] = mapped_column(
        Enum(
            LocalMcpPlainHttp,
            name="agent_local_mcp_plain_http",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=LocalMcpPlainHttp.DENY,
        server_default=LocalMcpPlainHttp.DENY.value,
    )
    #: Whether the person's own skills may run beside the organisation's (``LocalSkillsMode``).
    local_skills_mode: Mapped[LocalSkillsMode] = mapped_column(
        Enum(LocalSkillsMode, name="agent_local_skills_mode", values_callable=lambda e: [m.value for m in e]),
        nullable=False,
        default=LocalSkillsMode.DISABLE,
        server_default=LocalSkillsMode.DISABLE.value,
    )
    #: Greeting, starter prompts, icon.
    ui: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    #: PII settings of the agent's conversations: ``{allow_mode_override: true | false | null}``.
    #: ``allow_mode_override`` lets a conversation switch the egress mode (redact, tokenize);
    #: null (or absent) follows the tenant's setting on the PII policy page. The gateway reads it.
    pii: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    #: The agent's approval levels (sdk/38 §5): ``{default_level, max_level}``, and later what a grant may
    #: cover (``standing``, ``max_grant_minutes``, ``grant_classes``). The level a conversation starts in and
    #: the most it may use; the gateway narrows both by the tenant's ceilings.
    approvals: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=lambda: dict(DEFAULT_APPROVALS),
        server_default='{"default_level": "ask", "max_level": "auto"}',
    )
    #: One key per Enterprise extension, validated by that extension.
    extensions: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = _now_column()
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentGrant(Base):
    """Allows a user, or every member of a group, to use an agent."""

    __tablename__ = "agent_grants"
    __table_args__ = (
        UniqueConstraint("agent_id", "principal_type", "principal_id", name="uq_agent_grants_principal"),
        Index("ix_agent_grants_principal", "principal_type", "principal_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    principal_type: Mapped[PrincipalType] = mapped_column(
        Enum(PrincipalType, name="agent_principal_type", values_callable=lambda e: [m.value for m in e]),
        nullable=False,
    )
    #: A user id or a group id -- by id, so a directory sync keeps it valid.
    principal_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("user.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = _now_column()


class AgentMember(Base):
    """A user who looks after an agent: versions, grants, members."""

    __tablename__ = "agent_members"

    agent_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("user.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    #: A string, not a database enum: EE adds roles without a migration.
    role: Mapped[str] = mapped_column(String(32), nullable=False, default=AgentMemberRole.MAINTAINER.value)
    created_at: Mapped[datetime] = _now_column()


class AgentRefreshToken(Base):
    """One refresh token of an agent sign-in on one device.

    Only the SHA-256 of the token is stored. Refreshing replaces the row with
    a new one in the same ``family_id``; presenting a replaced token again
    means it was copied, and revokes the whole family.
    """

    __tablename__ = "agent_refresh_tokens"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: The sign-in this token belongs to; the device id in access tokens.
    family_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False, index=True)
    agent_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, default="default")
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    device_label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = _now_column()
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    idle_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    replaced_by: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)


class AgentPairing(Base):
    """An app's request to be signed in to an agent, approved by a person in the console (RFC 8628).

    Neither code is stored: the pairing code (256 bits, the app's) as its SHA-256, the user code (the one the
    person compares) as an HMAC under a key derived from the backend's secret, so a read of the table does not
    give away a live code (``services/agents/pairing.py``). Rows go a day after they were made.
    """

    __tablename__ = "agent_pairings"
    __table_args__ = (
        # One live pairing per user code; decided and expired ones may share it with a later one.
        Index(
            "uq_agent_pairings_pending_user_code",
            "user_code_hmac",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index("ix_agent_pairings_user_code_hmac", "user_code_hmac"),
        Index("ix_agent_pairings_requester_ip_created_at", "requester_ip", "created_at"),
        Index("ix_agent_pairings_created_at", "created_at"),
    )

    #: The only id that appears in logs and the audit trail.
    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[str] = mapped_column(String(128), nullable=False, default="default")
    #: The agent as the app named it (slug or id); resolved at the approval, so starting a pairing does not
    #: tell whether an agent exists.
    agent_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Set at the approval.
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=True,
    )
    pairing_code_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    user_code_hmac: Mapped[str] = mapped_column(String(64), nullable=False)
    device_label: Mapped[str] = mapped_column(String(200), nullable=False)
    #: What the app says it is; shown as such.
    client_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    client_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    client_os: Mapped[str | None] = mapped_column(String(100), nullable=True)
    requester_ip: Mapped[str | None] = mapped_column(INET, nullable=True)
    #: Whether the app's request may have come through a proxy nobody named (``pairing.via_proxy``); ``None``
    #: for a pairing started before this was noted, which counts as "cannot tell".
    requester_via_proxy: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status: Mapped[AgentPairingStatus] = mapped_column(
        Enum(AgentPairingStatus, name="agent_pairing_status", values_callable=lambda e: [m.value for m in e]),
        nullable=False,
        default=AgentPairingStatus.PENDING,
    )
    #: Who approved or denied it.
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=True,
    )
    created_at: Mapped[datetime] = _now_column()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Seconds the app waits between polls; ``slow_down`` adds 5.
    interval_s: Mapped[int] = mapped_column(Integer, nullable=False, default=5, server_default="5")
    #: Polls that came too early (each answered ``slow_down``).
    failed_polls: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class AgentPairingAgent(Base):
    """One agent a pairing asks for: the person approves them together, the app redeems each once.

    ``agent_pairings.agent_ref`` stays the first agent's. A pairing made before this table existed has no rows
    here and works as one agent (``services/agents/pairing.py``).
    """

    __tablename__ = "agent_pairing_agent"
    __table_args__ = (UniqueConstraint("pairing_id", "agent_ref", name="uq_agent_pairing_agent_ref"),)

    pairing_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("agent_pairings.id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: Order of the app's request; the first is the pairing's own agent.
    position: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    #: The agent as the app named it (slug or id).
    agent_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Set at the approval, for an agent the person may use.
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=True,
    )
    #: Null until decided; true when the approval covers the agent, false when it was refused for this pairing.
    approved: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    #: When the app collected this agent's tokens; once.
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentPairingFailure(Base):
    """A wrong or expired user code tried in the console: what the brute-force limits count (RFC 8628 5.1)."""

    __tablename__ = "agent_pairing_failures"
    __table_args__ = (
        Index("ix_agent_pairing_failures_user_at", "user_id", "failed_at"),
        Index("ix_agent_pairing_failures_ip_at", "ip", "failed_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    ip: Mapped[str | None] = mapped_column(INET, nullable=True)
    failed_at: Mapped[datetime] = _now_column()
