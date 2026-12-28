"""Authenticated explicit host checks share central policy, never a model/native executor."""

from __future__ import annotations

import json
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import AgentClientEvent, PolicyDecisionRecord, ProviderType, ToolRule
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import tool_classes as tc
from tests.test_agent_routes import AGENT_ID, _Backend, _headers, _profile
from tests.test_gateway_pipeline_combined import _seed
from tests.test_governance import _rule

SCHEMA = "a" * 64
pytest_plugins = ("tests.test_agent_routes",)


def command(**changes: Any) -> dict[str, Any]:
    return {
        "name": "nc_actions_undo",
        "arguments": {"action_id": "fixture-action"},
        "tool_mode": "auto",
        "origin": "user_history",
        "phase": "prepare",
        "schema_sha256": SCHEMA,
        **changes,
    }


async def configure(db: AsyncSession, backend: _Backend, name: str = "nc_actions_undo") -> None:
    await _seed(db, provider=ProviderType.VLLM, pii=None)
    backend.put(
        _profile(
            host_tool_contract=(
                {
                    "name": name,
                    "risk": "destructive",
                    "schema_sha256": SCHEMA,
                },
            ),
        ),
    )
    gov.tool_rules.invalidate()
    tc.class_rules.invalidate()


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["nc_actions_undo", "nc_actions_redo", "nc_actions_reconcile", "nc_actions_revalidate"])
async def test_direct_command_is_individual_and_the_actor_is_authenticated(
    name: str, client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    await configure(db_session, backend, name)
    response = await client.post(
        "/v1/agents/eplan-assistant/tools/check", headers=_headers(), json=command(name=name),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["decision"], body["tool_class"]) == ("ask", "destructive")
    assert body["principal"]["user_id"] == "11111111-1111-1111-1111-111111111111"
    assert body["principal"]["device_id"] == "device-7"
    prepared = {
        key: body[value]
        for key, value in [
            ("prepared_profile", "profile_stamp"),
            ("prepared_arguments", "arguments_stamp"),
            ("prepared_decision", "decision_stamp"),
        ]
    }
    checked = await client.post(
        "/v1/agents/eplan-assistant/tools/check",
        headers=_headers(),
        json=command(name=name, phase="dispatch", **prepared),
    )
    assert checked.status_code == 200, checked.text
    assert checked.json()["decision_stamp"] == body["decision_stamp"]
    events = (
        (
            await db_session.execute(
                select(AgentClientEvent).where(
                    AgentClientEvent.type == "host_tool.checked",
                ),
            )
        )
        .scalars()
        .all()
    )
    assert len(events) == 2
    assert all(
        "action_id" not in json.dumps(event.data)
        and "fixture-action" not in json.dumps(event.data)
        for event in events
    )


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["off", "read_only"])
async def test_restrictive_mode_never_authorizes_history_mutation(
    mode: str, client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    await configure(db_session, backend)
    result = await client.post(
        "/v1/agents/eplan-assistant/tools/check",
        headers=_headers(),
        json=command(tool_mode=mode),
    )
    assert result.status_code == 200, result.text
    assert result.json()["decision"] == "deny"


@pytest.mark.anyio
@pytest.mark.parametrize(("approval", "floor"), [(None, False), ("always", True)])
async def test_a_tool_its_author_marks_always_is_reported_as_a_floor_item(
    approval: str | None, floor: bool, client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    await configure(db_session, backend)
    tool = {"name": "nc_actions_undo", "risk": "write", "schema_sha256": SCHEMA}
    if approval is not None:
        tool["approval"] = approval
    backend.put(_profile(host_tool_contract=(tool,)))
    result = await client.post(
        "/v1/agents/eplan-assistant/tools/check", headers=_headers(), json=command(tool_mode="ask"),
    )
    assert result.status_code == 200, result.text
    assert (result.json()["decision"], result.json()["required_by_rule"]) == ("ask", floor)


@pytest.mark.anyio
async def test_current_central_deny_rule_is_used(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    await configure(db_session, backend)
    await _rule(db_session, "nc_actions_*", "deny", "History is disabled here.")
    gov.tool_rules.invalidate()
    result = await client.post(
        "/v1/agents/eplan-assistant/tools/check", headers=_headers(), json=command(),
    )
    assert result.status_code == 200, result.text
    assert result.json()["decision"] == "deny"


@pytest.mark.anyio
async def test_a_deny_for_one_agent_holds_by_the_agents_id(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    """The gateway matches an agent's rule by the agent's id.

    The backend stores the id whatever the admin typed (slug or id, any case). A rule that kept a slug would
    match nothing, so the backend refuses to save one.
    """
    await configure(db_session, backend)
    db_session.add(ToolRule(tenant_id="tenant-a", name="by slug", tool_pattern="nc_actions_*", action="deny",
                            message="Not by slug.", category="tool_rule", agent_id="eplan-assistant"))
    await db_session.flush()
    gov.tool_rules.invalidate()
    by_slug = await client.post("/v1/agents/eplan-assistant/tools/check", headers=_headers(), json=command())
    assert by_slug.json()["decision"] == "ask"
    db_session.add(ToolRule(tenant_id="tenant-a", name="by id", tool_pattern="nc_actions_*", action="deny",
                            message="History is off for this agent.", category="tool_rule", agent_id=AGENT_ID))
    await db_session.flush()
    gov.tool_rules.invalidate()
    by_id = await client.post("/v1/agents/eplan-assistant/tools/check", headers=_headers(), json=command())
    assert by_id.json()["decision"] == "deny"


@pytest.mark.anyio
async def test_a_command_an_allow_lets_run_names_the_rule_and_is_recorded(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    """F12 on the host check: a write command runs unasked in Ask only through an admin's allow, and says so.

    The message names the rule, and a decision record names it too (outcome ``allowed``), as in the chat paths.
    """
    await configure(db_session, backend)
    backend.put(_profile(host_tool_contract=({"name": "nc_actions_undo", "risk": "write", "schema_sha256": SCHEMA},)))
    asked = await client.post(
        "/v1/agents/eplan-assistant/tools/check", headers=_headers(), json=command(tool_mode="ask"),
    )
    assert asked.status_code == 200, asked.text
    assert asked.json()["decision"] == "ask"
    await _rule(db_session, "nc_actions_*", "allow", "History may run.")
    gov.tool_rules.invalidate()
    result = await client.post(
        "/v1/agents/eplan-assistant/tools/check", headers=_headers(), json=command(tool_mode="ask"),
    )
    assert result.status_code == 200, result.text
    body = result.json()
    assert body["decision"] == "run"
    assert body["message"] == 'Runs without asking: administrator rule "nc_actions_*" (allow).'
    rule_id = (await db_session.execute(select(ToolRule.id))).scalar_one()
    [record] = (await db_session.execute(
        select(PolicyDecisionRecord).where(PolicyDecisionRecord.outcome == "allowed"),
    )).scalars().all()
    assert (record.outcome, record.tool_id, record.policy_id) == ("allowed", "nc_actions_undo", str(rule_id))
    assert body["decision_id"] == str(record.id)


@pytest.mark.anyio
async def test_no_contract_and_unpinned_schema_fail_closed(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    await configure(db_session, backend)
    absent = await client.post(
        "/v1/agents/eplan-assistant/tools/check",
        headers=_headers(),
        json=command(name="made_up_tool"),
    )
    assert absent.status_code == 200 and absent.json()["decision"] == "deny"
    backend.put(
        _profile(
            host_tool_contract=({"name": "nc_actions_undo", "risk": "destructive"},),
        ),
    )
    # Agent directory has a documented cache boundary; explicitly invalidate in this fixture.
    backend.agents.clear()
    backend.put(
        _profile(
            slug="unpinned",
            host_tool_contract=({"name": "nc_actions_undo", "risk": "destructive"},),
        ),
    )
    unpinned = await client.post(
        "/v1/agents/unpinned/tools/check", headers=_headers(), json=command(),
    )
    assert (
        unpinned.status_code == 409
        and unpinned.json()["error"]["code"] == "host_schema_required"
    )


@pytest.mark.anyio
async def test_a_model_call_is_checked_without_a_pinned_schema_but_a_pinned_one_must_match(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    """The model-call recheck adds the current policy to a call the model already made under the contract: an agent
    whose contract pins no schema keeps its tools (a person's command still needs the pin); a pinned schema that
    differs is refused for every origin."""
    await configure(db_session, backend)
    changed = await client.post(
        "/v1/agents/eplan-assistant/tools/check",
        headers=_headers(),
        json=command(origin="model_tool", call_id="model-call-2", schema_sha256="b" * 64),
    )
    assert changed.status_code == 409 and changed.json()["error"]["code"] == "host_schema_changed"
    backend.agents.clear()
    backend.put(
        _profile(slug="unpinned", host_tool_contract=({"name": "nc_actions_undo", "risk": "destructive"},)),
    )
    model = await client.post(
        "/v1/agents/unpinned/tools/check",
        headers=_headers(),
        json=command(origin="model_tool", call_id="model-call-1"),
    )
    assert model.status_code == 200, model.text
    assert model.json()["decision"] in ("ask", "allow", "deny")
    person = await client.post("/v1/agents/unpinned/tools/check", headers=_headers(), json=command())
    assert person.status_code == 409 and person.json()["error"]["code"] == "host_schema_required"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        {"arguments": {"action_id": "different"}},
        {"prepared_profile": "b" * 64},
        {"schema_sha256": "b" * 64},
    ],
)
async def test_changed_arguments_profile_or_schema_never_reuses_a_review(
    change: dict[str, Any],
    client: AsyncClient,
    db_session: AsyncSession,
    backend: _Backend,
) -> None:
    await configure(db_session, backend)
    prepared = (
        await client.post(
            "/v1/agents/eplan-assistant/tools/check", headers=_headers(), json=command(),
        )
    ).json()
    fields = {
        "prepared_profile": prepared["profile_stamp"],
        "prepared_arguments": prepared["arguments_stamp"],
        "prepared_decision": prepared["decision_stamp"],
        **change,
    }
    response = await client.post(
        "/v1/agents/eplan-assistant/tools/check",
        headers=_headers(),
        json=command(phase="dispatch", **fields),
    )
    assert response.status_code == 409, response.text


@pytest.mark.anyio
async def test_missing_auth_or_claimed_risk_is_not_accepted(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    await configure(db_session, backend)
    anonymous = await client.post(
        "/v1/agents/eplan-assistant/tools/check", json=command(),
    )
    assert anonymous.status_code in (401, 403)
    forged = await client.post(
        "/v1/agents/eplan-assistant/tools/check",
        headers=_headers(),
        json=command(tool_class="read"),
    )
    assert forged.status_code == 400


@pytest.mark.anyio
async def test_model_host_origin_is_discoverable_and_audited_without_arguments(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    await configure(db_session, backend)
    profile = await client.get("/v1/agents/eplan-assistant/profile", headers=_headers())
    assert profile.status_code == 200, profile.text
    assert "host_tools.dispatch_check" in profile.json()["features"]
    response = await client.post(
        "/v1/agents/eplan-assistant/tools/check", headers=_headers(),
        json=command(origin="model_tool", call_id="model-call-1"),
    )
    assert response.status_code == 200, response.text
    assert response.json()["decision"] == "ask"
    events = (await db_session.execute(select(AgentClientEvent).where(
        AgentClientEvent.type == "host_tool.checked",
    ))).scalars().all()
    assert len(events) == 1
    assert events[0].data["origin"] == "model_tool"
    assert events[0].data["call_id"] == "model-call-1"
    assert "fixture-action" not in json.dumps(events[0].data)


@pytest.mark.anyio
@pytest.mark.parametrize("change", [{"origin": "user_history"}, {"call_id": "model-call-2"}])
async def test_prepared_model_call_cannot_change_attribution(
    change: dict[str, Any], client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    await configure(db_session, backend)
    response = await client.post(
        "/v1/agents/eplan-assistant/tools/check", headers=_headers(),
        json=command(origin="model_tool", call_id="model-call-1"),
    )
    assert response.status_code == 200, response.text
    before = response.json()
    body = command(origin="model_tool", call_id="model-call-1", phase="dispatch",
                   prepared_profile=before["profile_stamp"], prepared_arguments=before["arguments_stamp"],
                   prepared_decision=before["decision_stamp"])
    body.update(change)
    after = await client.post("/v1/agents/eplan-assistant/tools/check", headers=_headers(), json=body)
    assert after.status_code == 409, after.text
    assert after.json()["error"]["code"] == "host_command_changed"


@pytest.mark.anyio
async def test_model_host_recheck_refuses_a_rule_added_during_approval(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    await configure(db_session, backend)
    response = await client.post(
        "/v1/agents/eplan-assistant/tools/check", headers=_headers(),
        json=command(origin="model_tool", call_id="model-call-1"),
    )
    assert response.status_code == 200, response.text
    before = response.json()
    await _rule(db_session, "nc_actions_*", "deny", "Changed while approval was open.")
    gov.tool_rules.invalidate()
    after = await client.post(
        "/v1/agents/eplan-assistant/tools/check", headers=_headers(),
        json=command(origin="model_tool", call_id="model-call-1", phase="dispatch",
                     prepared_profile=before["profile_stamp"], prepared_arguments=before["arguments_stamp"],
                     prepared_decision=before["decision_stamp"]),
    )
    assert after.status_code == 409, after.text


@pytest.mark.anyio
async def test_model_host_origin_requires_a_call_id(
    client: AsyncClient, db_session: AsyncSession, backend: _Backend,
) -> None:
    await configure(db_session, backend)
    response = await client.post(
        "/v1/agents/eplan-assistant/tools/check", headers=_headers(), json=command(origin="model_tool"),
    )
    assert response.status_code == 400
