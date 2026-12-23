"""Request and response models for ``/api/agents`` and ``/api/agent-tokens``."""

from __future__ import annotations

import unicodedata
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from faden_backend.db.models.agents import (
    AgentStatus,
    LocalMcpMode,
    LocalMcpPlainHttp,
    LocalSkillsMode,
    PrincipalType,
)

SLUG_PATTERN = r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$"
#: The most chat sessions one agent may run at once on a device (``ui.max_running_sessions``).
MAX_RUNNING_SESSIONS_LIMIT = 5


class HostTool(BaseModel):
    """One tool the host application provides, as the agent expects it."""

    name: str = Field(min_length=1, max_length=128)
    schema_sha256: str | None = Field(default=None, max_length=64)
    risk: str | None = Field(default=None, pattern=r"^(read|write|destructive)$")
    approval: str | None = Field(default=None, pattern=r"^(never|ask|always)$")
    #: Where a call acts (sdk/38 §6, desktop 37 D4): the JSON pointer (RFC 6901) to the argument that names
    #: the place, and the kind of place it is. A work grant covers a call only inside its places; a tool
    #: without them is never covered by one.
    target_argument: str | None = Field(default=None, max_length=256, pattern=r"^(/[^/]*)+$")
    target_type: Literal["document", "folder", "site", "app", "desk"] | None = None

    @model_validator(mode="after")
    def _place_whole(self) -> HostTool:
        if (self.target_argument is None) != (self.target_type is None):
            msg = "A tool's place needs both the argument that names it and its kind."
            raise ValueError(msg)
        return self


class AgentPii(BaseModel):
    """What the agent's conversations may change about PII."""

    model_config = ConfigDict(extra="forbid")

    #: Whether a conversation may switch the egress mode (redact, tokenize). Null follows the
    #: tenant's setting on the PII policy page; true or false decides for this agent.
    allow_mode_override: StrictBool | None = None


#: The tool modes, from least to most (gateway ``tool_classes.ToolMode``). Bypass is only ever the highest
#: level, never where a conversation starts (sdk/38 D2), and is published only while the installation allows
#: it (``approvals.bypass_allowed``, checked at publish; sdk/38 §5).
ToolLevel = Literal["off", "read_only", "ask", "auto"]
HighestLevel = Literal["off", "read_only", "ask", "auto", "bypass"]
_LEVEL_ORDER = ("off", "read_only", "ask", "auto", "bypass")


class AgentApprovals(BaseModel):
    """The agent's approval levels (sdk/38 §5, D1, D2): where its conversations start, and the most they use.

    The author's statement of what the agent is safe for, part of its version. The tenant's ceilings narrow
    both.
    """

    model_config = ConfigDict(extra="forbid")

    default_level: ToolLevel = "ask"
    max_level: HighestLevel = "auto"
    #: Which standing approvals the agent's card may offer; ``None``: as the SDK offers today. From A2 on.
    standing: list[Literal["chat", "time", "grant", "always"]] | None = None
    #: The longest grant, in minutes; ``None``: the tenant's. Read from A2 on.
    max_grant_minutes: int | None = Field(default=None, ge=15, le=1440)
    #: The classes a grant may cover: never destructive or unclassified (sdk/38 §4.3). Read from A2 on.
    grant_classes: list[Literal["read", "write"]] | None = None

    @model_validator(mode="after")
    def _default_within_max(self) -> AgentApprovals:
        if _LEVEL_ORDER.index(self.default_level) > _LEVEL_ORDER.index(self.max_level):
            msg = "The default level must not be above the highest level."
            raise ValueError(msg)
        return self


class AgentVersionFields(BaseModel):
    """What a version defines. A new version starts from the fields sent."""

    instructions: str = Field(default="", max_length=100_000)
    model_alias: str | None = Field(default=None, max_length=256)
    knowledge: list[str] = Field(default_factory=list)
    server_tools: list[str] | None = None
    host_tool_contract: list[HostTool] = Field(default_factory=list)
    local_mcp_mode: LocalMcpMode = LocalMcpMode.DISABLE
    #: Whether a local MCP server may be reached over plain http on the local network (sdk/51 F05): only
    #: an explicit ``allow`` allows it (ASVS 5.0 V8.2.1), and developer mode does not override it.
    local_mcp_plain_http: LocalMcpPlainHttp = LocalMcpPlainHttp.DENY
    #: Whether the person's own skills may run (sdk/50 R3-7): off unless allowed (ASVS 5.0 V8, deny by default).
    local_skills_mode: LocalSkillsMode = LocalSkillsMode.DISABLE
    ui: dict[str, Any] = Field(default_factory=dict)
    pii: AgentPii = Field(default_factory=AgentPii)
    approvals: AgentApprovals = Field(default_factory=AgentApprovals)
    extensions: dict[str, Any] = Field(default_factory=dict)


class AgentVersionInput(AgentVersionFields):
    """A version as the console or the API writes it: checked here, so a stored version always reads back."""

    @field_validator("ui")
    @classmethod
    def _max_running_sessions_in_range(cls, ui: dict[str, Any]) -> dict[str, Any]:
        """``ui.max_running_sessions``, when set, is a whole number from 1 to 5 (chat sessions at once)."""
        if "max_running_sessions" in ui:
            value = ui["max_running_sessions"]
            valid = isinstance(value, int) and not isinstance(value, bool)
            if not valid or not 1 <= value <= MAX_RUNNING_SESSIONS_LIMIT:
                raise ValueError(
                    f"ui.max_running_sessions must be a whole number from 1 to {MAX_RUNNING_SESSIONS_LIMIT}",
                )
        return ui


class CreateAgentRequest(BaseModel):
    """A new agent: its address, name and first version."""

    slug: str = Field(pattern=SLUG_PATTERN)
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    #: The first version's definition; a draft until published.
    version: AgentVersionInput = Field(default_factory=AgentVersionInput)


class UpdateAgentRequest(BaseModel):
    """What can change on an agent without a new version."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)


class AgentVersionDTO(AgentVersionFields):
    """One version of an agent."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    version: int
    created_at: datetime
    published_at: datetime | None
    created_by: uuid.UUID | None


class AgentDTO(BaseModel):
    """An agent, with the numbers of its published and latest versions."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    tenant_id: str
    slug: str
    name: str
    description: str | None
    status: AgentStatus
    published_version: int | None = None
    latest_version: int | None = None
    #: What the caller may do with it.
    can_manage: bool = False
    #: Settings and restrictions no installed extension enforces: until one does, only the maintainers can use
    #: the agent. Told to those who manage it.
    unenforced: list[str] = Field(default_factory=list)
    #: Those of them that are restrictions: lifted with ``DELETE .../restrictions/{name}``.
    unenforced_restrictions: list[str] = Field(default_factory=list)
    #: Whether the agent is on. Turned off (``POST .../turn-off``), its apps are refused with
    #: ``agent_disabled`` until it is turned on again (``POST .../turn-on``); its sign-ins stay.
    enabled: bool = True
    turned_off_at: datetime | None = None
    #: Who turned it off; ``None`` when on, or when that account is gone.
    turned_off_by: uuid.UUID | None = None
    created_at: datetime
    updated_at: datetime


class GrantEntry(BaseModel):
    """A user or group allowed to use an agent."""

    principal_type: PrincipalType
    principal_id: uuid.UUID


class GrantDTO(GrantEntry):
    """A grant, with who it names."""

    #: The group's name or the user's email, for display.
    label: str | None = None


class ReplaceGrantsRequest(BaseModel):
    """The full list of grants of an agent."""

    grants: list[GrantEntry] = Field(default_factory=list, max_length=1000)


class MemberEntry(BaseModel):
    """A user who looks after an agent."""

    user_id: uuid.UUID
    role: str = "maintainer"


class MemberDTO(MemberEntry):
    """A member, with who it names."""

    #: The user's e-mail address, for display.
    label: str | None = None


class ReplaceMembersRequest(BaseModel):
    """The full list of an agent's members."""

    members: list[MemberEntry] = Field(default_factory=list, max_length=200)


class AccessDTO(BaseModel):
    """Whether a user may use an agent, and why."""

    allowed: bool
    code: str
    detail: str


class UsageDTO(BaseModel):
    """Usage of one agent from closed days (``agent_usage``), without content and without names.

    ``suppressed``: no day of the range shows the agent's figures (fewer than ``min_group_size`` people, or
    not closed yet), and the totals are null. ``by_day`` holds every day of the range, each with its
    ``state`` (``closed_figures``) and ``suppressed`` where it shows no figures.
    """

    suppressed: bool = False
    min_group_size: int | None = None
    requests: int | None = None
    errors: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    users: int | None = None
    conversations: int | None = None
    by_day: list[dict[str, Any]]
    #: Per reason (under_k, not_counted, open, gone), the days of the range that show no figures.
    days_left_out: dict[str, int] | None = None


class IssueTokenRequest(BaseModel):
    """Sign in to an agent on one device."""

    #: The agent's slug or id.
    agent: str = Field(min_length=1, max_length=64)
    device_label: str | None = Field(default=None, max_length=200)


class RefreshTokenRequest(BaseModel):
    """Trade a refresh token for new tokens."""

    refresh_token: str = Field(min_length=16, max_length=256)


class SignedInUserDTO(BaseModel):
    """Whom agent tokens are for, for the app to show."""

    id: uuid.UUID
    email: str
    #: Core keeps no name besides the e-mail address: null.
    display_name: str | None = None


class AgentTokensDTO(BaseModel):
    """An access token for one agent and the refresh token that renews it."""

    access_token: str
    token_type: str = "bearer"  # noqa: S105
    expires_in: int
    refresh_token: str
    refresh_expires_in: int
    device_id: uuid.UUID
    agent_id: uuid.UUID
    agent: str
    #: Whom the tokens are for (added for the desktop app's sign-in; older clients ignore it).
    user: SignedInUserDTO | None = None


class RevokeTokenRequest(BaseModel):
    """End the sign-in a refresh token belongs to (the app signing itself out)."""

    refresh_token: str = Field(min_length=1, max_length=256)


# -- pairing (RFC 8628) -------------------------------------------------------------------

#: An agent's slug, or its id.
AGENT_REF_PATTERN = r"^[A-Za-z0-9-]{1,64}$"


def _shown_as_is(value: str | None) -> str | None:
    """Refuse control and format characters (bidi overrides, zero-width ones) in what the console shows.

    The approval page shows the app's own words; such characters could make them read as something else there
    (ASVS 5.0 10.7.1: the person sees what they approve).
    """
    if value is not None and any(unicodedata.category(ch) in {"Cc", "Cf"} for ch in value):
        raise ValueError("must not contain control or invisible formatting characters")
    return value


class PairingClient(BaseModel):
    """What the app says it is; the console shows it as the app's own statement."""

    name: str | None = Field(default=None, max_length=100)
    version: str | None = Field(default=None, max_length=50)
    os: str | None = Field(default=None, max_length=100)

    @field_validator("name", "version", "os")
    @classmethod
    def _plain(cls, value: str | None) -> str | None:
        return _shown_as_is(value)


class StartPairingRequest(BaseModel):
    """An app asks to be signed in to an agent on this device."""

    #: The agent's slug or id. Whether it exists is told nobody here; the approval resolves it.
    agent: str = Field(pattern=AGENT_REF_PATTERN)
    #: Further agents for the same approval: up to 8 in all, the first being ``agent``, none twice. Omitted, the
    #: pairing is for ``agent`` alone, as before.
    agents: list[Annotated[str, Field(pattern=AGENT_REF_PATTERN)]] | None = Field(default=None, max_length=8)
    device_label: str = Field(min_length=1, max_length=200)
    client: PairingClient = Field(default_factory=PairingClient)

    @field_validator("device_label")
    @classmethod
    def _plain(cls, value: str) -> str:
        return _shown_as_is(value) or value

    @model_validator(mode="after")
    def _agents_start_with_agent(self) -> "StartPairingRequest":
        if self.agents is not None and (self.agents[:1] != [self.agent] or len(set(self.agents)) != len(self.agents)):
            raise ValueError("agents must start with agent and name none twice")
        return self

    def agent_refs(self) -> list[str]:
        """The agents the pairing is for, in order: ``agent`` alone when no list came."""
        return list(self.agents) if self.agents else [self.agent]


class PairingStartDTO(BaseModel):
    """What the app needs to show the code and to poll (RFC 8628 §3.2)."""

    #: The app's secret for polling; never shown or logged.
    pairing_code: str
    #: The code the person compares in the console, ``XXXX-XXXX``.
    user_code: str
    verification_uri: str
    #: The page with the code filled in. The code is in the fragment, which browsers never send: it stays out
    #: of every access log (ASVS 5.0 14.2.1).
    verification_uri_complete: str
    expires_in: int
    interval: int
    #: The agents as stored: the request's list, or the one agent.
    agents: list[str]


class PairingTokenRequest(BaseModel):
    """The app polls for its tokens."""

    pairing_code: str = Field(min_length=16, max_length=256)
    #: The agent to collect, one of the pairing's list; without it, the first.
    agent: str | None = Field(default=None, pattern=AGENT_REF_PATTERN)


class PairingCodeRequest(BaseModel):
    """A user code as the person typed it. In the body, never in the address (ASVS 5.0 14.2.1)."""

    code: str = Field(min_length=1, max_length=32)


class PairingAgentDTO(BaseModel):
    """The agent a pairing asks for."""

    slug: str
    #: Null when the agent is not available to the person looking (unknown, retired or not granted alike).
    name: str | None


class PairingAgentsEntryDTO(PairingAgentDTO):
    """One agent of the pairing, and whether the person may use it."""

    available: bool


class SignInLastsDTO(BaseModel):
    """How long the sign-in stays: idle, and at most."""

    idle_days: float
    max_days: float


class PairingLookupDTO(BaseModel):
    """What the console shows before the person approves (ASVS 5.0 10.7.1, 10.7.2)."""

    #: The first agent, for consoles that know nothing of several.
    agent: PairingAgentDTO
    #: Whether the person may use the first agent. Approving covers every listed agent the person may use and
    #: answers 403 when there is none.
    available: bool
    #: Every agent the pairing asks for, in the app's order.
    agents: list[PairingAgentsEntryDTO]
    device_label: str
    client: PairingClient
    requester_ip: str | None
    #: Whether the request came from the network the person's browser is in; false when it cannot be told.
    same_network: bool
    #: ``same``, ``other``, or ``unknown`` when the server cannot tell (``pairing.compare_networks``). The
    #: console asks for the typed code for both of the last two.
    network: Literal["same", "other", "unknown"]
    created_at: datetime
    expires_at: datetime
    sign_in_lasts: SignInLastsDTO


class ClientEventDTO(BaseModel):
    """One event an agent's SDK reported: names, counts, durations -- never content. Only the caller's own."""

    id: uuid.UUID
    type: str
    user_id: str | None = None
    device_id: str | None
    conversation_id: str | None
    data: dict[str, Any]
    occurred_at: datetime | None
    created_at: datetime


class EventCountsDTO(BaseModel):
    """An agent's events per kind and closed day, of everyone (``agent_event_counts``): counts, nobody named.

    ``by_day`` holds every day of the range with its ``state`` (``closed_figures``) and, on a day shown,
    ``events``: per kind its count, where at least ``min_group_size`` people sent that kind that day (a kind
    missing: fewer, or none). ``totals`` add up the counts shown, a lower bound.
    """

    min_group_size: int
    kinds: list[str]
    by_day: list[dict[str, Any]]
    totals: dict[str, int]
    #: Per reason (under_k, not_counted, open, gone), the days of the range that show no counts.
    days_left_out: dict[str, int]


class AgentTemplateDTO(BaseModel):
    """An agent for one of Fadenstack's own apps, ready to create from."""

    id: str
    #: The app it is for ("Chrome", "Microsoft Word").
    app: str
    slug: str
    name: str
    description: str | None
    tools: int
    #: The body ``POST /api/agents`` takes.
    definition: dict[str, Any]


class AppSeenDTO(BaseModel):
    """An app (one version) that runs the agent, as its SDK reported it; or requests whose tools were held."""

    source: str
    name: str
    version: str
    sdk: str | None
    first_seen_at: datetime
    last_seen_at: datetime
    reports: int
    #: Who reported it last, and their address: only when that was the caller.
    last_user_id: str | None = None
    last_user_label: str | None = None
    tools: list[str]
    context: list[dict[str, Any]]


class ToolReviewDTO(BaseModel):
    """One tool the apps bring, or the contract lists: what each says, and what to do."""

    name: str
    #: ``new``, ``changed``, ``riskier``, ``unused`` or ``same``.
    status: str
    #: The app's class for it (``unknown`` when it gives none): a suggestion.
    suggested_class: str
    contract_class: str | None
    in_contract: bool
    description: str | None
    schema_sha256: str | None
    contract_schema_sha256: str | None
    open_world: bool | None
    apps: list[str]
    last_seen_at: datetime | None
    #: ``instructions``, ``hidden_characters``, ``link``, ``long``: hints about the description;
    #: ``unmarked_writes``: it writes but declares no output, so what it writes is not marked as AI-generated.
    warnings: list[str]


class AppsReviewDTO(BaseModel):
    """What the apps that run the agent bring, against its latest version."""

    compared_with: int | None
    #: The latest version lists no host tools, so it allows any.
    unrestricted: bool
    apps: list[AppSeenDTO]
    tools: list[ToolReviewDTO]
    #: The greeting and suggestions the newest app would show, when the version's differ.
    ui: dict[str, Any] | None
    #: Tools waiting for a decision (new, changed, riskier).
    pending: int
    published_version: int | None = None
    #: The same against the published version: what is held back until a version with it is published.
    live_pending: int = 0


class AcceptedTool(BaseModel):
    """A tool to take into the contract, with the class the admin gives it."""

    name: str = Field(min_length=1, max_length=128)
    #: ``unknown`` leaves it unclassified: it always asks.
    risk: Literal["read", "write", "destructive", "unknown"]


class AcceptAppsRequest(BaseModel):
    """What to take from the apps into a new version."""

    tools: list[AcceptedTool] = Field(default_factory=list, max_length=200)
    #: Contract tools to take out (no app brings them any more).
    remove: list[str] = Field(default_factory=list, max_length=200)
    #: Take the apps' greeting and suggestions.
    ui: bool = False
    #: Publish the new version at once.
    publish: bool = False


class DevicePluginDTO(BaseModel):
    """A plugin the device's app loads, with its file's SHA-256."""

    name: str
    version: str | None = None
    sha256: str


class DeviceMcpProgramDTO(BaseModel):
    """A local MCP server's program on the device: its file name (never a folder) and SHA-256."""

    name: str
    program: str | None = None
    sha256: str


class DeviceDTO(BaseModel):
    """What the device's SDK last reported about it (the manifest's ``device`` block, sdk/51 8.3)."""

    os: str | None = None
    app_version: str | None = None
    plugins: list[DevicePluginDTO] = Field(default_factory=list)
    mcp_programs: list[DeviceMcpProgramDTO] = Field(default_factory=list)
    #: When it reported; none on another person's device in an agent's list.
    reported_at: datetime | None = None


class SignInDTO(BaseModel):
    """One sign-in (device) to an agent."""

    device_id: uuid.UUID
    agent_id: uuid.UUID
    #: Whose sign-in; in an agent's list only the caller's own (``list_agent_sign_ins``).
    user_id: uuid.UUID | None
    #: As the app named the device; in an agent's list only on the caller's own.
    device_label: str | None
    #: The times, on the caller's own sign-ins. Another person's in an agent's list has none of them.
    created_at: datetime | None = None
    last_used_at: datetime | None = None
    expires_at: datetime | None = None
    idle_expires_at: datetime | None = None
    #: What the device last reported about itself; ``None`` until its SDK sends the block.
    device: DeviceDTO | None = None


class DeveloperModeRequest(BaseModel):
    """Switch a user's developer mode."""

    enabled: bool
    #: When it switches itself off; null keeps it on until switched off.
    until: datetime | None = None


class DeveloperModeDTO(BaseModel):
    """A user's developer mode."""

    user_id: uuid.UUID
    developer_mode: bool
    developer_mode_until: datetime | None
