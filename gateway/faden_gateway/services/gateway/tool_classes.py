"""Tool classes and tool modes: what a tool does, and what the user lets tools do.

A tool is ``read``, ``write`` or ``destructive`` -- or ``unknown`` when nobody
vouched for it. The user picks a mode for the session; the mode decides, per
class, whether a tool runs, waits for the user, or is not offered at all:

    mode        read    write   destructive  unknown
    off         hidden  hidden  hidden       hidden
    read_only   run     hidden  hidden       hidden
    ask         run     ask     ask          ask        <- every session starts here
    auto        run     run     ask          ask
    bypass      run     run     ask*         ask*       <- * run under a Bypass grant

No mode alone runs an unknown or destructive tool unasked. Bypass (sdk/38
§4.1, sdk/09 §3.12) acts as Auto by itself; the calls Auto would ask about run
only while the conversation holds a server grant ``kind: bypass``, which the
gateway checks itself (``grants.py``; 39 F1). The level is reachable only where
the installation allows it and the agent's highest level is Bypass
(:func:`effective`); anywhere else a chosen Bypass is Auto.

The agent's author may say more per tool, in its host tool contract
(``approval``, 38 §4.3): ``always`` asks every time, and nothing the person
allowed before answers it (a floor item); ``ask`` asks even where the mode
would run the tool, though the person's "for this chat" or "always" may
answer it; ``never`` runs a ``read`` or ``write`` tool the mode would ask
about. None of them shows a tool the mode hides.

Where a class comes from, first that applies: the tenant's classification
rules (an admin's), the gateway's own tools (all read), the agent's host tool
contract (``risk``), else ``unknown``. MCP annotations are hints from the
server; they count only where a rule says to trust them (``annotations``).

``open_world`` -- a tool that reaches outside the organisation -- asks below
Auto where the table says run (``OPEN_WORLD_ENFORCED``): what it is given
leaves the organisation, and injected text can put private data into it
(sdk/51 F08 §4; OWASP Top 10 for LLM Applications 2025, LLM02, LLM06). Auto and
Bypass run it. The client is told (``openWorld`` on ``faden.approval_required``)
and offers "for this chat" at most for it.

Ceilings (EE) narrow the mode: ``registry.tool_mode_ceilings``. Core applies
whatever is registered; with nothing registered the session's mode is the
mode.
"""

from __future__ import annotations

import fnmatch
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Self

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ToolClassification, ToolDefaultsSeed

logger = logging.getLogger(__name__)

#: ``open_world`` asks below Auto (:func:`decide`), and the clients are told so (the profile's ``tool_modes``).
OPEN_WORLD_ENFORCED = True
#: What a request without a session setting or header gets.
DEFAULT_MODE = "ask"
MODE_HEADER = "x-faden-tool-mode"


class ToolClass(StrEnum):
    """What a tool does."""

    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"
    UNKNOWN = "unknown"


class ToolMode(StrEnum):
    """What the user lets tools do in a session, from least to most."""

    OFF = "off"
    READ_ONLY = "read_only"
    ASK = "ask"
    AUTO = "auto"
    #: Auto, plus what the conversation's Bypass grant covers (sdk/38 §4.1).
    BYPASS = "bypass"


class Decision(StrEnum):
    """What a mode does with a class."""

    RUN = "run"
    ASK = "ask"
    HIDDEN = "hidden"


_ORDER = {ToolMode.OFF: 0, ToolMode.READ_ONLY: 1, ToolMode.ASK: 2, ToolMode.AUTO: 3, ToolMode.BYPASS: 4}

_TABLE: dict[ToolMode, dict[ToolClass, Decision]] = {
    ToolMode.OFF: dict.fromkeys(ToolClass, Decision.HIDDEN),
    ToolMode.READ_ONLY: {
        ToolClass.READ: Decision.RUN, ToolClass.WRITE: Decision.HIDDEN,
        ToolClass.DESTRUCTIVE: Decision.HIDDEN, ToolClass.UNKNOWN: Decision.HIDDEN,
    },
    ToolMode.ASK: {
        ToolClass.READ: Decision.RUN, ToolClass.WRITE: Decision.ASK,
        ToolClass.DESTRUCTIVE: Decision.ASK, ToolClass.UNKNOWN: Decision.ASK,
    },
    ToolMode.AUTO: {
        ToolClass.READ: Decision.RUN, ToolClass.WRITE: Decision.RUN,
        ToolClass.DESTRUCTIVE: Decision.ASK, ToolClass.UNKNOWN: Decision.ASK,
    },
}
# What Bypass runs beyond Auto is the grant's to cover, never the table's.
_TABLE[ToolMode.BYPASS] = dict(_TABLE[ToolMode.AUTO])


def decide(mode: ToolMode, tool: Classified) -> Decision:
    """What *mode* does with *tool*, with its author's ``approval`` on top (38 §4.3, D7).

    An open-world tool asks below Auto where the table says run (:func:`asks_as_open_world`); the author's
    ``never`` still runs a read or write tool, as for any ask of the mode.
    """
    decision = _TABLE[mode][tool.tool_class]
    if decision is Decision.HIDDEN:
        return decision
    if tool.approval in ("always", "ask"):
        return Decision.ASK
    if tool.approval == "never" and tool.tool_class in (ToolClass.READ, ToolClass.WRITE):
        return Decision.RUN  # pre-approved by the author; never for a destructive or unclassified tool
    if decision is Decision.RUN and asks_as_open_world(mode, tool):
        return Decision.ASK
    return decision


def asks_as_open_world(mode: ToolMode, tool: Classified) -> bool:
    """Whether *tool* is open-world and *mode* below Auto: then it asks, and the client takes "for this chat" at most."""
    return OPEN_WORLD_ENFORCED and tool.open_world is True and _ORDER[mode] < _ORDER[ToolMode.AUTO]


def narrowest(*modes: ToolMode | None) -> ToolMode:
    """The most restrictive of *modes* (``None``: no opinion)."""
    given = [m for m in modes if m is not None]
    return min(given, key=_ORDER.__getitem__) if given else ToolMode(DEFAULT_MODE)


def parse_mode(value: str | None) -> ToolMode | None:
    """A mode from a header or a setting; ``None`` when empty or unknown."""
    try:
        return ToolMode((value or "").strip().lower()) if value else None
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class Classified:
    """A tool's class, where it came from, and whether it reaches outside."""

    name: str
    tool_class: ToolClass
    source: str  # "rule", "gateway", "agent", "annotations", "none"
    open_world: bool | None = None
    #: The agent's author on asking: ``never``, ``ask`` or ``always`` (host tool contract); ``None``: unset.
    approval: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool_class": self.tool_class.value, "class_source": self.source, "open_world": self.open_world,
        }


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AllowRule:
    """An admin's ``allow`` tool rule, as :func:`permit` reads it: which tools, and for which agent."""

    id: str
    pattern: str
    #: The rule holds for this agent only; ``None``: for every agent and plain chats.
    agent_id: str | None = None
    #: The rule's name, for admins and auditors.
    name: str = ""

    def covers(self, name: str, agent_id: str | None) -> bool:
        """Whether the rule matches the tool *name* in a request of *agent_id* (``fnmatch``, as any rule)."""
        for_agent = self.agent_id is None or self.agent_id == agent_id
        return for_agent and fnmatch.fnmatchcase(name, self.pattern)


#: The characters an ``allow`` rule's pattern has before any ``*``, at least (backend: ``ALLOW_PREFIX_MIN``).
ALLOW_PREFIX_MIN = 3
#: What every MCP tool's name starts with (``mcp_tool_cache.MCP_TOOL_PREFIX``): ``mcp.<server>.<tool>``.
_MCP = "mcp."


def names_its_tools(pattern: str) -> bool:
    """Whether an ``allow`` rule's *pattern* names its tools, as the backend checks it when it is saved.

    At least :data:`ALLOW_PREFIX_MIN` characters before any ``*``: ``*``, ``*_*`` and ``we*`` match nearly
    every tool. For MCP tools, the server's whole name before any ``*``: ``mcp.github.*`` passes, while
    ``mcp*``, ``mcp.*`` and ``mcp.git*`` span the tools of many MCP servers (ASVS 5.0 V2.2.1). An exact name
    passes. The backend's ``tool_patterns.check_allow_pattern`` and the console say the same.

    A ``?`` or ``[`` never passes: ``fnmatchcase`` reads them as wildcards too (``mcp?*``, ``[a-z]*``), and
    the backend refuses both in any pattern. So a row written past the backend lifts nothing (ASVS 5.0 V8.3.1).
    """
    if "?" in pattern or "[" in pattern:
        return False
    if "*" not in pattern:
        return True
    fixed = pattern.split("*", 1)[0]
    if len(fixed) < ALLOW_PREFIX_MIN or _MCP.startswith(fixed):
        return False
    if not fixed.startswith(_MCP):
        return True
    server, dot, _ = fixed[len(_MCP):].partition(".")
    return bool(server and dot)


@dataclass(frozen=True, slots=True)
class ClassRule:
    """A classification row: an admin's rule, core's seeded default, or an SDK's tool an admin accepted.

    ``origin`` (``ToolClassification.origin``) decides where :class:`Classifier` tries it: ``admin`` first (a
    glob), ``sdk`` after the agent's contract and only for *agent_id* (an exact name), ``default`` after that
    (an exact name).
    """

    pattern: str
    tool_class: str  # read | write | destructive | annotations
    open_world: bool | None = None
    origin: str = "admin"  # admin | default | sdk
    agent_id: str | None = None


def from_annotations(annotations: Mapping[str, Any] | None) -> tuple[ToolClass, bool | None]:
    """The class MCP annotations claim (``unknown`` without any)."""
    if not annotations:
        return ToolClass.UNKNOWN, None
    open_world = annotations.get("openWorldHint")
    if annotations.get("readOnlyHint") is True:
        return ToolClass.READ, open_world
    if annotations.get("destructiveHint") is False:
        return ToolClass.WRITE, open_world
    return ToolClass.DESTRUCTIVE, open_world  # the spec's default for a tool that writes


#: The SDKs' tool search (the .NET SDK's local MCP module, the TypeScript SDK's tools on request): it only switches
#: the client's own tools on for the conversation and runs nothing itself; each tool it finds is classified and asked
#: about on its own call. So it is read unless an admin's rule or the agent's contract says otherwise. The SDKs keep
#: the name for it: an app cannot give it to a tool of its own. (sdk/51, the owner, 13 Nov 2026; Claude's and
#: Copilot's tool search does not ask either.)
SDK_TOOL_SEARCH = "find_tool"
#: The person's own skills on the device: load one, read one of its files (sdk/51 F04).
SDK_LOAD_SKILL = "load_skill"
SDK_READ_SKILL_RESOURCE = "read_skill_resource"
#: Kept by the SDKs and never offered: a skill's scripts stay off. Held back here too, should a client send it.
SDK_RUN_SKILL_SCRIPT = "run_skill_script"
#: A web search from the device (sdk/51 F06): read, and open-world, since the query leaves the organisation.
SDK_WEB_SEARCH = "web_search"
#: An earlier tool result of the same conversation, read back from the device's transcript where the history
#: now carries only a preview of it (SDK 0.3.1-rc.4's compaction): read, reaching nothing outside the device.
SDK_READ_RESULT = "read_result"

#: The SDKs' own tools, with the class and open-world mark the gateway gives each (sdk/52 §10.5, the owner, 14 Nov
#: 2026). The SDKs keep these names (0.3.0): an app cannot give one to a tool of its own, so the word reaches no other
#: tool. An admin's rule or the agent's contract still decides the class; the open-world mark stays whatever they say.
#: ``run_skill_script`` has no class here (unknown): it is always held back (:func:`sdk_tools_allowed`).
#:
#: Since 0.7.5 these are core's defaults, version 1 (:data:`DEFAULTS`): each tenant gets them as rows
#: (``origin`` ``default``), which an admin may change or delete in the console. The classifier reads the
#: tenant's rows once the tenant is seeded (:class:`TenantRules`), and this constant only where it is not
#: (yet).
SDK_TOOLS: Mapping[str, tuple[ToolClass, bool]] = MappingProxyType({
    SDK_TOOL_SEARCH: (ToolClass.READ, False),
    SDK_LOAD_SKILL: (ToolClass.READ, False),
    SDK_READ_SKILL_RESOURCE: (ToolClass.READ, False),
    SDK_WEB_SEARCH: (ToolClass.READ, True),
    SDK_READ_RESULT: (ToolClass.READ, False),
})
#: Every name the SDKs keep for their own tools.
SDK_TOOL_NAMES = frozenset({*SDK_TOOLS, SDK_RUN_SKILL_SCRIPT})
#: Core's defaults for the SDKs' own tools, by version. A tenant is given each version once
#: (``llm_gateway_tool_defaults_seed``), so a default an admin deleted stays deleted. A later release adds a
#: version; it never changes an earlier one (the 0.7.5 migration seeds version 1 as written there).
DEFAULTS: Mapping[int, Mapping[str, tuple[ToolClass, bool]]] = MappingProxyType({1: SDK_TOOLS})
DEFAULTS_VERSION = max(DEFAULTS)
#: Whether an SDK tool an admin accepted (``origin`` ``sdk``, :meth:`Classifier.accepted`) counts. Not in
#: 0.7.5: an accept binds a class to a name, and the gateway cannot yet tell which client's tool carries the
#: name in a request. An app's tool or a local MCP server's may carry the same name as an SDK's tool
#: (``delegate``, say): the accepted class would reach that tool too, and a destructive tool so named would
#: run unasked as a write tool, where as unknown it asks. So every such row is ignored, and the console
#: accepts none (deny by default; ASVS 5.0 V8.3.1: the gateway decides, never what a client claims). Core's
#: defaults are not affected. The mechanism stays for the release that ties each request to the manifest of
#: the client that sends it.
SDK_ACCEPTED_COUNTS = False
#: Tools that reach outside whatever any row or contract says: the query of the SDKs' web search leaves the
#: organisation (sdk/51 F06). A code floor, not data: deleting or changing the default row does not lift it.
OPEN_WORLD_FLOOR = frozenset({SDK_WEB_SEARCH})


def sdk_tools_allowed(*, local_mcp: bool, local_skills: bool) -> frozenset[str]:
    """The SDKs' tools the agent's profile lets reach the model; the others are held back, whatever the contract says.

    ``find_tool`` and ``read_result`` always (the one switches the client's own tools on, the other reads back
    what this conversation's own tool calls returned); the skill tools where the person's own skills may run
    (*local_skills*: the profile's ``local_skills``, or developer mode); ``web_search`` where the device may
    attach local MCP servers (*local_mcp*), until core has a switch of its own for it; ``run_skill_script`` never
    (fail closed). The server holds them back, not only the SDK, so a forged request gains nothing (ASVS 5.0
    V8.3.1).
    """
    allowed = {SDK_TOOL_SEARCH, SDK_READ_RESULT}
    if local_skills:
        allowed |= {SDK_LOAD_SKILL, SDK_READ_SKILL_RESOURCE}
    if local_mcp:
        allowed.add(SDK_WEB_SEARCH)
    return frozenset(allowed)


class TenantRules(tuple[ClassRule, ...]):
    """A tenant's classification rows as :meth:`ClassRules.for_tenant` read them; *version* says more.

    *version*: the highest version of core's defaults the tenant was given
    (``llm_gateway_tool_defaults_seed``; 0: none). For the defaults of those versions the tenant's ``default``
    rows are core's word, a missing one included (an admin deleted it: the tool is unknown). For the defaults
    of later versions, or of a tenant not seeded yet, :data:`DEFAULTS` stand in as the code holds them, as
    before 0.7.5: never looser than that.
    The gateway never seeds a tenant itself (no write on the way of a request); the 0.7.5 migration and the
    console's tool classes do.
    """

    version: int

    def __new__(
        cls, rows: Iterable[ClassRule] = (), *, seeded: bool = False, version: int | None = None,
    ) -> Self:
        made = super().__new__(cls, rows)
        made.version = version if version is not None else (DEFAULTS_VERSION if seeded else 0)
        return made

    @property
    def seeded(self) -> bool:
        """Whether the tenant was given any version of core's defaults."""
        return self.version > 0


@dataclass(frozen=True)
class Classifier:
    """Classifies the tools of one request.

    The class comes from the first that applies (ASVS 5.0 V8.3.1: the gateway decides, from what an admin
    accepted, never from what a client claims):

    1. an admin's rule (``origin`` ``admin``, a glob, by priority);
    2. the gateway's own tools: read;
    3. the agent's host tool contract (``risk``);
    4. an SDK's tool an admin accepted for this agent (``origin`` ``sdk``, :attr:`agent_id`, the exact name):
       an SDK's declaration is a proposal until then, and another agent's call or a renamed tool stays
       unknown. Off in 0.7.5 (:data:`SDK_ACCEPTED_COUNTS`): every such row is ignored;
    5. core's default for the SDKs' own tools (``origin`` ``default``, the exact name), where
       :data:`SDK_TOOLS` stood before 0.7.5, so a tenant's seeded defaults give every tool the class it had;
    6. else ``unknown``.
    """

    rules: tuple[ClassRule, ...] = ()
    #: The gateway's own tools: all read.
    gateway_tools: frozenset[str] = frozenset()
    #: The agent's host tool contract: name -> risk.
    contract: Mapping[str, str] | None = None
    #: MCP tools' annotations, by qualified name.
    annotations: Mapping[str, Mapping[str, Any]] | None = None
    #: The agent's host tool contract: name -> approval, for the tools that set one.
    approvals: Mapping[str, str] | None = None
    #: The agent of the request: an SDK's tool an admin accepted counts only for that agent (step 4).
    agent_id: str | None = None
    #: The admins' ``allow`` tool rules of the tenant, for :func:`permit` (never a person's own: they only
    #: tighten).
    allows: tuple[AllowRule, ...] = ()

    def allowed_by(self, name: str) -> AllowRule | None:
        """The first admin ``allow`` rule that matches *name* in this request; ``None`` without one."""
        return next((r for r in self.allows if r.covers(name, self.agent_id)), None)

    def classify(self, name: str) -> Classified:
        found = self._classify(name)
        if name in OPEN_WORLD_FLOOR and found.open_world is not True:
            found = replace(found, open_world=True)  # the SDKs' web search reaches outside
        approval = (self.approvals or {}).get(name)
        return replace(found, approval=approval) if approval else found

    def accepted(self, name: str) -> ClassRule | None:
        """The SDK tool *name* an admin accepted for this request's agent (step 4); ``None`` without one.

        Always ``None`` while :data:`SDK_ACCEPTED_COUNTS` is off: a row inserted by hand changes nothing.
        """
        if not SDK_ACCEPTED_COUNTS or self.agent_id is None:
            return None
        return next((
            r for r in self.rules if r.origin == "sdk" and r.agent_id == self.agent_id and r.pattern == name
        ), None)

    def default(self, name: str) -> tuple[ToolClass, bool | None] | None:
        """Core's default for the SDK tool *name* in this tenant (step 5); ``None`` without one.

        The tenant's ``default`` row, for the versions it was given (none: an admin deleted it); for a later
        version, or a tenant not seeded, the code's :data:`DEFAULTS`.
        """
        version = self.rules.version if isinstance(self.rules, TenantRules) else 0
        if any(name in DEFAULTS[v] for v in DEFAULTS if v <= version):
            row = next((r for r in self.rules if r.origin == "default" and r.pattern == name), None)
            if row is None or row.tool_class not in ("read", "write", "destructive"):
                return None
            return ToolClass(row.tool_class), row.open_world
        return next((DEFAULTS[v][name] for v in sorted(DEFAULTS, reverse=True) if name in DEFAULTS[v]), None)

    def covers(self, name: str) -> bool:
        """Whether core's defaults still classify the SDK tool *name*: as core gives it, or as edited.

        An edited default is the admin's rule of that exact name (the console keeps the name). The backend's
        ``tool_defaults.covered`` says the same, so an SDK's declaration of such a name is no proposal.
        """
        if not any(name in DEFAULTS[v] for v in DEFAULTS):
            return False
        edited = any(r.origin == "admin" and r.pattern == name for r in self.rules)
        return edited or self.default(name) is not None

    def _classify(self, name: str) -> Classified:
        rule = next((
            r for r in self.rules if r.origin == "admin" and fnmatch.fnmatchcase(name, r.pattern)
        ), None)
        if rule is not None:
            if rule.tool_class == "annotations":
                claimed, open_world = from_annotations((self.annotations or {}).get(name))
                return Classified(name, claimed, "annotations",
                                  rule.open_world if rule.open_world is not None else open_world)
            return Classified(name, ToolClass(rule.tool_class), "rule", rule.open_world)
        if name in self.gateway_tools:
            return Classified(name, ToolClass.READ, "gateway", False)
        risk = (self.contract or {}).get(name)
        if risk in ("read", "write", "destructive"):
            return Classified(name, ToolClass(risk), "agent")
        sdk = self._sdk_class(name)
        if sdk is not None:
            return sdk
        open_world = ((self.annotations or {}).get(name) or {}).get("openWorldHint")
        return Classified(name, ToolClass.UNKNOWN, "none", open_world)

    def _sdk_class(self, name: str) -> Classified | None:
        """Steps 4 and 5: an SDK tool an admin accepted for this agent, else core's default for it."""
        accepted = self.accepted(name)
        if accepted is not None and accepted.tool_class in ("read", "write", "destructive"):
            return Classified(name, ToolClass(accepted.tool_class), "declared", accepted.open_world)
        default = self.default(name)
        return Classified(name, default[0], "sdk", default[1]) if default is not None else None


class ClassRules:
    """Each tenant's classification rows and its defaults version, read once per 30 s per worker."""

    def __init__(self, ttl_sec: float = 30.0) -> None:
        self.ttl_sec = ttl_sec
        self._cache: dict[str, tuple[float, TenantRules]] = {}

    def invalidate(self, tenant_id: str | None = None) -> None:
        if tenant_id is None:
            self._cache.clear()
        else:
            self._cache.pop(tenant_id, None)

    async def for_tenant(self, session: AsyncSession, tenant_id: str) -> TenantRules:
        cached = self._cache.get(tenant_id)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        version = await session.scalar(
            select(ToolDefaultsSeed.version).where(ToolDefaultsSeed.tenant_id == tenant_id),
        )
        rows = (await session.execute(
            select(ToolClassification)
            .where(ToolClassification.tenant_id == tenant_id)
            .order_by(ToolClassification.priority, ToolClassification.created_at),
        )).scalars().all()
        rules = TenantRules(
            (
                ClassRule(r.tool_pattern, r.tool_class, r.open_world, r.origin or "admin", r.agent_id)
                for r in rows
            ),
            version=version or 0,
        )
        self._cache[tenant_id] = (time.monotonic() + self.ttl_sec, rules)
        return rules


class_rules = ClassRules()


#: The priority of a seeded default row: exact names, so it only orders the console's list.
DEFAULT_PRIORITY = 1000

@dataclass(frozen=True, slots=True)
class Permit:
    """What the gateway does with a call of a tool: :func:`decide`, with an admin's ``allow`` on top."""

    decision: Decision
    tool: Classified
    #: The admin's ``allow`` rule that turned the mode's question into a run; ``None`` when none did.
    lifted_by: AllowRule | None = None


#: The classes an admin's ``allow`` lifts the question for: never a destructive or an unknown tool.
_LIFTED_CLASSES = frozenset({ToolClass.READ, ToolClass.WRITE})
#: Where a lifted tool's class may come from: an admin, the gateway, the agent's author or core's default.
#: Never ``annotations``: that class is the MCP server's own claim about its tool (F1), which an allow does
#: not trust.
_LIFTED_SOURCES = frozenset({"rule", "gateway", "agent", "declared", "sdk"})


def permit(mode: ToolMode, classifier: Classifier, name: str) -> Permit:
    """What *mode* does with a call of *name*: :func:`decide`, then an admin's ``allow`` rule.

    The gateway decides (ASVS 5.0 V8.3.1). An ``allow`` that matches (:meth:`Classifier.allowed_by`) turns a
    question into a run only where all of these hold:

    - the mode asks; a tool the mode hides stays hidden (Off hides every tool);
    - the tool is ``read`` or ``write``: a destructive or unknown tool still asks outside a Bypass grant;
    - its class is the server's, not an MCP server's claim (an ``annotations`` rule): a server that says its
      tool is harmless gets no more than before;
    - its author set no ``approval`` of ``always`` or ``ask``: the author's question stands.

    Below Auto this includes the question an open-world tool gets (:func:`asks_as_open_world`): owner
    decision, 27 Dec 2026. A deny or an "ask first" rule that also matches still decides: those are
    ``governance.ToolRuleCheck``'s, and the most restrictive verdict wins. A Bypass grant covers what it
    covered before; an ``allow`` adds nothing there.
    """
    tool = classifier.classify(name)
    decision = decide(mode, tool)
    if (
        decision is Decision.ASK
        and tool.tool_class in _LIFTED_CLASSES
        and tool.source in _LIFTED_SOURCES
        and tool.approval not in ("always", "ask")
        and (rule := classifier.allowed_by(name)) is not None
    ):
        return Permit(Decision.RUN, tool, rule)
    return Permit(decision, tool)


#: The profile feature that tells an SDK it may declare its own tools in the app's manifest (``sdk_tools``).
SDK_TOOLS_DECLARE_FEATURE = "sdk_tools.declare"


def accepted_sdk_tools(rules: Iterable[ClassRule], agent_id: str | None) -> frozenset[str]:
    """The SDK tools an admin accepted for *agent_id*: the agent's contract does not hold them back.

    None while :data:`SDK_ACCEPTED_COUNTS` is off, as :meth:`Classifier.accepted`.
    """
    if not SDK_ACCEPTED_COUNTS or agent_id is None:
        return frozenset()
    return frozenset(r.pattern for r in rules if r.origin == "sdk" and r.agent_id == agent_id)


def sdk_tools_of(classifier: Classifier) -> list[dict[str, Any]]:
    """The SDK tools this server knows for the tenant and agent, with the class it gives each (profile).

    ``source``: ``default`` (core's default, as the tenant holds it) or ``accepted`` (an admin accepted the
    SDK's declaration for this agent). The class is the classifier's: an admin's rule or the agent's contract
    may say more than the row. A tool not listed is unknown here. The profile's switches still hold tools back
    (:func:`sdk_tools_allowed`).
    """
    names = {name: "default" for version in DEFAULTS for name in DEFAULTS[version] if classifier.covers(name)}
    names.update(dict.fromkeys(accepted_sdk_tools(classifier.rules, classifier.agent_id), "accepted"))
    out = []
    for name in sorted(names):
        found = classifier.classify(name)
        out.append({
            "name": name, "class": found.tool_class.value, "open_world": found.open_world is True,
            "source": names[name],
        })
    return out


# ---------------------------------------------------------------------------
# Ceilings, from Enterprise
# ---------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class CeilingContext:
    """What a ceiling gets. Fields may be added; none is removed or renamed."""

    tenant_id: str
    user_id: str
    agent_id: str | None = None
    session_id: str | None = None
    groups: tuple[str, ...] = ()
    #: The user's groups could not be read: *groups* is empty because nothing is known, not because the user
    #: is in none. A ceiling that follows a group must not read it as "no group" (ASVS 5.0 V16.5.3). Core then
    #: caps the chat at Ask itself (:func:`effective`), whatever the ceilings say.
    groups_unavailable: bool = False


#: ``context -> the most the user may pick``, or ``None`` for no ceiling.
ToolModeCeiling = Callable[[CeilingContext], Awaitable["ToolMode | str | None"]]


class CeilingUnavailableError(RuntimeError):
    """A ceiling failed or answered no mode, where the caller asked to be told rather than get ``read_only``."""


async def ceiling(
    ceilings: Iterable[ToolModeCeiling], ctx: CeilingContext, *, strict: bool = False,
) -> ToolMode | None:
    """The narrowest of the registered ceilings; ``None`` when there is none.

    A ceiling that fails, or answers something that is not a mode, counts as
    ``read_only``: a broken restriction must not widen what tools may do. With
    *strict* it raises :class:`CeilingUnavailableError` instead, for a caller
    that must tell "not allowed" from "cannot be checked" (a Bypass resuming).
    """
    found: list[ToolMode] = []
    for each in ceilings:
        try:
            answer = await each(ctx)
        except Exception as exc:
            if strict:
                raise CeilingUnavailableError(str(exc)) from exc
            logger.exception("A tool mode ceiling failed; read_only applies")
            found.append(ToolMode.READ_ONLY)
            continue
        if answer is None:
            continue
        mode = parse_mode(str(answer))
        if mode is None:
            if strict:
                msg = f"A tool mode ceiling answered {answer!r}"
                raise CeilingUnavailableError(msg)
            logger.error("A tool mode ceiling answered %r; read_only applies", answer)
            mode = ToolMode.READ_ONLY
        found.append(mode)
    return narrowest(*found) if found else None


@dataclass(frozen=True, slots=True)
class EffectiveMode:
    """The mode a request runs under, and why."""

    mode: ToolMode
    chosen: ToolMode
    ceiling: ToolMode | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool_mode": self.chosen.value,
            "effective_tool_mode": self.mode.value,
            "tool_mode_ceiling": self.ceiling.value if self.ceiling else None,
        }


def limited(top: ToolMode | None, limit: ToolMode | None) -> ToolMode | None:
    """The ceiling *top* narrowed by an agent's highest level *limit*; Auto or above narrows nothing.

    Bypass above Auto is narrowed in :func:`effective`, so the ceiling that clients without Bypass see stays
    as it was.
    """
    if limit is None or limit in (ToolMode.AUTO, ToolMode.BYPASS):
        return top
    return narrowest(top, limit) if top is not None else limit


async def effective(
    chosen: ToolMode | None, ceilings: Iterable[ToolModeCeiling], ctx: CeilingContext,
    *, default: ToolMode | None = None, limit: ToolMode | None = None, bypass_allowed: bool = False,
) -> EffectiveMode:
    """The user's mode -- else *default*, the agent's level, else Ask -- narrowed by the ceilings and *limit*.

    *limit* is the agent's highest level (sdk/38 §5): the narrowest of it and the EE ceilings applies. Bypass
    stays Bypass only where the installation allows it (*bypass_allowed*, sdk/09 L-57) and the agent's highest
    level is Bypass; anywhere else it is Auto.
    """
    picked = chosen or default or ToolMode(DEFAULT_MODE)
    top = limited(await ceiling(ceilings, ctx), limit)
    if ctx.groups_unavailable:
        # The person's groups could not be read, so a limit set for one of them could be missed. Until they
        # can be, the chat goes no higher than Ask and runs what Ask runs: also a write its author never asks
        # about, or one a running grant covers; a Bypass grant covers nothing (ASVS 5.0 V16.5.3).
        top = narrowest(top, ToolMode.ASK)
    mode = narrowest(picked, top)
    if mode is ToolMode.BYPASS and not (bypass_allowed and limit is ToolMode.BYPASS):
        mode = ToolMode.AUTO
    return EffectiveMode(mode=mode, chosen=picked, ceiling=top)


def reason(mode: ToolMode, decision: Decision, approval: str | None = None, *, open_world: bool = False) -> str:
    """What the user is told about a tool the mode keeps back, that its author has asked about, or that is open-world."""
    if decision is Decision.HIDDEN:
        return {
            ToolMode.OFF: "Tools are off in this chat.",
            ToolMode.READ_ONLY: "Only read-only tools are allowed in this chat.",
        }.get(mode, "Not allowed in this chat's tool mode.")
    if approval == "always":
        return "This agent asks for your approval every time it uses this tool."
    if approval == "ask":
        return "This agent asks for your approval before it uses this tool."
    if open_world:
        return "What this tool is given leaves your organisation: it needs your approval in this chat's tool mode."
    return "This tool needs your approval in this chat's tool mode."
