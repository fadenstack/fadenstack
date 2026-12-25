"""Where Enterprise extensions plug into the gateway.

Core is complete on its own: every extension point has a working default,
and core never imports Enterprise code. When ``faden_ee`` is installed, its
gateway plugin gets this registry once (``register(registry)``) and adds to
it.

- ``agent_access_rules``: extra conditions on who may use an agent, on top of
  its grants (EE: user exclusions). Each may only deny.
- ``agent_extensions``: the keys of an agent version's ``extensions`` some
  installed extension enforces. An agent carrying any other key is usable by
  its maintainers only -- those settings restrict access or data, and nothing
  here would enforce them.
- ``agent_restrictions``: the names of restrictions an installed extension
  enforces on agents beyond their grants (EE: ``exclusions``). An agent whose
  ``restricted_by`` names one not listed here is usable by its maintainers only.
- ``tenant_restrictions``: the names of restrictions on a whole tenant an
  installed extension enforces (EE: ``tool_mode_ceilings``). A tenant marked
  with one not listed here fails closed (``services/gateway/tenant_restrictions.py``).
- ``required_client_modules``: which SDK modules an agent needs, from its
  ``extensions`` (EE: ``pii.local`` for device-only PII). The SDK refuses to
  run an agent it lacks a module for.
- ``features`` and ``edition``: what ``GET /v1/features`` reports.
- ``governance_checks``: checks on prompts, answers and tool calls
  (``services/gateway/governance.py``; EE: content policies). Core's own
  check, the tenant's tool rules, is added per request.
- ``tool_mode_ceilings``: the most a user may pick as a chat's tool mode
  (``services/gateway/tool_classes.py``; EE: per tenant, team, agent,
  user). Each is ``async (CeilingContext) -> ToolMode | None``; the narrowest
  applies, and one that fails counts as ``read_only``.
- ``admission_checks``: limits of their own on a request (EE: budgets), each
  ``async (AdmissionContext) -> Refusal | None``. They run after core's caps
  (``services/gateway/ratelimit.py``), side by side; the first refusal in list
  order is answered, and core's reservation for the request is given back. One
  that raises is logged and does not refuse: an extension that wants to fail
  closed returns a ``Refusal`` itself.
- ``usage_listeners``: told each request's usage (``UsageRecord``), in the
  background after its request-log row is written, or could not be (EE:
  budget counters). One that raises is logged.
- ``grant_limits``: limits of their own on the grants a person makes
  (``services/gateway/grants.py``), each ``async (GrantContext) -> limit |
  None`` with ``longest_minutes`` and ``evidence_level``: the shortest longest
  grant applies, and the most recorded level. One that fails, or answers
  something else, makes no grant: the person is asked per call.

Both cost a request nothing while they are empty
(``services/gateway/usage_hooks.py``).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

log = logging.getLogger(__name__)

#: ``approval_scopes.grant``: grants held by the server (``/v1/agents/{agent}/grants``, sdk/38 §6) -- a client
#: offers its grant card only where the profile lists it. ``client_events.trigger``: client events may say
#: what started a tool call (the model, the user, or a UI module). ``client_events.local_mcp_plain_http``: the
#: events take ``local_mcp.plain_http`` (an MCP server's plain http switched on or off; sdk/51 F05).
#: ``client_events.arguments_sha256``: ``approval.decided`` and ``tool.executed`` events, and the answer to a call
#: that waits, take ``arguments_sha256`` (sdk/51 8.10); an older gateway refuses a batch with an event that has it.
CORE_FEATURES = (
    "agents", "agent_tokens", "agent_events", "skills", "sessions", "streaming", "approval_scopes.grant",
    "client_events.trigger", "client_events.local_mcp_plain_http", "client_events.arguments_sha256",
    # A call waiting for the person: its stream carries ``: keep-alive`` comments, and its answer may be sent
    # again (the same answer is taken as the first was).
    "approvals.keepalive", "approvals.idempotent",
)

#: ``(user_id, agent_id) -> reason`` to deny, or ``None`` to allow.
AgentAccessRule = Callable[[str, str], Awaitable[str | None]]
#: ``extensions -> module names`` the SDK must have.
RequiredModules = Callable[[dict[str, Any]], list[str]]


@dataclass(frozen=True)
class AdmissionContext:
    """A request about to be admitted, as an admission check sees it: who, for what, and how big."""

    tenant_id: str
    user_id: str
    #: The person's usage group (team), the chat's project and the agent the request runs under.
    group_id: str | None
    project_id: str | None
    agent_id: str | None
    model_alias: str
    endpoint: str
    #: The request id the client may have chosen (``x-request-id``, checked): for logs, not to key anything
    #: on -- several requests can carry the same one.
    request_id: str
    #: What core's caps reserved for it: the input estimate and, for a chat, its answer (``max_tokens``, else
    #: 1024). The real usage follows in the ``UsageRecord``.
    estimated_tokens: int
    #: The team's path at the time of use, root first, ending with ``group_id``; empty without a team.
    group_path: tuple[str, ...] = ()
    #: The gateway's own id for this request, unique, never the client's: what a check keys a reservation on.
    #: The request's ``UsageRecord`` carries the same one.
    reservation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    #: The person's team could not be looked up, and none was known from before: ``group_id`` is ``None``
    #: for that reason, not because the person has no team. A check that needs the team can refuse rather
    #: than skip it (ASVS 5.0 V16.5.3).
    team_unknown: bool = False


@dataclass(frozen=True)
class Refusal:
    """An admission check's no, answered as OpenAI clients read a 429.

    ``error_type`` ``insufficient_quota`` for a budget or a quota, ``rate_limit_error`` for a rate. The
    message names the kind of limit and says whom to ask (M20); nothing about anyone else's usage.
    ``retry_after_sec`` becomes ``Retry-After``; above a minute ``x-should-retry: false`` goes with it, so
    the OpenAI SDKs do not retry in vain.
    """

    status: int = 429
    error_type: str = "insufficient_quota"
    code: str = "budget_exceeded"
    message: str = ""
    retry_after_sec: int | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    #: Which limit, where the code alone does not say (e.g. a budget's kind): the error body's ``param``, so a
    #: client can word the refusal in its own language.
    param: str | None = None


#: ``AdmissionContext -> Refusal`` to refuse, or ``None`` to let the request in.
AdmissionCheck = Callable[[AdmissionContext], Awaitable[Refusal | None]]


@dataclass(frozen=True)
class UsageRecord:
    """One request's usage, as its request-log row has it, with what core's caps reserved for it.

    Counted as the OpenTelemetry GenAI conventions count: ``input_tokens`` includes ``cached_input_tokens``,
    ``output_tokens`` includes ``reasoning_tokens``. ``cost`` is the estimate in ``currency``, ``None``
    when no price applies. A refused or failed request comes with no tokens.
    """

    tenant_id: str
    user_id: str
    group_id: str | None
    project_id: str | None
    agent_id: str | None
    model_alias: str | None
    provider_instance_id: str | None
    request_id: str
    status_code: int
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    cost: Decimal | None
    currency: str | None
    #: What admission reserved for the request (``AdmissionContext.estimated_tokens``); 0 when it was not
    #: admitted. A listener reconciles its own reservation with it.
    estimated_tokens: int
    created_at: datetime
    #: The team's path at the time of use, as the request log keeps it; empty without a team.
    group_path: tuple[str, ...] = ()
    #: ``AdmissionContext.reservation_id`` of the same request, if admission checks saw it; a fresh id
    #: otherwise.
    reservation_id: str = ""
    #: Whether the caps and the admission checks let the request in. ``False`` when one refused it (or it was
    #: refused before them): a check releases what it reserved instead of settling it.
    admitted: bool = True


#: Told each request's usage; what it returns is not used.
UsageListener = Callable[[UsageRecord], Awaitable[None]]


@dataclass(frozen=True, kw_only=True)
class GrantContext:
    """A grant about to be made or extended, as a grant limit sees it. Fields may be added; none is removed."""

    tenant_id: str
    user_id: str
    agent_id: str
    #: The person's teams, as the tool mode ceilings get them.
    groups: tuple[str, ...] = ()
    #: ``time``, ``work`` or ``bypass``; ``None`` for the agent's profile, which speaks for every kind.
    kind: str | None = None


@dataclass(frozen=True)
class GrantLimit:
    """A grant limit's answer; ``None`` in a field: no word on it. Any object with these fields will do."""

    #: The longest a grant may last, in minutes: the shortest of every answer, the agent's and the
    #: installation's applies.
    longest_minutes: int | None = None
    #: What a covered call leaves behind: ``decisions``, ``calls`` (with its arguments) or ``results`` (calls
    #: with an outcome and a summary of the result). The most recorded answer replaces core's default.
    evidence_level: str | None = None


#: ``GrantContext -> GrantLimit``, or ``None`` for no word.
GrantLimitRule = Callable[[GrantContext], Awaitable[Any]]


@dataclass
class ExtensionRegistry:
    """What Enterprise adds; defaults are core's behaviour."""

    agent_access_rules: list[AgentAccessRule] = field(default_factory=list)
    agent_extensions: set[str] = field(default_factory=set)
    agent_restrictions: set[str] = field(default_factory=set)
    tenant_restrictions: set[str] = field(default_factory=set)
    required_client_modules: list[RequiredModules] = field(default_factory=list)
    features: set[str] = field(default_factory=lambda: set(CORE_FEATURES))
    edition: str = "community"
    governance_checks: list[Any] = field(default_factory=list)
    tool_mode_ceilings: list[Any] = field(default_factory=list)
    admission_checks: list[AdmissionCheck] = field(default_factory=list)
    usage_listeners: list[UsageListener] = field(default_factory=list)
    grant_limits: list[GrantLimitRule] = field(default_factory=list)

    def client_modules(self, extensions: dict[str, Any]) -> list[str]:
        """Every SDK module an agent with *extensions* needs, sorted."""
        needed: set[str] = set()
        for rule in self.required_client_modules:
            needed.update(rule(extensions))
        return sorted(needed)

    def unenforced(self, extensions: dict[str, Any], restricted_by: tuple[str, ...] = ()) -> list[str]:
        """Keys of *extensions*, and restrictions in *restricted_by*, no installed extension enforces."""
        keys = sorted(key for key in extensions if key not in self.agent_extensions)
        return keys + sorted(name for name in restricted_by if name not in self.agent_restrictions)


registry = ExtensionRegistry()
_loaded: set[int] = set()


def load_plugin(plugin: object | None) -> None:
    """Let the Enterprise gateway plugin register itself, if it can -- once."""
    register = getattr(plugin, "register", None)
    if register is None or id(plugin) in _loaded:
        return
    _loaded.add(id(plugin))
    try:
        register(registry)
        # The plugin may also hand over its governance checks this way.
        checks = getattr(plugin, "governance_checks", None)
        if callable(checks):
            registry.governance_checks.extend(checks())
    except Exception:
        log.exception("The Enterprise plugin failed to register its extensions")
