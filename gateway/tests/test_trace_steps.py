"""The request log keeps what the gateway did for a request, step by step (``trace_steps.py``).

The console's trace drew 13 fixed stages for every request, also those that did not run (a PII scan with PII
off). The gateway now records the steps that ran, with their times, and the console draws those. A step keeps
counts, flags and short names only: never the prompt, the answer, or a tool's arguments or result.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import LLMGatewayRequestLog, ProviderType
from faden_gateway.services.extensions import registry
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import trace_steps
from faden_gateway.services.gateway.errors import GatewayError
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
from faden_gateway.services.gateway.pii_client import PIIClient, SanitizeResult
from faden_gateway.services.gateway.trace_steps import MAX_STEPS, ROOT, TraceRecorder, kept_attrs
from faden_gateway.services.registry import service_registry
from tests.test_gateway_knowledge_tools import CAN_CALL_TOOLS, _call, _Knowledge, _Model, _say
from tests.test_gateway_pipeline_combined import ALIAS, _Observability, _pii, _seed, _token
from tests.test_governance import _clean, _Policy  # noqa: F401 - _clean: the registry restored per test

QUESTION = "When is the launch? I am Alice Meyer."


@pytest.fixture(autouse=True)
def _pii_off() -> Any:
    service_registry.configure("pii", enabled=False, url=None)
    yield
    service_registry.configure("pii", enabled=False, url=None)


def _by_kind(steps: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [s for s in steps if s["kind"] == kind]


async def _steps(db: AsyncSession) -> list[dict[str, Any]]:
    row = (await db.execute(select(LLMGatewayRequestLog))).scalars().all()[-1]
    assert row.steps is not None
    return row.steps


async def _chat(client: AsyncClient, *, stream: bool = False, model: str = ALIAS) -> Any:
    return await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
        "model": model, "stream": stream, "messages": [{"role": "user", "content": QUESTION}],
    })


# ── The recorder ──────────────────────────────────────────────────


def test_steps_nest_under_the_request_and_end_with_the_response() -> None:
    rec = TraceRecorder(endpoint="/v1/chat/completions", stream=False)
    loop = rec.start("tools.loop")
    rec.end(rec.start("tool.call", parent=loop, label="knowledge_search", attrs={"round": 1}))
    rec.end(loop, attrs={"calls": 1, "rounds": 1})
    steps = rec.finish(status_code=200, finish_reason="stop")

    assert [s["kind"] for s in steps] == ["request", "tools.loop", "tool.call", "response"]
    root, loop_step, tool, response = steps
    assert root["id"] == ROOT and "parent_id" not in root and root["status"] == "ok"
    assert root["attrs"] == {"endpoint": "/v1/chat/completions", "stream": False}
    assert loop_step["parent_id"] == ROOT and tool["parent_id"] == loop_step["id"]
    assert tool["label"] == "knowledge_search" and tool["attrs"] == {"round": 1}
    assert all(isinstance(s["duration_ms"], int) for s in (root, loop_step, tool))
    assert response["attrs"] == {"status_code": 200, "finish_reason": "stop"} and "started_ms" not in response


def test_a_step_keeps_only_what_its_kind_allows() -> None:
    assert kept_attrs("model.call", {"tokens": 8, "prompt": "secret", "ttft_ms": float("nan")}) == {"tokens": 8}
    assert kept_attrs("route.model", {"model": "x" * 200}) == {}, "too long for a name"
    assert kept_attrs("route.model", {"model": "a\nb"}) == {}, "one line only"
    assert kept_attrs("intent.detect", {"label": "billing"}) == {}, "an unknown kind keeps nothing"

    rec = TraceRecorder()
    rec.end(rec.start("model.call", label="the whole prompt"), reason="Upstream said: no")
    model = _by_kind(rec.stored(), "model.call")[0]
    assert "label" not in model, "only a tool call keeps its label"
    assert model["reason"] == "error", "a reason is a code, never a message"


def test_a_step_that_raises_ends_as_an_error_with_its_code() -> None:
    rec = TraceRecorder()
    with pytest.raises(GatewayError), rec.step("route.model"):
        raise GatewayError(status_code=404, message="no such model", error_type="x", code="model_not_found")
    with pytest.raises(asyncio.CancelledError), rec.step("skills"):
        raise asyncio.CancelledError
    routing, skills = rec.stored()[1:]
    assert (routing["status"], routing["reason"]) == ("error", "model_not_found")
    assert (skills["status"], skills["reason"]) == ("error", "interrupted")


def test_a_step_left_running_ends_with_the_request() -> None:
    rec = TraceRecorder()
    rec.start("model.call")
    steps = rec.finish(status_code=200, interrupted=True)
    assert (steps[1]["status"], steps[1]["reason"]) == ("error", "interrupted")
    assert steps[-1]["status"] == "error" and steps[0]["status"] == "error"
    assert rec.finish(status_code=200) == steps, "finished once"


def test_a_provider_error_code_that_is_a_number_is_stored_as_error() -> None:
    # Some OpenAI-compatible servers send {"error": {"code": 400}}: the request's row must still be written.
    rec = TraceRecorder()
    rec.start("model.call")
    rec.fail_running(400)  # type: ignore[arg-type]
    steps = rec.finish(status_code=502)
    assert (steps[1]["status"], steps[1]["reason"]) == ("error", "error")


def test_a_long_tool_loop_is_capped_and_says_how_many_it_left_out() -> None:
    rec = TraceRecorder()
    for _ in range(MAX_STEPS + 5):
        rec.end(rec.start("tool.call"))
    steps = rec.finish(status_code=200)
    assert len(steps) == MAX_STEPS and steps[-1]["kind"] == "response", "the response always fits"
    assert steps[0]["attrs"]["dropped"] == 7, "the tool calls past the cap"


def test_a_lookup_that_found_nothing_is_skipped() -> None:
    rec = TraceRecorder()
    rec.end(rec.start("skills"))
    rec.amend(rec.last("skills"), status="skipped", reason="no_skill_used")
    skills = rec.stored()[1]
    assert (skills["status"], skills["reason"]) == ("skipped", "no_skill_used")


def test_every_kind_the_gateway_records_has_its_attributes_listed() -> None:
    assert set(trace_steps.ATTRS) >= {
        "request", "route.model", "route.provider", "model.call", "tools.loop", "tool.call", "response",
    }


# ── Recorded by the gateway ───────────────────────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
async def test_a_chat_with_a_tool_round_records_each_step_in_order(
    stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=CAN_CALL_TOOLS)
    fastapi_app.state.gateway_observability = _Observability()
    _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("knowledge_search", {"query": "launch date"}), _say("On 5 May [handbook.pdf]."))

    r = await _chat(client, stream=stream)
    assert r.status_code == 200, r.text
    steps = await _steps(db_session)

    ran = [s["kind"] for s in steps if s["status"] != "skipped"]
    assert ran[0] == "request" and ran[-1] == "response"
    assert ran.index("route.model") < ran.index("route.provider") < ran.index("model.call") < ran.index("tools.loop")
    first, second = _by_kind(steps, "model.call")
    loop = _by_kind(steps, "tools.loop")[0]
    tool = _by_kind(steps, "tool.call")[0]
    assert first["parent_id"] == ROOT and "round" not in first.get("attrs", {})
    assert second["parent_id"] == loop["id"] and second["attrs"]["round"] == 2
    assert (tool["parent_id"], tool["label"], tool["status"]) == (loop["id"], "knowledge_search", "ok")
    assert loop["attrs"] == {"calls": 1, "rounds": 1}
    # The test model reports usage with each whole answer, but in a stream only after the text round.
    assert first.get("attrs", {}).get("tokens") == (None if stream else 8) and second["attrs"]["tokens"] == 8
    assert _by_kind(steps, "skills")[0]["status"] == "skipped"
    assert _by_kind(steps, "response")[0]["attrs"]["status_code"] == 200
    assert all(s["status"] != "running" for s in steps)

    stored = json.dumps(steps)
    assert "launch" not in stored and "Alice" not in stored, "no prompt text"
    assert "handbook" not in stored and "Gates" not in stored, "no tool answer"


def _second_round(monkeypatch: pytest.MonkeyPatch, fails: str | None) -> None:
    """The model calls a tool, then answers: *fails* ``refused`` (no answer) or ``broken`` (it ends half way)."""
    model = _Model(monkeypatch, _call("knowledge_search", {"query": "launch date"}), _say("The code is bluebird."))
    scripted = LLMAdapter.completion

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
        answer = await scripted(self, **kwargs)
        if model.rounds or fails is None:
            return answer
        if fails == "refused":
            raise GatewayError(status_code=502, message="down", error_type="x", code="upstream_down")

        async def broken() -> Any:
            yield await anext(answer)
            raise ConnectionError

        return broken()

    monkeypatch.setattr(LLMAdapter, "completion", completion)


@pytest.mark.anyio
@pytest.mark.parametrize("fails", ["refused", "broken"])
async def test_a_model_that_fails_after_a_tool_round_ends_that_rounds_call(
    fails: str, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=CAN_CALL_TOOLS)
    fastapi_app.state.gateway_observability = _Observability()
    _Knowledge(monkeypatch)
    _second_round(monkeypatch, fails)

    await _chat(client, stream=True)
    steps = await _steps(db_session)
    first, second = _by_kind(steps, "model.call")
    assert first["status"] == "ok" and "reason" not in first, "the first round answered"
    assert (second["status"], second["reason"]) == ("error", "upstream_error")
    assert _by_kind(steps, "response")[0]["status"] == "error"


@pytest.mark.anyio
async def test_an_answer_refused_after_a_tool_round_ends_that_rounds_call(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=CAN_CALL_TOOLS)
    fastapi_app.state.gateway_observability = _Observability()
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.OUTPUT}, word="bluebird"))
    _Knowledge(monkeypatch)
    _second_round(monkeypatch, None)

    r = await _chat(client, stream=True)
    assert "bluebird" not in r.text
    steps = await _steps(db_session)
    # The model did its part, as in a first round that is refused: the check's own step says why it stopped.
    assert [(s["status"], s.get("reason")) for s in _by_kind(steps, "model.call")] == [("ok", None)] * 2
    assert [(s["status"], s["reason"]) for s in _by_kind(steps, "guard.output")] == [("error", "blocked")]


@pytest.mark.anyio
async def test_a_chat_without_tools_has_no_tool_steps_and_pii_off_is_only_skipped(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    _Model(monkeypatch, _say("On 5 May."))

    assert (await _chat(client)).status_code == 200
    steps = await _steps(db_session)
    assert not _by_kind(steps, "tool.call")
    assert all(s["status"] == "skipped" for s in _by_kind(steps, "pii.scan")), "no scan ran"
    assert _by_kind(steps, "model.call")[0]["status"] == "ok"


@pytest.mark.anyio
async def test_the_pii_scan_records_how_many_values_it_found_never_which(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=_pii("redact"))
    fastapi_app.state.gateway_observability = _Observability()
    _Model(monkeypatch, _say("Hello."))
    service_registry.configure("pii", enabled=True, url="http://pii.local")

    async def masks(self: PIIClient, *, payload: dict[str, Any], **kwargs: object) -> SanitizeResult:  # noqa: ARG001
        clean = json.loads(json.dumps(payload).replace("Alice Meyer", "<PERSON>"))
        return SanitizeResult(sanitized_payload=clean, entities_found=1, pii_detected=True,
                              entity_types={"PERSON": 1})

    monkeypatch.setattr(PIIClient, "sanitize", masks)
    assert (await _chat(client)).status_code == 200
    steps = await _steps(db_session)
    scan = _by_kind(steps, "pii.scan")[0]
    assert scan["status"] == "ok" and scan["attrs"] == {"entities": 1}
    assert "PERSON" not in json.dumps(steps) and "Alice" not in json.dumps(steps)


@pytest.mark.anyio
async def test_an_unknown_model_ends_at_the_model_lookup(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    _Model(monkeypatch)

    r = await _chat(client, model="no-such-model")
    assert r.status_code >= 400
    steps = await _steps(db_session)
    routing = _by_kind(steps, "route.model")[0]
    assert routing["status"] == "error" and routing["reason"]
    assert not _by_kind(steps, "model.call"), "it never reached a model"
    assert _by_kind(steps, "response")[0]["status"] == "error"
