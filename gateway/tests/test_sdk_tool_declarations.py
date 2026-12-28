"""An SDK declares its own tools in the app's manifest (``sdk_tools``); an admin accepts them per agent.

A declaration is a proposal: nothing changes until an admin accepts it, for that agent and that exact name
(ASVS 5.0 V8.3.1). The profile tells the SDK what the server holds (``sdk_tools``) and that it may declare
(``features``: ``sdk_tools.declare``).
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ToolClassification
from faden_gateway.services.gateway import tool_classes as tc
from faden_gateway.web.api.v1.agents import apply_agent
from tests.test_agent_routes import (  # noqa: F401
    AGENT_ID,
    MANIFEST,
    MANIFEST_URL,
    OTHER_AGENT_ID,
    _Backend,
    _headers,
    _kept,
    _names,
    _profile,
    _tool,
    backend,
    manifests,
)

PROFILE_URL = "/v1/agents/eplan-assistant/profile"
UPDATE_PLAN = {
    "name": "update_plan", "class": "read", "open_world": False,
    "description": "Shows and updates the plan card in the chat.",
    "parameters": {"type": "object", "properties": {"steps": {"type": "array"}}},
}


@pytest.fixture(autouse=True)
def _fresh_rules() -> Iterator[None]:
    tc.class_rules.invalidate()
    yield
    tc.class_rules.invalidate()


async def _accept(db: AsyncSession, name: str, agent_id: str, tool_class: str = "read") -> None:
    db.add(ToolClassification(
        tenant_id="tenant-a", tool_pattern=name, tool_class=tool_class, priority=1000, origin="sdk",
        agent_id=agent_id, declared_by="dotnet 0.3.8",
    ))
    await db.flush()
    tc.class_rules.invalidate()


def test_an_accepted_sdk_tool_passes_the_contract_and_a_declared_one_does_not() -> None:
    """F1, F13: with a contract, an SDK tool waits for the admin's accept; after it, the contract lets it through."""
    tools = [_tool("read_page"), _tool("update_plan"), _tool("ask_person")]
    shaped, held = apply_agent(_profile(), {"messages": [], "tools": tools})
    assert _names(shaped) == ["read_page"]
    assert sorted(t["function"]["name"] for t in held) == ["ask_person", "update_plan"]

    shaped, held = apply_agent(_profile(), {"messages": [], "tools": tools}, accepted_sdk=frozenset({"update_plan"}))
    assert _names(shaped) == ["read_page", "update_plan"]
    assert [t["function"]["name"] for t in held] == ["ask_person"]


def test_accepting_a_reserved_sdk_name_does_not_pass_the_profiles_switches() -> None:
    """The SDKs' reserved tools stay with the profile's switches (local MCP, local skills), accepted or not."""
    tools = [_tool("read_page"), _tool("web_search"), _tool("run_skill_script")]
    shaped, _ = apply_agent(
        _profile(), {"messages": [], "tools": tools}, accepted_sdk=frozenset({"web_search", "run_skill_script"}),
    )
    assert _names(shaped) == ["read_page"]


@pytest.mark.anyio
async def test_the_manifest_keeps_the_sdks_tools_as_a_proposal(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, manifests: None,  # noqa: F811
) -> None:
    r = await client.put(MANIFEST_URL, headers=_headers(), json={**MANIFEST, "sdk_tools": [UPDATE_PLAN]})
    assert r.status_code == 200, r.text
    [row] = await _kept(db_session)
    [kept] = row.manifest["sdk_tools"]
    assert (kept["name"], kept["class"], kept["open_world"]) == ("update_plan", "read", False)
    assert len(kept["schema_sha256"]) == 64
    # Kept, not applied: the class rows hold nothing for it, so it is unknown.
    rules = await tc.class_rules.for_tenant(db_session, "tenant-a")
    assert tc.accepted_sdk_tools(rules, AGENT_ID) == frozenset()
    found = tc.Classifier(rules=rules, agent_id=AGENT_ID).classify("update_plan")
    assert found.tool_class is tc.ToolClass.UNKNOWN


@pytest.mark.anyio
async def test_a_declared_run_skill_script_is_dropped_not_kept(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, manifests: None,  # noqa: F811
) -> None:
    """An SDK that declares all its own tools may name ``run_skill_script``: the manifest stands, the name goes."""
    reserved = {**UPDATE_PLAN, "name": "run_skill_script"}
    r = await client.put(MANIFEST_URL, headers=_headers(), json={**MANIFEST, "sdk_tools": [UPDATE_PLAN, reserved]})
    assert r.status_code == 200, r.text
    [row] = await _kept(db_session)
    assert [t["name"] for t in row.manifest["sdk_tools"]] == ["update_plan"]


@pytest.mark.anyio
async def test_a_manifest_without_sdk_tools_is_stored_as_before(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, manifests: None,  # noqa: F811
) -> None:
    """A manifest from an older SDK keeps its digest: no empty ``sdk_tools`` is added to what is stored."""
    r = await client.put(MANIFEST_URL, headers=_headers(), json=MANIFEST)
    assert r.status_code == 200, r.text
    [row] = await _kept(db_session)
    assert "sdk_tools" not in row.manifest


@pytest.mark.parametrize("bad", [
    [UPDATE_PLAN, UPDATE_PLAN],  # the same name twice
    [{**UPDATE_PLAN, "name": "Update-Plan"}],  # not an SDK tool name
    [{**UPDATE_PLAN, "name": "read_page"}],  # an app tool of the same manifest
    [{**UPDATE_PLAN, "class": "harmless"}],
    [{**UPDATE_PLAN, "description": "x" * 1001}],
    [{**UPDATE_PLAN, "parameters": {"description": "x" * 40_000}}],
    [{**UPDATE_PLAN, "name": f"tool_{n}"} for n in range(51)],  # too many
], ids=["twice", "name", "app-tool", "class", "description", "parameters", "too-many"])
@pytest.mark.anyio
async def test_a_declaration_is_checked(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend, manifests: None, bad: list,  # noqa: F811
) -> None:
    r = await client.put(MANIFEST_URL, headers=_headers(), json={**MANIFEST, "sdk_tools": bad})
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "invalid_manifest"


@pytest.mark.anyio
async def test_the_profile_lists_what_the_server_holds_for_this_agent(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,  # noqa: F811
) -> None:
    r = await client.get(PROFILE_URL, headers=_headers())
    assert r.status_code == 200, r.text
    body = r.json()
    assert tc.SDK_TOOLS_DECLARE_FEATURE in body["features"]
    listed = {t["name"]: t for t in body["sdk_tools"]}
    assert set(listed) == set(tc.SDK_TOOLS), "core's defaults, nothing declared yet"
    assert listed["web_search"] == {"name": "web_search", "class": "read", "open_world": True, "source": "default"}

    await _accept(db_session, "update_plan", AGENT_ID)
    await _accept(db_session, "ask_person", OTHER_AGENT_ID)
    listed = {t["name"]: t for t in (await client.get(PROFILE_URL, headers=_headers())).json()["sdk_tools"]}
    assert listed["update_plan"] == {"name": "update_plan", "class": "read", "open_world": False, "source": "accepted"}
    assert "ask_person" not in listed, "accepted for another agent"


@pytest.mark.anyio
async def test_features_name_the_declaration(client: AsyncClient, backend: _Backend) -> None:  # noqa: F811
    r = await client.get("/v1/features", headers=_headers())
    assert r.status_code == 200, r.text
    assert tc.SDK_TOOLS_DECLARE_FEATURE in r.json()["features"]
