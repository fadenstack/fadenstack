"""What the gateway did on its own during a request, for a UI and for the SDK.

A streamed answer showed only the answer: the knowledge searches, MCP calls
and skill files the gateway ran in between were read and dropped, so a UI
could not say "searching the knowledge base" and an agent's SDK -- which keeps
the conversation on the device -- lost those rounds for the next request.

A client that sends ``X-Faden-Events: ag-ui`` gets them, in AG-UI's event
vocabulary, as named SSE events (``event: faden``) in the stream, or as a
``faden`` object beside a whole answer. Clients that do not ask get the plain
OpenAI stream: an OpenAI SDK would not know what to do with a named event.

- ``TOOL_CALL_START`` / ``TOOL_CALL_END``: a gateway tool ran (name, kind,
  duration, whether it failed).
- ``CUSTOM`` ``faden.citations``: the sources a knowledge search returned --
  document, chunk, score; not the text.
- ``CUSTOM`` ``faden.pii``: what the PII scan found -- types and counts only.
- ``CUSTOM`` ``faden.pii_pictures_unchecked``: the PII scan ran and passed the
  request's pictures on unchecked (it reads text only) -- their count.
- ``CUSTOM`` ``faden.context``: a chat turn's context -- its tokens, the budget
  and the model's window, and how many earlier messages no longer go.
- ``CUSTOM`` ``faden.gateway_round``: the round as the model saw it (its
  tool-calling turn and the tools' answers, with PII values put back), for
  the SDK to keep and send back as history. The gateway accepts it back.
- ``CUSTOM`` ``faden.attachment_left_out``: a file of the chat that was not
  sent to the model, and why (``no_vision``: a picture, and the model does not
  take pictures; ``unreadable``: a file whose text could not be read;
  ``picture_limit``: a picture past what one request's pictures may take;
  ``picture_unreadable``: a picture that could not be read).
- ``CUSTOM`` ``faden.provenance``: the answer's signed receipt from the
  provenance engine, after its last token and before ``[DONE]``, or that it
  is unsigned (``text_receipts``).
"""

from __future__ import annotations

import json
from typing import Any

from faden_gateway.services.gateway import attachment_search, knowledge, skill_files

HEADER = "x-faden-events"
_ACCEPTED = frozenset({"ag-ui", "1", "true", "yes"})


def wanted(value: str | None) -> bool:
    """Whether the ``X-Faden-Events`` header asks for the events."""
    return (value or "").strip().lower() in _ACCEPTED


def sse_event(event: dict[str, Any]) -> bytes:
    """One named SSE event, apart from the OpenAI chunks."""
    return f"event: faden\ndata: {json.dumps(event)}\n\n".encode()


def tool_kind(name: str) -> str:
    """Where a gateway tool's answer comes from, for a UI's label."""
    if name in knowledge.NAMES:
        return "knowledge"
    if name == attachment_search.NAME:
        return "attachment"
    if name == skill_files.NAME:
        return "skill_file"
    if name.startswith("mcp") or "." in name:
        return "mcp"
    return "system"


def tool_start(call: dict[str, Any], name: str, *, index: int | None = None) -> dict[str, Any]:
    """A gateway tool is about to run; *index* as in ``governance.tool_denied_event``."""
    return {
        "type": "TOOL_CALL_START",
        "toolCallId": call.get("id", ""),
        "toolCallName": name,
        "kind": tool_kind(name),
        **({"toolCallIndex": index} if index is not None else {}),
    }


def tool_end(call: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    """A gateway tool ran: how long, and whether it failed (from its audit row)."""
    return {
        "type": "TOOL_CALL_END",
        "toolCallId": call.get("id", ""),
        "toolCallName": row.get("tool_name"),
        "durationMs": row.get("latency_ms"),
        "error": bool(row.get("is_error")),
    }


def citations(name: str, content: str) -> dict[str, Any] | None:
    """The sources a knowledge tool's answer names, without their text."""
    if name not in knowledge.NAMES:
        return None
    try:
        body = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(body, dict):
        return None
    found = body.get("results") if name == knowledge.SEARCH else [body]
    keys = ("source", "document_id", "chunk", "chunks", "score")
    sources = [
        {k: item.get(k) for k in keys if item.get(k) is not None}
        for item in found or []
        if isinstance(item, dict)
    ]
    if not sources:
        return None
    return {"type": "CUSTOM", "name": "faden.citations", "value": {"tool": name, "sources": sources}}


def pii_notice(types: dict[str, int], mode: str | None) -> dict[str, Any] | None:
    """What the PII scan found, by type; ``None`` when it found nothing."""
    if not types:
        return None
    value = {"mode": mode, "entities": dict(sorted(types.items()))}
    return {"type": "CUSTOM", "name": "faden.pii", "value": value}


def pictures_unchecked(count: int) -> dict[str, Any] | None:
    """The PII scan passed *count* pictures on unchecked: it reads text only; ``None`` for none.

    The chat says so under the reply, and an agent's panel can: the limit shows, where a picture
    used to have the whole message refused (0.7.2 G). The message is the gateway's own words, for a
    client that does not word it itself.
    """
    if count <= 0:
        return None
    went = (
        "the picture went to the model as it is" if count == 1
        else f"{count} pictures went to the model as they are"
    )
    return {"type": "CUSTOM", "name": "faden.pii_pictures_unchecked", "value": {
        "count": count,
        "message": f"Pictures are not checked for personal data, so {went}.",
    }}


def context_usage(
    *, tokens: int, budget: int, window: int | None, dropped: int, summary: bool = False, summarised: bool = False,
) -> dict[str, Any]:
    """How much of the chat's context budget this turn used (0.7.2 K), as Open WebUI's ``context_usage`` says it.

    *tokens*: the context as sent, estimated; *budget*: what it was fitted to; *window*: the model's context length
    (null: not known); *dropped*: how many of the chat's earlier messages no longer go to the model; *summary*: the
    chat's summary went in their place (written by a model); *summarised*: it was written this turn. Said only in
    the response: nothing of it is kept.
    """
    return {"type": "CUSTOM", "name": "faden.context", "value": {
        "tokens": tokens, "budget": budget, "window": window, "dropped": dropped,
        "summary": summary, "summarised": summarised,
    }}


def picture_left_out(attachment_id: str, filename: str, model: str) -> dict[str, Any]:
    """A picture of the chat not sent: *model* does not take pictures."""
    return {"type": "CUSTOM", "name": "faden.attachment_left_out", "value": {
        "attachmentId": attachment_id,
        "filename": filename,
        "model": model,
        "reason": "no_vision",
        "message": f"{filename} was not sent: {model} does not take pictures. Choose a model that does.",
    }}


def file_unreadable(attachment_id: str, filename: str) -> dict[str, Any]:
    """A file of the chat not sent: its text could not be read (0.7.2 H.3)."""
    return {"type": "CUSTOM", "name": "faden.attachment_left_out", "value": {
        "attachmentId": attachment_id,
        "filename": filename,
        "model": "",
        "reason": "unreadable",
        "message": f"{filename} was not sent: its text could not be read.",
    }}


def picture_over_limit(attachment_id: str, filename: str) -> dict[str, Any]:
    """A picture of the chat not sent: no room beside the request's others (``picture_check.Room``)."""
    return {"type": "CUSTOM", "name": "faden.attachment_left_out", "value": {
        "attachmentId": attachment_id,
        "filename": filename,
        "model": "",
        "reason": "picture_limit",
        "message": (
            f"{filename} was not sent: the pictures together are over the limit for one request. "
            "The chat's newest pictures go first."
        ),
    }}


def picture_unreadable(attachment_id: str, filename: str) -> dict[str, Any]:
    """A picture of the chat not sent: it could not be read."""
    return {"type": "CUSTOM", "name": "faden.attachment_left_out", "value": {
        "attachmentId": attachment_id,
        "filename": filename,
        "model": "",
        "reason": "picture_unreadable",
        "message": (
            f"{filename} was not sent: the picture could not be read. "
            "Save it as PNG or JPEG and attach it again."
        ),
    }}


def gateway_round(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """A round the gateway ran, for the client to keep and send back."""
    return {"type": "CUSTOM", "name": "faden.gateway_round", "value": {"messages": messages}}
