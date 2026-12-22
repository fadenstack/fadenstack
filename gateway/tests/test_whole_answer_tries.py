"""A whole answer that times out is sent once (llm_adapter._whole_tries, upstream_tls.UpstreamClients.openai).

The OpenAI SDK tries a timed-out call again, twice: a whole answer kept the engine busy for three times
non_stream_timeout_sec, then failed anyway. Each try now waits non_stream_timeout_sec once. A failed connection,
a 429 or a 5xx is still tried again. LiteLLM sets a call's max_retries on the client it is given, so a whole
answer gets a client of its own, and a stream on the same upstream keeps its retries.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import litellm
import pytest
from litellm.llms.openai.openai import OpenAIChatCompletion

from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.gateway import upstream_tls
from faden_gateway.services.gateway.llm_adapter import LLMAdapter
from faden_gateway.settings import settings

WAIT = 7.0
ANSWER = {
    "id": "c", "object": "chat.completion", "created": 1, "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
STREAM = b"".join(
    b"data: " + json.dumps(chunk).encode() + b"\n\n" for chunk in (
        {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m",
         "choices": [{"index": 0, "delta": {"role": "assistant", "content": "hello"}, "finish_reason": None}]},
        {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m",
         "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    )
) + b"data: [DONE]\n\n"

#: What the engine does on each try, in order: a status, or an exception to raise.
Script = list[Callable[[httpx.Request], httpx.Response]]


def _times_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("still writing", request=request)


def _cannot_connect(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def _status(code: int) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _: httpx.Response(code, json={"error": {"message": f"status {code}"}})


def _answers(request: httpx.Request) -> httpx.Response:
    if json.loads(request.content).get("stream"):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=STREAM)
    return httpx.Response(200, json=ANSWER)


class _Engine:
    """An OpenAI-compatible server behind both client paths; keeps each try's timeout."""

    def __init__(self) -> None:
        self.script: Script = []
        self.timeouts: list[Any] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.timeouts.append(request.extensions.get("timeout"))
        return (self.script.pop(0) if self.script else _answers)(request)

    @property
    def tries(self) -> int:
        return len(self.timeouts)


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> _Engine:
    the_engine = _Engine()
    monkeypatch.setattr(settings, "tls_outbound_allow_insecure", True)
    monkeypatch.setattr(settings, "non_stream_timeout_sec", WAIT)
    clients = upstream_tls.UpstreamClients()
    tls = upstream_tls.UpstreamTls(insecure=True)
    clients._http[tls.digest] = upstream_tls._Entry(  # noqa: SLF001 - the TLS setting's client, on the engine
        httpx.AsyncClient(transport=httpx.MockTransport(the_engine)),
    )
    monkeypatch.setattr(upstream_tls, "clients", clients)
    monkeypatch.setattr(
        OpenAIChatCompletion, "_get_async_http_client",
        staticmethod(lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(the_engine))),
    )
    return the_engine


def _call(*, tls: bool, stream: bool = False) -> dict[str, Any]:
    return {
        "provider_type": ProviderType.REMOTE_OPENAI,
        # LiteLLM keeps its own clients by address: one of its own for each test.
        "base_url": f"http://engine-{uuid.uuid4().hex[:8]}:8000/v1",
        "api_key_encrypted": None, "litellm_provider": None, "litellm_model": None, "extra_params": None,
        "payload": {"model": "m", "messages": [{"role": "user", "content": "hi"}]},
        "instance_id": uuid.uuid4(), "ssl_verify_mode": "insecure" if tls else None, "stream": stream,
    }


TLS = pytest.mark.parametrize("tls", [True, False], ids=["tls-client", "litellm-client"])


@pytest.mark.anyio
@TLS
async def test_a_whole_answer_that_times_out_is_sent_once(engine: _Engine, tls: bool) -> None:
    engine.script = [_times_out, _times_out, _times_out]
    result = await LLMAdapter().completion(**_call(tls=tls))
    assert result.status_code == 504, result.payload  # type: ignore[union-attr]
    assert engine.tries == 1
    assert engine.timeouts[0]["read"] == WAIT, "one try waits non_stream_timeout_sec"


@pytest.mark.anyio
@TLS
@pytest.mark.parametrize("failure", [_cannot_connect, _status(429), _status(502), _status(503)],
                         ids=["connection", "429", "502", "503"])
async def test_a_whole_answer_is_sent_again_after_a_passing_failure(
    engine: _Engine, tls: bool, failure: Callable[[httpx.Request], httpx.Response],
) -> None:
    engine.script = [failure]
    result = await LLMAdapter().completion(**_call(tls=tls))
    assert result.status_code == 200, result.payload  # type: ignore[union-attr]
    assert result.payload["choices"][0]["message"]["content"] == "hello"  # type: ignore[union-attr]
    assert engine.tries == 2


@pytest.mark.anyio
@TLS
async def test_a_500_is_the_engines_answer_and_is_not_sent_again(engine: _Engine, tls: bool) -> None:
    engine.script = [_status(500)]
    result = await LLMAdapter().completion(**_call(tls=tls))
    assert result.status_code >= 500  # type: ignore[union-attr]
    assert engine.tries == 1


@pytest.mark.anyio
async def test_a_failure_that_stays_is_tried_three_times_in_all(engine: _Engine) -> None:
    engine.script = [_status(503)] * 9
    result = await LLMAdapter().completion(**_call(tls=True))
    assert result.status_code >= 500  # type: ignore[union-attr]
    assert engine.tries == 3, "the gateway's tries, not the SDK's on top of them"


@pytest.mark.anyio
async def test_a_stream_on_the_same_upstream_still_tries_again(engine: _Engine) -> None:
    engine.script = [_times_out]
    whole = await LLMAdapter().completion(**_call(tls=True))
    assert whole.status_code == 504  # type: ignore[union-attr]
    engine.script = [_status(503)]
    before = engine.tries
    stream = await LLMAdapter().completion(**_call(tls=True, stream=True))
    body = b"".join([chunk async for chunk in stream])  # type: ignore[union-attr]
    assert b"hello" in body
    assert engine.tries - before == 2, "the SDK tried the stream again"


@pytest.mark.anyio
async def test_whole_answers_and_streams_have_clients_of_their_own(
    engine: _Engine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LiteLLM sets each call's max_retries on the client it is given: a shared one would pass it on."""
    given: dict[bool, Any] = {}
    real = litellm.acompletion

    async def acompletion(**kwargs: Any) -> Any:
        given[bool(kwargs.get("stream"))] = kwargs["client"]
        return await real(**kwargs)

    monkeypatch.setattr(litellm, "acompletion", acompletion)
    call = _call(tls=True)
    await LLMAdapter().completion(**call)
    stream = await LLMAdapter().completion(**{**call, "stream": True})
    _ = [chunk async for chunk in stream]  # type: ignore[union-attr]
    assert given[False] is not given[True]
    assert (given[False].max_retries, given[True].max_retries) == (0, 2)
