"""The SDKs' own tools their apps declare, against what an admin accepted: proposals accepted one by one.

An SDK lists its own tools in the app's manifest (``sdk_tools``, gateway ``agent_manifests.py``), each with
the class it proposes. The gateway keeps the manifest and applies none of it: an SDK tool counts only once an
admin accepted it for the agent, by its exact name (``llm_gateway_tool_classification``, ``origin`` ``sdk``;
the gateway's ``tool_classes.Classifier``, ASVS 5.0 V8.3.1). Until then it is unknown, and held back where the
agent has a contract.

The declared set varies from run to run (an SDK declares only the tools it offers in that run), and each
variant is a manifest of its own (its own ``sha256``). So the declarations of an app's current version are
taken by name, as the union of all its manifests; an older version of the app no longer counts. Where they
disagree on a name's class or open-world mark, the stricter one is shown and the tool is flagged
(``variants_disagree``).

Per agent and name this says:

- ``proposed``: a current app declares it; nobody accepted it;
- ``accepted``: accepted, and no current app proposes a riskier class or a wider reach;
- ``changed``: accepted, but a current app now proposes a riskier class, or open-world where the accepted
  row is not, or a manifest first seen after the accept proposes another class. A new proposal, never an
  automatic change: the class the admin accepted still holds until an admin acts (accepting again confirms).

Accepted SDK tools no current app declares are listed too (``declared: false``), so an admin can withdraw
them. The SDKs declare all their own tools, core's defaults among them: a name the tenant's defaults cover
(``tool_defaults.covered``) is the defaults' to classify, not a proposal.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

#: Manifests seen within this long count as current (as for the app review).
CURRENT_DAYS = 90
#: Whether an admin can accept an SDK tool. Not in 0.7.5: an accept binds a class to a tool name, and an
#: app's tool or a local MCP server's tool may carry the same name as an SDK's own tool (``delegate``, say).
#: The class would reach that tool too: a destructive tool so named would run unasked as a write tool, where
#: as unknown it asks. The gateway ignores every accepted row as well (``tool_classes.SDK_ACCEPTED_COUNTS``).
#: Deny by default, ASVS 5.0 V8.3.1. The proposals stay listed, so an admin sees what the SDKs bring.
ACCEPTING = False
#: Why an accept is refused while :data:`ACCEPTING` is off: the rule, as the console shows it.
ACCEPT_REFUSED = (
    "No SDK tool can be accepted in this version. An app's tool or a local MCP server's tool may carry the "
    "same name, and the accepted class would reach that tool too. The tool stays unclassified, so it asks "
    "before it runs."
)
_RISK = {"unknown": -1, "read": 0, "write": 1, "destructive": 2}

#: The current app manifests of one tenant, which may declare SDK tools, newest first (gateway database).
SDK_MANIFEST_SQL = """
SELECT agent_id, app_name, app_version, manifest, first_seen_at, last_seen_at
FROM agent_client_manifest
WHERE tenant_id = :tenant_id AND source = 'app' AND last_seen_at >= :since
ORDER BY last_seen_at DESC LIMIT 5000
"""

Status = Literal["proposed", "accepted", "changed"]


@dataclass
class SdkTool:
    """One SDK tool for one agent: what its apps propose, and what an admin accepted."""

    agent_id: str
    name: str
    status: Status = "proposed"
    #: The riskiest class a current app proposes (``unknown`` when none says).
    declared_class: str = "unknown"
    declared_open_world: bool = False
    #: The current manifests disagree on its class or open-world mark: the stricter one is shown.
    variants_disagree: bool = False
    declared: bool = False
    #: Whether an admin can accept it: only while :data:`ACCEPTING` is on, and only a declared tool.
    acceptable: bool = False
    declared_by: list[str] = field(default_factory=list)
    apps: list[str] = field(default_factory=list)
    description: str | None = None
    schema_sha256: list[str] = field(default_factory=list)
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    #: The accepted row, when there is one: its id, class and open-world mark.
    accepted_id: str | None = None
    accepted_class: str | None = None
    accepted_open_world: bool | None = None

    def as_dict(self) -> dict[str, Any]:
        """The tool as the console gets it."""
        out = dict(self.__dict__)
        for key in ("first_seen_at", "last_seen_at"):
            out[key] = out[key].isoformat() if out[key] else None
        return out


def _manifest(row: Mapping[str, Any]) -> dict[str, Any]:
    manifest = row["manifest"]
    return json.loads(manifest) if isinstance(manifest, str) else dict(manifest or {})


def _sdk_label(manifest: Mapping[str, Any]) -> str | None:
    sdk = manifest.get("sdk") or {}
    language = str(sdk.get("language") or "").strip()
    return f"{language} {sdk.get('version') or ''}".strip() if language else None


def current_versions(manifests: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The manifests of each app's current version, per agent: every variant of the version seen last."""
    newest: dict[tuple[str, str], Mapping[str, Any]] = {}
    for row in manifests:
        key = (str(row["agent_id"]), str(row["app_name"]))
        if key not in newest or row["last_seen_at"] > newest[key]["last_seen_at"]:
            newest[key] = row
    return [
        row for row in manifests
        if row["app_version"] == newest[(str(row["agent_id"]), str(row["app_name"]))]["app_version"]
    ]


def review(
    manifests: Sequence[Mapping[str, Any]],
    accepted: Sequence[Mapping[str, Any]],
    covered: Collection[str] = frozenset(),
) -> list[SdkTool]:
    """The SDK tools of a tenant's current manifests (rows of :data:`SDK_MANIFEST_SQL`), against *accepted*.

    *accepted*: the tenant's ``origin = 'sdk'`` classification rows (``id``, ``agent_id``, ``tool_pattern``,
    ``tool_class``, ``open_world``, and ``updated_at`` where known). *covered*: the names the tenant's
    defaults classify, left out of the declarations. By agent, then name.
    """
    found: dict[tuple[str, str], SdkTool] = {}
    #: Per agent and name: each manifest's (first seen, class, open-world) for it.
    said: dict[tuple[str, str], list[tuple[datetime | None, str, bool]]] = {}
    for row in current_versions(manifests):
        manifest = _manifest(row)
        label = _sdk_label(manifest)
        app = f"{row['app_name']} {row['app_version']}".strip()
        for declared in manifest.get("sdk_tools") or ():
            name = str(declared.get("name") or "")
            if not name or name in covered:
                continue
            key = (str(row["agent_id"]), name)
            tool = found.setdefault(key, SdkTool(agent_id=key[0], name=name))
            tool.declared = True
            tool.acceptable = ACCEPTING
            proposed = str(declared.get("class") or "unknown")
            open_world = declared.get("open_world") is True
            said.setdefault(key, []).append((row["first_seen_at"], proposed, open_world))
            if _RISK.get(proposed, -1) > _RISK.get(tool.declared_class, -1):
                tool.declared_class = proposed
            tool.declared_open_world = tool.declared_open_world or declared.get("open_world") is True
            tool.description = tool.description or declared.get("description")
            if label and label not in tool.declared_by:
                tool.declared_by.append(label)
            if app not in tool.apps:
                tool.apps.append(app)
            digest = declared.get("schema_sha256")
            if digest and digest not in tool.schema_sha256:
                tool.schema_sha256.append(digest)
            first, last = row["first_seen_at"], row["last_seen_at"]
            tool.first_seen_at = min(filter(None, (tool.first_seen_at, first)), default=None)
            tool.last_seen_at = max(filter(None, (tool.last_seen_at, last)), default=None)
    for key, says in said.items():
        found[key].variants_disagree = len({c for _, c, _ in says}) > 1 or len({o for _, _, o in says}) > 1
    for row in accepted:
        key = (str(row["agent_id"]), str(row["tool_pattern"]))
        tool = found.setdefault(key, SdkTool(agent_id=key[0], name=key[1]))
        tool.accepted_id = str(row["id"])
        tool.accepted_class = str(row["tool_class"])
        tool.accepted_open_world = row.get("open_world")
        riskier = _RISK.get(tool.declared_class, -1) > _RISK.get(tool.accepted_class, -1)
        wider = tool.declared_open_world and tool.accepted_open_world is not True
        since = row.get("updated_at")
        later = since is not None and any(
            seen is not None and seen > since and proposed != tool.accepted_class
            for seen, proposed, _ in said.get(key, ())
        )
        tool.status = "changed" if tool.declared and (riskier or wider or later) else "accepted"
    return sorted(found.values(), key=lambda t: (t.agent_id, t.name))


def declared_by_current_app(tools: Sequence[SdkTool], agent_id: str, name: str) -> SdkTool | None:
    """The reviewed tool *name* of *agent_id* when a current app declares it; else ``None``."""
    return next((t for t in tools if t.agent_id == agent_id and t.name == name and t.declared), None)
