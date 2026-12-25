"""A text part whose text is ``null`` has no text: the request goes on, and the model server decides about it.

A user message with ``{"type": "text", "text": null}`` ended in a 500: the gateway joined its parts' texts for
the question it looks things up with (``service._last_user_text``), and ``None`` cannot be joined. The same
join kept the session's copy of the message, and the governance and context steps read the parts the same way.
The gateway holds a message's form only to its own limits (``request_fields.py``); what a model takes is the
model server's to say.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ChatMessage, ProviderType
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway.context_assembler import _estimate_tokens
from faden_gateway.services.gateway.llm_adapter import CompletionResult, LLMAdapter
from faden_gateway.services.gateway.service import _last_user_text
from tests.test_gateway_pipeline_combined import ALIAS, _Observability, _seed, _session, _token

QUESTION = "When is the launch?"
#: A message with a text part whose text is null, beside one with text.
NULL_AND_TEXT = [{"type": "text", "text": None}, {"type": "text", "text": QUESTION}]


@pytest.mark.parametrize("text", [None, 5, {"a": 1}])
def test_a_part_whose_text_is_not_a_string_has_none(text: Any) -> None:
    messages = [{"role": "user", "content": [{"type": "text", "text": text}, {"type": "text", "text": QUESTION}]}]
    assert _last_user_text({"messages": messages}) == QUESTION
    assert gov.text_of(messages) == QUESTION
    assert _estimate_tokens(messages[0]["content"]) == 1 + len(QUESTION) // 4


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True])
async def test_a_chat_with_a_null_text_part_is_answered_and_kept(
    stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    sid = await _session(db_session)
    await db_session.commit()
    sent: list[dict[str, Any]] = []

    async def completion(self: LLMAdapter, **kwargs: Any) -> Any:  # noqa: ARG001
        sent.append(kwargs["payload"])
        if kwargs.get("stream"):
            async def events() -> Any:
                yield b'data: {"id":"c","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"May."}}]}\n\n'
                yield b'data: {"id":"c","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
                yield b"data: [DONE]\n\n"
            return events()
        return CompletionResult(status_code=200, payload={
            "id": "c", "object": "chat.completion", "created": 1, "model": ALIAS,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "May."}}],
        })

    monkeypatch.setattr(LLMAdapter, "completion", completion)
    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
        "model": ALIAS, "stream": stream, "session_id": str(sid),
        "messages": [{"role": "user", "content": NULL_AND_TEXT}],
    })
    assert r.status_code == 200, r.text
    assert "May." in r.text
    # The part goes to the model as the client sent it: the model server decides about it.
    assert {"type": "text", "text": None} in sent[0]["messages"][-1]["content"]
    db_session.expire_all()
    kept = (await db_session.execute(
        select(ChatMessage.content).where(ChatMessage.session_id == sid, ChatMessage.role == "user"),
    )).scalars().all()
    assert kept == [QUESTION]
