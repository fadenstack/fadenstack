"""The rows of the request log fit their columns, whatever texts come with a request.

A client names the model and the session, a model the tools it calls, a tool's server the text of its
error. PostgreSQL refuses a text longer than its column and one with U+0000; half a character (a lone
surrogate) cannot be written as UTF-8 at all. SQLite takes the first two, so here it refuses them as
PostgreSQL does (``db_engine``). With ``FADEN_TEST_GATEWAY_DSN`` (a PostgreSQL migrated to head) these tests
run there, and the database does it itself.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import String, event, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from faden_gateway.db.dao.gateway_dao import GatewayDAO
from faden_gateway.db.dependencies import get_db_session
from faden_gateway.db.meta import meta
from faden_gateway.db.models.gateway import (
    LLMGatewayRequestLog,
    LLMModelAlias,
    LLMPoolMembership,
    LLMProviderInstance,
    LLMToolCallLog,
    PolicyDecisionRecord,
    PrivacyMode,
    ProviderHealthStatus,
    ProviderType,
    TenantLLMPolicy,
)
from faden_gateway.db.storable import fitted
from faden_gateway.services.extensions import UsageRecord, registry
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import usage_hooks
from faden_gateway.services.gateway.audit import AuditService
from faden_gateway.services.gateway.llm_adapter import CompletionResult, LLMAdapter
from faden_gateway.services.gateway.mcp_client import MCPClient, ToolCallResult
from tests.test_gateway_knowledge_tools import CAN_CALL_TOOLS, _call, _chunk, _Knowledge, _Model, _say
from tests.test_gateway_pipeline_combined import ALIAS, _history, _Observability, _session, _token
from tests.test_governance import _clean, _Policy, _rule  # noqa: F401
from tests.test_session_tool_switches import (  # noqa: F401
    _MCP,
    SEARCH,
    SEARCH_SEEN,
    _pii_off_after,
    _switch_on,
    _tools_are_read,
)

pytestmark = [
    pytest.mark.anyio,
    # A request's failed session ends the transaction ``db_session`` rolls back at the end.
    pytest.mark.filterwarnings("ignore:transaction already deassociated"),
]

DSN = os.environ.get("FADEN_TEST_GATEWAY_DSN", "")
#: What these tests write, emptied before and after each of them on PostgreSQL.
WRITTEN = (
    "llm_gateway_request_log, llm_tool_call_log, llm_gateway_policy_decision, llm_gateway_tool_rule, chat_session, "
    "llm_pool_membership, llm_provider_instance, llm_model_alias, tenant_llm_policy"
)
HALF = "half \ud83d"
NUL = "nul \x00 in it"
WAYS = pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])


def _length_rules() -> list[str]:
    """A trigger for each table: a text longer than its ``VARCHAR(n)`` is refused, as PostgreSQL does."""
    rules = []
    for table in meta.sorted_tables:
        too_long = " OR ".join(
            f'length(NEW."{c.name}") > {c.type.length}' for c in table.columns
            if type(c.type) is String and c.type.length
        )
        if too_long:
            rules.append(
                f'CREATE TRIGGER "long_{table.name}" BEFORE INSERT ON "{table.name}" WHEN {too_long} '
                "BEGIN SELECT RAISE(ABORT, 'value too long for type character varying'); END",
            )
    return rules


def _refuse_nul(_conn: Any, _cursor: Any, _sql: str, parameters: Any, _context: Any, many: bool) -> None:  # noqa: FBT001
    for row in parameters if many else [parameters]:
        for value in row.values() if isinstance(row, dict) else row or ():
            if isinstance(value, str) and "\x00" in value:
                msg = 'invalid byte sequence for encoding "UTF8": 0x00'
                raise ValueError(msg)


@pytest.fixture
async def db_engine() -> AsyncGenerator[AsyncEngine, None]:
    """A database that refuses the texts PostgreSQL refuses, or PostgreSQL itself, for one test alone.

    A request whose session failed has its row committed apart, past the transaction the tests roll back.
    """
    if DSN:
        engine = create_async_engine(DSN)
        async with engine.begin() as conn:
            await conn.execute(text(f"TRUNCATE {WRITTEN} CASCADE"))
        yield engine
        async with engine.begin() as conn:
            await conn.execute(text(f"TRUNCATE {WRITTEN} CASCADE"))
    else:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(meta.create_all)
            for rule in _length_rules():
                await conn.exec_driver_sql(rule)
        event.listen(engine.sync_engine, "before_cursor_execute", _refuse_nul)
        yield engine
    await engine.dispose()


@pytest.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    """The app's session.

    On PostgreSQL it is bound to an engine as in production, so every session has a connection of its own. On
    SQLite all share the one connection, in a transaction that is rolled back.
    """
    if DSN:
        async with AsyncSession(db_engine, expire_on_commit=False) as session:
            yield session
        return
    async with db_engine.connect() as conn:
        outer = await conn.begin()
        async with AsyncSession(conn, expire_on_commit=False) as session:
            yield session
        await outer.rollback()


async def _ready(fastapi_app: FastAPI, db: AsyncSession) -> None:
    """A model that may call tools, for ``tenant-a``, written in the order PostgreSQL's keys need."""
    now, instance_id = datetime.now(UTC), uuid.uuid4()
    db.add(LLMModelAlias(alias=ALIAS, description="", enabled=True, created_at=now, updated_at=now))
    db.add(LLMProviderInstance(
        id=instance_id, type=ProviderType.VLLM, base_url="http://upstream.local", enabled=True, weight=1.0,
        max_concurrency=4, health_status=ProviderHealthStatus.HEALTHY, node_metadata=CAN_CALL_TOOLS,
        created_at=now, updated_at=now,
    ))
    await db.flush()
    db.add(LLMPoolMembership(model_alias=ALIAS, provider_instance_id=instance_id, enabled=True))
    db.add(TenantLLMPolicy(
        tenant_id="tenant-a", privacy_mode=PrivacyMode.METADATA_ONLY, allowed_model_aliases=[ALIAS],
        allowed_provider_types=[ProviderType.VLLM.value], rpm_limit=100, tpm_limit=1_000_000, pii_config=None,
        created_at=now, updated_at=now,
    ))
    await db.commit()
    fastapi_app.state.gateway_observability = _Observability()


async def _post(client: AsyncClient, path: str = "/v1/chat/completions", **body: Any) -> Any:
    """The answer, or what the app raised (a server error, over HTTP)."""
    body.setdefault("model", ALIAS)
    if path == "/v1/chat/completions":
        body.setdefault("messages", [{"role": "user", "content": "Hello."}])
    # Written as a client may: ASCII, with half a character as its escape.
    headers = {"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"}
    try:
        return await client.post(path, headers=headers, content=json.dumps(body).encode("ascii"))
    except Exception as exc:  # noqa: BLE001
        return exc


async def _rows(db: AsyncSession, model: type[Any] = LLMGatewayRequestLog, *, at_least: int = 1) -> list[Any]:
    """The rows of *model*; a streamed answer's are written just after its end."""
    rows: list[Any] = []
    if DSN:  # what the app does as the request ends
        await (db.commit() if db.is_active else db.rollback())
    for _ in range(100):
        if DSN:
            async with db.bind.connect() as conn:
                rows = list((await conn.execute(select(model.__table__))).all())
        else:  # on the connection itself: the one sessions here share is busy with the request's end
            rows = list((await db.bind.execute(select(model.__table__))).all())
        if len(rows) >= at_least:
            break
        await asyncio.sleep(0.01)
    return rows


# -- the session id ---------------------------------------------------------------------------


@WAYS
@pytest.mark.parametrize("session_id", ["s" * 129, NUL, HALF, "two\nlines"], ids=["long", "nul", "half", "lines"])
async def test_a_session_id_that_does_not_fit_is_left_out(
    session_id: str, stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: FBT001
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    await _ready(fastapi_app, db_session)
    _Model(monkeypatch, _say("Hello."))
    r = await _post(client, stream=stream, session_id=session_id)
    assert getattr(r, "status_code", r) == 200
    [row] = await _rows(db_session)
    assert (row.status_code, row.session_id) == (200, None)
    assert f"Request {row.request_id}: its session_id does not fit" in caplog.text, "an administrator can explain it"
    assert session_id not in caplog.text


@WAYS
@pytest.mark.parametrize("session_id", ["s" * 128, "app:42", "Mandant 7 / Büro", uuid.UUID(int=7).hex])
async def test_a_session_id_that_fits_is_logged_as_it_came(
    session_id: str, stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: FBT001
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    await _ready(fastapi_app, db_session)
    _Model(monkeypatch, _say("Hello."))
    assert (await _post(client, stream=stream, session_id=session_id)).status_code == 200
    [row] = await _rows(db_session)
    assert row.session_id == session_id and "session_id" not in caplog.text


@WAYS
async def test_a_chats_id_stays_its_id_however_long_it_is_written(
    stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: FBT001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chat's history and rules come with its id: the request must not go on without them."""
    await _ready(fastapi_app, db_session)
    _Model(monkeypatch, _say("Hello."))
    sid = await _session(db_session)
    await db_session.commit()
    r = await _post(client, stream=stream, session_id="-" * 200 + str(sid))
    assert getattr(r, "status_code", r) == 200
    [row] = await _rows(db_session)
    assert row.session_id == str(sid) and ("user", "Hello.") in await _history(db_session, sid)


async def test_a_refused_body_is_logged_whatever_its_session_id(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
) -> None:
    await _ready(fastapi_app, db_session)
    for session_id in ("s" * 129, NUL, HALF, 7, ["a"]):
        assert (await _post(client, messages="nope", session_id=session_id)).status_code == 400
    rows = await _rows(db_session, at_least=5)
    assert [(r.status_code, r.error_code, r.session_id) for r in rows] == [(400, "validation_error", None)] * 5


# -- the model's name -------------------------------------------------------------------------


@WAYS
@pytest.mark.parametrize("model", ["m" * 300, NUL], ids=["long", "nul"])
async def test_a_model_name_nothing_can_have_is_not_found_and_logged(
    model: str, stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: FBT001
) -> None:
    await _ready(fastapi_app, db_session)
    r = await _post(client, stream=stream, model=model)
    assert getattr(r, "status_code", r) == 404 and r.json()["error"]["code"] == "model_not_found"
    [row] = await _rows(db_session)
    assert (row.status_code, row.error_code) == (404, "model_not_found")
    assert row.model_alias and len(row.model_alias) <= 256


@WAYS
async def test_a_model_name_with_half_a_character_is_refused_and_logged(
    stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: FBT001
) -> None:
    await _ready(fastapi_app, db_session)
    assert (await _post(client, stream=stream, model=HALF)).status_code == 400
    [row] = await _rows(db_session)
    assert (row.status_code, row.error_code, row.model_alias) == (400, "validation_error", "half \ufffd")


@pytest.mark.parametrize(("path", "body"), [
    ("/v1/embeddings", {"input": "a"}), ("/v1/rerank", {"query": "a", "documents": ["b"]}),
], ids=["embeddings", "rerank"])
async def test_the_other_routes_log_such_a_model_name_too(
    path: str, body: dict[str, Any], fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
) -> None:
    await _ready(fastapi_app, db_session)
    for model in ("m" * 300, NUL):
        r = await _post(client, path, model=model, **body)
        assert getattr(r, "status_code", r) == 404
    assert [r.status_code for r in await _rows(db_session, at_least=2)] == [404] * 2


# -- the messages -----------------------------------------------------------------------------


@WAYS
@pytest.mark.parametrize("stored", [False, True], ids=["no-chat", "in-a-chat"])
@pytest.mark.parametrize("text", [HALF, NUL], ids=["half", "nul"])
async def test_a_message_the_chat_cannot_store_does_not_take_the_row(
    text: str, stored: bool, stream: bool, fastapi_app: FastAPI, client: AsyncClient,  # noqa: FBT001
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _ready(fastapi_app, db_session)
    sid = await _session(db_session)
    await db_session.commit()
    _Model(monkeypatch, _say("Hello."))
    body = {"session_id": str(sid)} if stored else {}
    r = await _post(client, stream=stream, messages=[{"role": "user", "content": text}], **body)
    rows = await _rows(db_session)
    assert len(rows) == 1, r


# -- the tools --------------------------------------------------------------------------------


@WAYS
@pytest.mark.parametrize("text", [HALF, NUL, "e" * 900], ids=["half", "nul", "long"])
async def test_the_text_of_a_failed_tool_is_kept_as_far_as_it_can_be(
    text: str, stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: FBT001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _ready(fastapi_app, db_session)
    _MCP(monkeypatch, SEARCH)

    async def call_tool(self: MCPClient, **kwargs: Any) -> ToolCallResult:
        return ToolCallResult(content=text, is_error=True)

    monkeypatch.setattr(MCPClient, "call_tool", call_tool)
    model = _Model(monkeypatch, _call(SEARCH_SEEN, {"q": "x"}), _say("It failed."))
    sid = await _session(db_session)
    await _switch_on(db_session, sid, SEARCH)
    await db_session.commit()
    r = await _post(client, stream=stream, session_id=str(sid))
    assert getattr(r, "status_code", r) == 200
    [row] = await _rows(db_session)
    [tool] = await _rows(db_session, LLMToolCallLog)
    assert (row.status_code, row.mcp_tool_call_count, tool.request_log_id, tool.is_error) == (200, 1, row.id, True)
    assert tool.tool_name == SEARCH
    assert tool.error_message == text.replace("\ud83d", "\ufffd").replace("\x00", "\ufffd")[:500]
    assert model.sent[1]["messages"][-1]["content"] == text.replace("\ud83d", "\ufffd"), "the model is told, whole"
    assert ("assistant", "It failed.") in await _history(db_session, sid), "and the chat keeps the reply"


@WAYS
@pytest.mark.parametrize("name", ["t" * 300, "\ud83dtool", "\x00tool"], ids=["long", "half", "nul"])
async def test_a_tool_name_the_model_made_up_does_not_take_the_row(
    name: str, stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: FBT001
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    await _ready(fastapi_app, db_session)
    _Knowledge(monkeypatch)
    _Model(monkeypatch, _call(name, {}), _say("No such tool."))
    r = await _post(client, stream=stream)
    assert getattr(r, "status_code", r) == 200
    [row] = await _rows(db_session)
    [tool] = await _rows(db_session, LLMToolCallLog)
    assert (row.status_code, row.mcp_tool_call_count, tool.request_log_id) == (200, 1, row.id)
    assert tool.tool_name[:3] in (name[:3], "\ufffd" + name[1:3]) and len(tool.tool_name) <= 256
    said = [r.getMessage() for r in caplog.records if r.getMessage().startswith("llm_tool_call_log")]
    assert len(said) == 1 and name not in said[0]
    assert said[0].startswith(
        f"llm_tool_call_log, request {row.request_id}: left out nothing; shortened or cleaned tool_name",
    )


@WAYS
async def test_a_rule_for_every_tool_keeps_its_record_of_a_made_up_name(
    stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: FBT001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _ready(fastapi_app, db_session)
    await _rule(db_session, "t*", "deny", "Not here.")
    await db_session.commit()
    _Knowledge(monkeypatch)
    _Model(monkeypatch, _call("t" * 300, {}), _say("It may not."))
    r = await _post(client, stream=stream)
    assert getattr(r, "status_code", r) == 200
    [row] = await _rows(db_session)
    [decision] = await _rows(db_session, PolicyDecisionRecord)
    assert (row.status_code, decision.outcome, decision.tool_id) == (200, "block", "t" * 255 + "…")


async def test_a_clients_own_tool_with_such_a_name_is_refused_with_its_record(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _ready(fastapi_app, db_session)
    await _rule(db_session, "*", "deny", "Not here.")
    await db_session.commit()
    _Model(monkeypatch, _say("Hello."))
    tools = [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}}
             for n in ("t" * 300, "a" + NUL, "a" + HALF)]
    r = await _post(client, tools=tools)
    assert getattr(r, "status_code", r) == 200
    assert [x.status_code for x in await _rows(db_session)] == [200]
    assert [d.outcome for d in await _rows(db_session, PolicyDecisionRecord, at_least=3)] == ["block"] * 3


async def test_a_refused_prompt_keeps_its_record_with_a_long_session_id(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record's column is shorter than the log's: the id is left out there, never cut to another's."""
    await _ready(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.INPUT}, word="bluebird"))
    _Model(monkeypatch)
    r = await _post(client, session_id="s" * 100, messages=[{"role": "user", "content": "BLUEBIRD"}])
    assert getattr(r, "status_code", r) == 422
    [row] = await _rows(db_session)
    [decision] = await _rows(db_session, PolicyDecisionRecord)
    assert (row.error_code, row.session_id) == ("policy_blocked", "s" * 100)
    assert (decision.outcome, decision.session_id, decision.request_id) == ("block", None, row.request_id)


@WAYS
async def test_a_refused_prompt_with_half_a_character_keeps_its_record(
    stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: FBT001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _ready(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.INPUT}, word="bluebird"))
    model = _Model(monkeypatch)
    r = await _post(client, stream=stream, messages=[{"role": "user", "content": "BLUEBIRD " + HALF}])
    assert getattr(r, "status_code", r) == 422 and model.sent == []
    [row] = await _rows(db_session)
    [decision] = await _rows(db_session, PolicyDecisionRecord)
    assert (row.status_code, row.error_code, decision.outcome) == (422, "policy_blocked", "block")
    assert len(decision.content_hmac) == 64


# -- a decision record and the request's row: neither undoes the other ------------------------


async def test_a_decision_record_that_fails_leaves_the_requests_row(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _ready(fastapi_app, db_session)
    registry.governance_checks.append(_Policy(stages={gov.GovernanceStage.INPUT}, word="bluebird"))
    monkeypatch.setattr(gov, "fitted", lambda model, values: {**values, "outcome": None})  # NOT NULL
    model = _Model(monkeypatch)
    r = await _post(client, messages=[{"role": "user", "content": "BLUEBIRD"}])
    assert isinstance(r, IntegrityError) and model.sent == [], "still refused: the model never saw the prompt"
    assert [row.status_code for row in await _rows(db_session)] == [500]
    assert await _rows(db_session, PolicyDecisionRecord, at_least=0) == []


async def test_a_requests_row_that_fails_leaves_the_decision_record_and_the_chat(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    insert, tries = GatewayDAO.insert_request_log, []

    async def fails_first(self: GatewayDAO, **fields: Any) -> Any:
        tries.append(self.session)
        return await insert(self, **({**fields, "endpoint": None} if len(tries) == 1 else fields))  # NOT NULL

    await _ready(fastapi_app, db_session)
    await _rule(db_session, "send_mail", "deny", "Not here.")
    monkeypatch.setattr(GatewayDAO, "insert_request_log", fails_first)
    _Model(monkeypatch, _say("Hi."))
    sid = await _session(db_session)
    await db_session.commit()
    tools = [{"type": "function", "function": {"name": "send_mail", "parameters": {"type": "object"}}}]
    r = await _post(client, tools=tools, session_id=str(sid))
    assert getattr(r, "status_code", r) == 200
    [row] = await _rows(db_session)
    [decision] = await _rows(db_session, PolicyDecisionRecord)
    assert len(tries) == 2 and tries[0] is db_session is not tries[1]
    assert (row.status_code, row.request_id) == (200, decision.request_id)
    assert (decision.outcome, decision.tool_id) == ("block", "send_mail")
    assert sorted(await _history(db_session, sid)) == [("assistant", "Hi."), ("user", "Hello.")]


# -- the model's server -----------------------------------------------------------------------


@WAYS
async def test_what_the_models_server_reports_is_kept_as_far_as_it_fits(
    stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,  # noqa: FBT001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = {"prompt_tokens": 10**12, "completion_tokens": 3, "total_tokens": 10**12 + 3}

    async def streamed() -> AsyncIterator[bytes]:
        yield _chunk({"content": "Hi"})
        yield _chunk({}, finish="f" * 40, usage=usage)
        yield b"data: [DONE]\n\n"

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:
        if kwargs.get("stream"):
            return streamed()
        return CompletionResult(status_code=200, payload={
            "id": "c", "object": "chat.completion", "model": ALIAS, "usage": usage,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hi"}, "finish_reason": "f" * 40}],
        })

    await _ready(fastapi_app, db_session)
    monkeypatch.setattr(LLMAdapter, "completion", completion)
    r = await _post(client, stream=stream)
    assert getattr(r, "status_code", r) == 200
    [row] = await _rows(db_session)
    assert (row.prompt_tokens, row.completion_tokens) == (2**31 - 1, 3)
    assert row.finish_reason in ("f" * 31 + "…", "stop", None)


# -- the row itself ---------------------------------------------------------------------------


def test_each_value_is_fitted_to_its_column(caplog: pytest.LogCaptureFixture) -> None:
    fits = {"request_id": "r1", "session_id": "s" * 128, "model_alias": "m" * 256, "prompt_tokens": 5,
            "stream": True, "finish_reason": None, "skills_used": [{"name": "n"}], "not_a_column": "x" * 999}
    assert fitted(LLMGatewayRequestLog, fits) == fits and not caplog.records, "what fits stays, and nothing is said"

    ids = ("trace_id", "session_id", "group_id", "project_id", "agent_id", "device_id", "conversation_id", "turn_id")
    kept = fitted(LLMGatewayRequestLog, {"request_id": "r2", **dict.fromkeys(ids, "i" * 129)})
    assert [kept[name] for name in ids] == [None] * len(ids), "an id is never cut: it could be another's"
    assert caplog.records[-1].getMessage() == (
        f"llm_gateway_request_log, request r2: left out {', '.join(ids)}; shortened or cleaned nothing")

    kept = fitted(LLMToolCallLog, {"tool_name": "n" * 257, "mcp_server": "s" * 129, "latency_ms": -10**12,
                                   "error_message": "\ud83d\ude00 \ude00\x00" + "e" * 999})
    assert (kept["tool_name"], kept["mcp_server"]) == ("n" * 255 + "…", "s" * 127 + "…")
    assert kept["latency_ms"] == -(2**31)
    assert kept["error_message"] == "\U0001f600 \ufffd\ufffd" + "e" * 999, "two halves side by side are one character"
    assert "nnn" not in caplog.text and "eee" not in caplog.text


ROW: dict[str, Any] = {
    "request_id": "r1", "trace_id": "t1", "tenant_id": "t", "user_id": "u", "model_alias": "m",
    "provider_instance_id": None, "endpoint": "/v1/chat/completions", "status_code": 200, "latency_ms": 1,
    "ttft_ms": None, "prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3, "error_code": None,
}


@pytest.mark.parametrize("held", [False, True], ids=["own-session", "with-other-work"])
async def test_tool_rows_that_fail_leave_the_requests_row(
    held: bool, db_engine: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,  # noqa: FBT001
) -> None:
    async def fails(self: GatewayDAO, **fields: Any) -> None:
        self.session.add(LLMToolCallLog(request_log_id=fields["request_log_id"], request_id="r1", tool_name=None))
        await self.session.flush()

    monkeypatch.setattr(GatewayDAO, "insert_tool_call_logs", fails)
    async with AsyncSession(db_engine, expire_on_commit=False) as own:
        if held:
            await own.execute(select(1))
        with caplog.at_level(logging.WARNING):
            await AuditService(GatewayDAO(own)).log(**ROW, tool_calls=[{"tool_name": "x"}])
        assert own.in_transaction() is held, "other work is for the session's owner to commit"
        await own.commit()
        assert list(await own.scalars(select(LLMGatewayRequestLog.request_id))) == ["r1"]
        assert list(await own.scalars(select(LLMToolCallLog.id))) == []
    assert "Failed to persist tool call logs for r1" in caplog.text


async def test_a_row_that_fails_is_written_again_without_its_details(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    insert = GatewayDAO.insert_request_log

    async def picky(self: GatewayDAO, **fields: Any) -> Any:
        return await insert(self, **{**fields, "request_id": None} if fields.get("rag_context") else fields)

    heard: list[UsageRecord] = []

    async def listener(record: UsageRecord) -> None:
        heard.append(record)

    monkeypatch.setattr(GatewayDAO, "insert_request_log", picky)
    monkeypatch.setattr(registry, "usage_listeners", [listener])
    async with AsyncSession(db_session.bind, expire_on_commit=False) as own:
        await AuditService(GatewayDAO(own)).log(
            **ROW, session_id="s", rag_context={"a": 1}, group_id="g", group_path=("a", "g"), agent_id="agent",
            usage_source="provider", refused=True, tool_calls=[{"tool_name": "x"}],
        )
    await usage_hooks.drain()
    [row] = await _rows(db_session)
    assert (row.request_id, row.tenant_id, row.user_id, row.model_alias, row.status_code) == ("r1", "t", "u", "m", 200)
    assert (row.prompt_tokens, row.completion_tokens, row.usage_source, row.refused) == (1, 2, "provider", True)
    assert (row.group_id, row.group_path, row.agent_id) == ("g", ["a", "g"], "agent")
    assert (row.session_id, row.trace_id, row.rag_context) == (None, None, None)
    assert [h.request_id for h in heard] == ["r1"]


async def test_a_failed_commit_gives_the_connection_back(fastapi_app: FastAPI, db_engine: AsyncEngine) -> None:
    """The request's transaction had failed: its commit does too, and the connection is free all the same."""
    fastapi_app.state.db_session_factory = async_sessionmaker(db_engine, expire_on_commit=False)
    opened = get_db_session(Request({"type": "http", "app": fastapi_app}))
    session = await anext(opened)
    with pytest.raises(IntegrityError):
        await session.execute(insert(PolicyDecisionRecord).values(id=uuid.uuid4()))
    session.add(PolicyDecisionRecord(id=uuid.uuid4()))
    with pytest.raises(Exception, match=r"NOT NULL|not-null|rolled back|aborted"):
        await anext(opened, None)
    assert not session.in_transaction()
    if DSN:
        assert db_engine.pool.checkedout() == 0
