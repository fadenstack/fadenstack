from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import mimetypes
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any, Final, TypedDict, cast

from faden_gateway.db.dao.gateway_dao import GatewayDAO
from faden_gateway.db.dao.session_dao import SessionDAO
from faden_gateway.db.models.gateway import (
    TURN_INTERRUPTED_ERROR,
    TURNS_RETRYABLE,
    ChatMessage,
    PrivacyMode,
    ProviderType,
    TurnStatus,
)
from faden_gateway.db.storable import whole_characters
from faden_gateway.services.gateway.audit import AuditService
from faden_gateway.services.gateway.context_assembler import (
    DROPPED,
    DROPPED_SEARCHABLE,
    FALLBACK_BUDGET,
    REPLY_RESERVE,
    AssembledContext,
    in_context,
)
from faden_gateway.services.gateway.usage_group import GroupsUnavailableError, UsageGroupResolver, usage_team
from faden_gateway.services.gateway import approval_settings, cache_salt, usage_hooks, usage_settings
from faden_gateway.services.extensions import AdmissionContext
from faden_gateway.services.gateway.auth import AuthContext
from faden_gateway.services.gateway import (
    answer_variety,
    attachment_search,
    chat_search,
    faden_events,
    image_generation,
    knowledge,
    media_fetch,
    picture_check,
    picture_marking,
    provider_address,
    settings_loader,
    skill_files,
    system_tools,
    text_marking,
    text_receipts,
)
from faden_gateway.services.gateway import chat_settings, content_hash, summarizer
from faden_gateway.services.extensions import registry as extension_registry
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import grants
from faden_gateway.services.gateway import tool_classes
from faden_gateway.services.gateway.errors import GatewayError
from faden_gateway.services.gateway.agents import AgentRequest
from faden_gateway.services.gateway.lease import ClientWait, person_of
from faden_gateway.services.gateway.llm_adapter import CONTEXT_OVERFLOW, LLMAdapter, reasoning_of
from faden_gateway.services.gateway.observability import (
    GatewayObservability,
)
from faden_gateway.services.gateway.mcp_client import MCPClient
from faden_gateway.services.gateway.mcp_tool_cache import MCP_TOOL_PREFIX, MCPToolCache
from faden_gateway.services.gateway.pii_client import (
    PIIClient,
    PIIDeadlineExceededError,
    PIIInputTooLargeError,
    PIIPolicyMismatchError,
)
from faden_gateway.services.gateway.provenance_client import ProvenanceClient, SignedReceipt
from faden_gateway.services.gateway.session_titles import title_from_message
from faden_gateway.services.gateway.pii_policy import (
    PIIPolicy,
    SessionPIIOverride,
    resolve_session_pii,
    tenant_set_policy,
)
from faden_gateway.services.gateway.pii_restore import (
    redact_tokens,
    restore_payload,
    restore_sse,
    restore_tool_calls,
    restore_text,
)
from faden_gateway.services.gateway.proxy import UpstreamProxy, UpstreamResult
from faden_gateway.services.gateway.rag_lite_client import RagLiteClient
from faden_gateway.services.gateway.ratelimit import Caps, CapRefusal, RateLimiter, Reservation
from faden_gateway.services.gateway.routing import RouterService, RoutingDecision
from faden_gateway.services.gateway.skills_client import ResolvedSkill, SkillsClient
from faden_gateway.services.gateway.stream import StreamStats, wrap_sse_stream
from faden_gateway.services.gateway.stream_buffer import StreamBuffer
from faden_gateway.services.gateway.tool_names import ToolNames
from faden_gateway.services.gateway.trace_live import live as trace_live
from faden_gateway.services.gateway.trace_steps import ROOT as STEP_ROOT
from faden_gateway.services.gateway.trace_steps import Status as StepStatus
from faden_gateway.services.gateway.trace_steps import TraceRecorder
from faden_gateway.services.gateway.tool_stream import DONE, ToolCalls, assign_ids, sse, sse_events
from faden_gateway.services.gateway.usage import (
    NO_USAGE,
    Usage,
    add_usage,
    estimated_usage,
    reserved_tokens,
    usage_from_payload,
)
from faden_gateway.services.gateway.file_store import FileStore
from faden_gateway.services.gateway.tool_availability import ToolAvailabilityService
from faden_gateway.services.gateway.tool_router import ToolRouter
from faden_gateway.settings import settings

logger = logging.getLogger(__name__)


def _candidate_adapter_kwargs(candidate: Any) -> dict[str, Any]:
    """Return adapter kwargs derived from a routed provider candidate.

    Centralises the mapping of the per-instance provider/credential
    fields (including outbound TLS) into the kwargs accepted by
    :meth:`LLMAdapter.completion` and :meth:`LLMAdapter.embedding`.
    """
    return {
        "provider_type": candidate.provider_type,
        "base_url": candidate.base_url,
        "api_key_encrypted": candidate.api_key_encrypted,
        "litellm_provider": candidate.litellm_provider,
        "litellm_model": candidate.litellm_model,
        "extra_params": (
            dict(candidate.extra_params) if candidate.extra_params else None
        ),
        "instance_id": candidate.instance_id,
        "ssl_verify_mode": getattr(candidate, "ssl_verify_mode", None),
        "ssl_ca_bundle_pem": getattr(candidate, "ssl_ca_bundle_pem", None),
        "ssl_client_cert_pem": getattr(candidate, "ssl_client_cert_pem", None),
        "ssl_client_key_pem": getattr(candidate, "ssl_client_key_pem", None),
    }


def _first_token_wait(candidate: Any) -> float | None:
    """The model's own wait for a streamed reply to start, or None for the gateway's default.

    Set on its deployment and published in the routing row's capacity hints,
    which the gateway reads on every request: a change applies at once.
    """
    hints = getattr(candidate, "capacity_hints", None)
    value = hints.get("first_token_timeout_sec") if isinstance(hints, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


# ── PII context system prompts ───────────────────────────────────────────────
_PII_REDACT_SYSTEM_PROMPT = (
    "IMPORTANT — Privacy notice: The user's message has been processed by an "
    "automated PII (Personally Identifiable Information) redaction system. "
    "Certain sensitive values have been replaced with placeholders such as "
    "<EMAIL_ADDRESS>, <PHONE_NUMBER>, <PERSON>, "
    "<CREDIT_CARD>, etc. These placeholders indicate where real data "
    "existed but was removed for privacy. "
    "When responding, preserve these placeholders exactly as they appear — do "
    "not attempt to guess the original values. If the user asks you to recall "
    "or fill in a redacted value, politely explain that the information was "
    "redacted for privacy."
)

_PII_TOKENIZE_SYSTEM_PROMPT = (
    "IMPORTANT — Privacy notice: The user's message has been processed by an "
    "automated PII (Personally Identifiable Information) tokenization system. "
    "Certain sensitive values have been replaced with surrogate tokens such as "
    "[PERSON_1], [EMAIL_ADDRESS_1], [PHONE_NUMBER_1], [LOCATION_1], etc. "
    "Each token represents a real value that will be restored after your response. "
    "CRITICAL RULES:\n"
    "1. Treat each token as if it were the real value it represents. For example, "
    "[PERSON_1] is a real person — refer to them naturally, use appropriate "
    "pronouns, and reason about them as you would a real name.\n"
    "2. Preserve every token exactly as written in your response — do not modify, "
    "remove, decode, or invent the underlying value.\n"
    "3. Place tokens in the same logical positions in your answer (e.g. if the "
    "user asks 'Who is [PERSON_1]?', your answer should reference [PERSON_1]).\n"
    "4. If multiple tokens of the same type appear (e.g. [PERSON_1] and "
    "[PERSON_2]), treat them as distinct individuals/values.\n"
    "5. Do not mention or explain the tokenization system to the user."
)


def tool_error_kind(content: str) -> str:
    """What kind of failure a tool's answer is, for the console: never its text, which may quote someone."""
    text = content.lower()
    if text.startswith("tool call failed:"):
        return "failed"
    if "timed out" in text or "timeout" in text:
        return "timeout"
    if any(word in text for word in ("not allowed", "refused", "denied", "forbidden", "permission")):
        return "refused"
    return "error"


@dataclass(slots=True, frozen=True)
class GatewayResponse:
    """Structured non-streaming gateway output."""

    status_code: int
    payload: dict[str, Any]
    provider_instance_id: str
    latency_ms: int
    trace_id: str | None = None
    #: The answer's receipts from the provenance engine: its text's first (``text_receipts``), then those
    #: of the pictures it carries, marked, in their order.
    provenance: tuple[str, ...] = ()
    #: The route answered without a mark, as an administrator allowed it (``text_marking``).
    unmarked: bool = False
    #: The caps' ``x-ratelimit-*`` headers (``ratelimit.py``): every answer of a tenant with caps has them.
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class StreamingGatewayResponse:
    """Structured streaming gateway output."""

    stream: AsyncIterator[bytes]
    provider_instance_id: str
    latency_ms: int
    stats: StreamStats
    trace_id: str | None = None
    #: The reply's row in the chat session, when there is one.
    turn_id: str | None = None
    #: The route answers without a mark, as an administrator allowed it (``text_marking``).
    unmarked: bool = False
    #: The caps' ``x-ratelimit-*`` headers (``ratelimit.py``): every answer of a tenant with caps has them.
    headers: dict[str, str] = field(default_factory=dict)


#: What each endpoint can be sent to: the kinds a route declares
#: (``node_metadata["task"]``), plus routes that declare none.
_ENDPOINT_KINDS: dict[str, set[str | None]] = {
    "/v1/chat/completions": {"chat", None},
    "/v1/embeddings": {"embeddings", None},
    "/v1/rerank": {"scoring", None},
    # Only a route that says it makes pictures: a route that says nothing is a chat model.
    "/v1/images/generations": {"images"},
}

_KIND_ADVICE = {
    "chat": "is a chat model: send it to /v1/chat/completions",
    "embeddings": "is an embeddings model: send it to /v1/embeddings",
    "scoring": "is a scoring (rerank) model: send it to /v1/rerank",
    "images": "is an image model: send it to /v1/images/generations",
}

#: Image parameters passed on to the image server as they came (the OpenAI shape, as vLLM-Omni takes it).
_IMAGE_FIELDS = (
    "size", "n", "negative_prompt", "num_inference_steps", "guidance_scale", "seed", "quality", "style",
)


def _image_trace(payload: dict[str, Any] | None) -> dict[str, Any]:
    """An image answer as traces and logs keep it: how many pictures and how big, never the pictures."""
    data = (payload or {}).get("data") or []
    return {
        "created": (payload or {}).get("created"),
        "data": [
            {"b64_json": f"<{len(str(d.get('b64_json') or ''))} characters>"} for d in data if isinstance(d, dict)
        ],
    }


def _as_input(rerank: dict[str, Any]) -> dict[str, Any]:
    """A rerank request as the pipeline knows texts: ``input``, query first.

    PII, the limits and the trace read ``messages`` or ``input`` -- a rerank
    request's ``query`` and ``documents`` would have gone out unscanned.
    """
    documents = [d if isinstance(d, str) else str(d.get("text", "")) for d in rerank["documents"]]
    return {"model": rerank["model"], "input": [rerank["query"], *documents]}


def _reranked(result: dict[str, Any], rerank: dict[str, Any], alias: str) -> dict[str, Any]:
    """The upstream's scores, with the client's own documents when it asked for them.

    The documents come from the request, not from upstream: they went out
    PII-scanned, and would have come back with its tokens.
    """
    results = []
    for item in result.get("results") or []:
        entry = {"index": item["index"], "relevance_score": item["relevance_score"]}
        if rerank.get("return_documents", True):
            document = rerank["documents"][item["index"]]
            entry["document"] = document if isinstance(document, dict) else {"text": document}
        results.append(entry)
    tokens = ((result.get("meta") or {}).get("billed_units") or {}).get("total_tokens") or 0
    return {
        "id": result.get("id"),
        "model": alias,
        "results": results,
        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
    }


#: Qwen3-Reranker's instruction format, as its model card and vLLM's example
#: give it. The server expects the client to apply it; raw text ranked a
#: sentence about bananas first for "When is the Aurora launch?".
_QWEN3_PREFIX = (
    "<|im_start|>system\nJudge whether the Document meets the requirements based on the "
    'Query and the Instruct provided. Note that the answer can only be "yes" or "no".'
    "<|im_end|>\n<|im_start|>user\n"
)
_QWEN3_SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
_QWEN3_INSTRUCTION = "Given a question, retrieve passages that answer the question"


def _in_model_format(candidate: Any, alias: str, query: str, documents: list[str]) -> tuple[str, list[str]]:
    """*query* and *documents* as the route's reranker expects them.

    Qwen3-Reranker gets its instruction format -- unless the query has it
    already: a client that formats for the model is not wrapped twice.
    """
    name = f"{getattr(candidate, 'litellm_model', None) or ''} {alias}".lower()
    if "qwen3" not in name or "rerank" not in name or query.startswith("<|im_start|>"):
        return query, documents
    return (
        f"{_QWEN3_PREFIX}<Instruct>: {_QWEN3_INSTRUCTION}\n<Query>: {query}\n",
        [f"<Document>: {d}{_QWEN3_SUFFIX}" for d in documents],
    )


def _rerank_routes(alias: str, candidates: list[Any]) -> list[Any]:
    """The routes that can take a rerank request.

    A model Fadenstack serves on a cluster runs under Ray Serve, whose API has
    ``/v1/score`` and no ``/v1/rerank``.
    """
    routes = [c for c in candidates if getattr(c, "source_kind", None) != "inference_deployment"]
    if not routes:
        raise GatewayError(
            status_code=400,
            message=f"{alias} runs on a cluster (Ray Serve), which serves no rerank API.",
            error_type="invalid_request_error",
            code="rerank_not_supported",
            param="model",
        )
    return routes


def _check_kind(endpoint: str, alias: str, candidates: list[Any]) -> None:
    """Refuse a request no route behind *alias* can serve, before sending it anywhere.

    With models of several kinds behind one gateway, a chat request to an
    embedding model went all the way to vLLM and came back as LiteLLM's
    "does not support Chat Completions API". The route says what it is; the
    gateway can say so first, in plain words, and not spend a slot on it.
    """
    allowed = _ENDPOINT_KINDS.get(endpoint)
    if allowed is None:
        return
    kinds = {(getattr(c, "node_metadata", None) or {}).get("task") for c in candidates}
    if not kinds or kinds & allowed:
        return
    # A route that says nothing is taken for a chat model (the endpoints that take such routes allow None).
    kind = next((k for k in kinds if k is not None), "chat")
    raise GatewayError(
        status_code=400,
        message=f"{alias} {_KIND_ADVICE.get(kind, f'serves {kind} requests, not this endpoint')}.",
        error_type="invalid_request_error",
        code="model_kind_mismatch",
        param="model",
    )


def _is_cloud(candidate: Any) -> bool:
    """Whether the route goes to a remote (cloud) provider."""
    return candidate.provider_type.value.startswith("remote_")


def _needs_scan(pii_policy: PIIPolicy | None, candidate: Any) -> bool:
    """Whether the PII policy scans what is sent to *candidate*."""
    if pii_policy is None:
        return False
    if _is_cloud(candidate):
        return pii_policy.egress.enabled_for_cloud
    return pii_policy.egress.enabled_for_local


#: What a refused request says when a saved PII policy needs a scan and the module is off.
_PII_MODULE_OFF_MESSAGE = (
    "A PII policy is set for this workspace, but the PII module is not running, so nothing was sent. "
    "An administrator can start the PII module, or switch the policy off if it is not needed."
)

#: What a refused request says while the gateway does not know its PII settings yet.
_PII_SETTINGS_PENDING_MESSAGE = (
    "The gateway has not loaded its PII settings yet, so nothing was sent to the cloud model. Try again "
    "shortly. If this goes on, tell an administrator."
)
#: When a client may try again after that refusal: the gateway reads its PII settings again within seconds.
_PII_SETTINGS_RETRY_AFTER_S = 10


def _pii_settings_unavailable() -> GatewayError:
    """The refusal of a request that may only go to a cloud model while the PII settings are not known."""
    return GatewayError(
        status_code=503,
        message=_PII_SETTINGS_PENDING_MESSAGE,
        error_type="server_error",
        code="pii_settings_unavailable",
        headers={"Retry-After": str(_PII_SETTINGS_RETRY_AFTER_S)},
    )


_PII_POLICY_MISMATCH_MESSAGE = (
    "The PII policy does not fit the installed PII detector ({code}), so nothing was sent. An "
    "administrator can adapt it on the PII policy page (Use installed profile defaults), or leave the "
    "entity types empty."
)


_PII_TOO_LARGE_MESSAGE = (
    "The request is too large for the PII check ({code}), and the PII policy blocks what it cannot check, so "
    "nothing was sent. A shorter conversation, fewer tools or smaller tool results fit."
)

_PII_OUT_OF_TIME_MESSAGE = (
    "The PII check took longer than its limit for this request ({code}), and the PII policy blocks what it "
    "cannot check, so nothing was sent. A shorter text fits; an administrator can run the check on a GPU."
)


#: The refusal when the organisation refuses pictures under the PII check (``refuse_pictures``, 0.7.2 G).
PICTURES_REFUSED: Final = "pii_pictures_refused"
_PICTURES_REFUSED_MESSAGE = (
    "Pictures are not checked for personal data, and your organisation does not send them unchecked. "
    "Remove the picture and send again."
)
_PROJECT_PICTURE_REFUSED_MESSAGE = (
    "Pictures are not checked for personal data, and your organisation does not send them unchecked. "
    "Remove {file} from the project's Files to use this project's chats."
)
#: What a client that reads events is told about a call whose arguments the gateway cannot read.
_UNREAD_ARGUMENTS_MESSAGE = "The gateway could not read this call's arguments, so it needs your approval."
#: What a client that reads events is told about a call by a name it did not offer.
_UNOFFERED_TOOL_MESSAGE = "This client did not offer a tool by this name, so the call may not run."


def _picture_count(payload: dict[str, Any]) -> int:
    """How many picture parts the chat's messages carry."""
    return sum(
        1
        for message in payload.get("messages") or []
        if isinstance(message, dict) and isinstance(message.get("content"), list)
        for part in message["content"]
        if isinstance(part, dict) and part.get("type") == "image_url"
    )


def _refuse_pictures(payload: dict[str, Any], project_pictures: list[str]) -> None:
    """403 ``pii_pictures_refused`` when *payload* carries a picture: the check cannot read one.

    A picture from the project's Files goes with every chat of the project, so the refusal names it
    (and ``faden.pictures_refused.project_files`` lists them): removing it there is the way on.
    """
    if not _picture_count(payload):
        return
    message = (
        _PROJECT_PICTURE_REFUSED_MESSAGE.format(file=project_pictures[0]) if project_pictures
        else _PICTURES_REFUSED_MESSAGE
    )
    raise GatewayError(
        status_code=403,
        message=message,
        error_type="invalid_request_error",
        param="project_files" if project_pictures else None,
        code=PICTURES_REFUSED,
        extra={"faden": {"pictures_refused": {"project_files": list(project_pictures)}}},
    )


def _pii_blocked(exc: BaseException, unavailable: str) -> GatewayError:
    """A failed PII scan's refusal under fail_action=block.

    The policy's fault, the request's size, its time limit, else *unavailable*.
    """
    if isinstance(exc, PIIPolicyMismatchError):
        return GatewayError(
            status_code=502,
            message=_PII_POLICY_MISMATCH_MESSAGE.format(code=exc.code),
            error_type="server_error",
            code="pii_policy_mismatch",
        )
    if isinstance(exc, PIIInputTooLargeError):
        return GatewayError(
            status_code=413,
            message=_PII_TOO_LARGE_MESSAGE.format(code=exc.code),
            error_type="invalid_request_error",
            code="pii_input_too_large",
        )
    if isinstance(exc, PIIDeadlineExceededError):
        return GatewayError(
            status_code=504,
            message=_PII_OUT_OF_TIME_MESSAGE.format(code=exc.code),
            error_type="server_error",
            code="pii_deadline_exceeded",
        )
    return GatewayError(
        status_code=502, message=unavailable, error_type="server_error", code="pii_service_unavailable",
    )


class PIIModuleOffError(RuntimeError):
    """A scan was due and there is no PII client: the module is not switched on."""

    def __init__(self) -> None:
        super().__init__("The PII module is not running")


_default_policy_noted = False


def _note_default_policy_unenforced() -> None:
    """Say once that the system default PII policy is not applied because the module is off.

    The backend seeds that default on every install, so an install that never
    used PII has it too; blocking its chats would be wrong. The note is for the
    one that did use PII and switched it off.
    """
    global _default_policy_noted  # noqa: PLW0603
    if not _default_policy_noted:
        _default_policy_noted = True
        logger.warning(
            "The default PII policy scans cloud routes, but the PII module is off: requests go out unscanned",
        )


#: Work started for after the response, kept referenced until it is done
#: (the event loop holds tasks only weakly).
_BACKGROUND: set[asyncio.Task[Any]] = set()


def _in_background(step: Awaitable[Any]) -> None:
    """Run *step* without waiting for it; a failure is logged, not raised."""

    async def run() -> None:
        try:
            await step
        except Exception:
            logger.warning("Background step failed", exc_info=True)

    task = asyncio.create_task(run())
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


def _kept(step: Awaitable[Any]) -> asyncio.Future[Any]:
    """Start *step* in a task of its own, kept referenced until it is done."""
    task = asyncio.ensure_future(step)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)
    return task


async def _to_the_end(step: Awaitable[Any], *, until: asyncio.Event | None = None) -> None:
    """Start *step*, which goes on to its end even if this task is cancelled.

    A streamed response's last work ran in the response's own task, and
    Starlette cancels that task when the client disconnects. The step now runs
    in a task of its own, kept referenced until it is done; a cancelled caller
    stops waiting for it but does not stop it. The caller waits for the whole
    step, or only until *until* is set.
    """
    task = _kept(step)
    if until is None:
        await asyncio.shield(task)
        return
    # Set by the step itself; the task is watched too, so a step that dies
    # before setting it cannot leave the caller waiting.
    waiter = asyncio.ensure_future(until.wait())
    try:
        await asyncio.shield(asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED))
    finally:
        waiter.cancel()


#: The event that closes an OpenAI-style stream.
_DONE_EVENT = b"data: [DONE]\n\n"
#: The status of a request whose client closed its connection before the answer was done, as nginx logs it.
CLIENT_CLOSED = 499
CLIENT_CLOSED_CODE = "client_closed"
_DONE_MARK = re.compile(rb"data:[ \t]*\[DONE\]")


def _close_buffer(buffer: StreamBuffer, session_id: str, *, closing: bool, receipt: bytes | None) -> None:
    """End a reply in the buffer: a complete one with its receipt's event, when it has one, and ``[DONE]``."""
    if closing:
        if receipt is not None:
            buffer.push(session_id, receipt)
        buffer.push(session_id, _DONE_EVENT)
    buffer.finish(session_id)


def _split_done(chunk: bytes) -> tuple[bytes, bool]:
    """Split the closing ``[DONE]`` event off *chunk*: (what came before it, whether it was there).

    Chunks are the upstream's bytes as they arrived, so the last content and
    the ``[DONE]`` can share one; nothing follows ``[DONE]``.
    """
    found = _DONE_MARK.search(chunk)
    if found is None:
        return chunk, False
    return chunk[: found.start()], True


async def _together(*steps: Awaitable[Any]) -> list[Any]:
    """Await *steps* side by side; their results, in order.

    When one fails, the others are cancelled and its own exception is raised
    -- not an ExceptionGroup, which the routes do not handle.
    """
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(_awaited(step)) for step in steps]
    except BaseExceptionGroup as failed:
        raise failed.exceptions[0] from None
    return [task.result() for task in tasks]


async def _awaited(step: Awaitable[Any]) -> Any:
    return await step


async def _value(value: Any) -> Any:
    """*value*, as a step that needs no waiting."""
    return value


def _scan_units(content: str) -> tuple[list[str], Callable[[list[str]], str]]:
    """A tool answer as the texts it is scanned as, and how to put it back together.

    A JSON answer is its string values, one text each, rebuilt in place: the
    structure is never handed to the scanner, which could break it. Any
    other answer is one text.
    """
    try:
        data = json.loads(content)
    except ValueError:
        return [content], lambda scanned: scanned[0]
    if not isinstance(data, dict | list):
        return [content], lambda scanned: scanned[0]
    places: list[tuple[Any, Any]] = []

    def collect(node: Any) -> None:
        items = node.items() if isinstance(node, dict) else enumerate(node)
        for key, value in items:
            if isinstance(value, str):
                places.append((node, key))
            elif isinstance(value, dict | list):
                collect(value)

    collect(data)

    def rebuild(scanned: list[str]) -> str:
        for (node, key), text in zip(places, scanned, strict=True):
            node[key] = text
        return json.dumps(data)

    return [node[key] for node, key in places], rebuild


def _parts_text(content: list[Any]) -> str:
    """The text of a message's text parts, joined by spaces.

    A part whose text is not a string (``null``, say) has none. The model server decides about such a part;
    the gateway's own steps (the question to look up, the session's copy) go on without it.
    """
    return " ".join(
        p["text"] for p in content
        if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
    )


def _choice_text(choice: Any) -> str:
    """The text of one choice of a whole answer: its reasoning, a refusal and the answer itself.

    The answer is a string or text parts. Parts are read joined as written (a space between them would split a
    word a check looks for) and joined with spaces, as the chat history keeps them.
    """
    message = choice.get("message") if isinstance(choice, dict) else None
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, list):
        parts = [
            p["text"] for p in content
            if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
        ]
        joined, spaced = "".join(parts), " ".join(parts)
        content = joined if joined == spaced else f"{joined}\n\n{spaced}"
    said = (message.get("reasoning_content") or message.get("reasoning"), message.get("refusal"), content)
    return "\n\n".join(t for t in said if isinstance(t, str) and t)


def _emptied(payload: dict[str, Any]) -> dict[str, Any]:
    """A refused whole answer as it leaves: every choice empty, ``content_filter``."""
    choices = payload.get("choices") or []
    return {**payload, "choices": [
        {**c, "message": {"role": "assistant", "content": ""}, "finish_reason": "content_filter"}
        for c in choices if isinstance(c, dict)
    ]}


def _last_user_text(payload: dict[str, Any]) -> str:
    """The text of the last user message: what RAG and skills look up."""
    for msg in reversed(payload.get("messages") or []):
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content", "")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return _parts_text(content)
            return ""
    return ""


def _with_tools(payload: dict[str, Any], tools: list[dict[str, Any]]) -> dict[str, Any]:
    """*payload* offering *tools* too; one of the same name is not added twice."""
    present = {(t.get("function") or {}).get("name") for t in payload.get("tools") or []}
    added = [t for t in tools if t["function"]["name"] not in present]
    out = {**payload, "tools": [*(payload.get("tools") or []), *added]}
    out.setdefault("tool_choice", "auto")
    return out


def _tool_definition_name(tool: dict[str, Any]) -> str:
    return (tool.get("function") or {}).get("name") or ""


#: The gateway's tools offered after the MCP tools.
_AFTER_MCP_TOOLS = knowledge.NAMES | {attachment_search.NAME, chat_search.NAME, skill_files.NAME}


def _with_mcp_tools(payload: dict[str, Any], mcp_tools: list[dict[str, Any]]) -> dict[str, Any]:
    """*payload* offering *mcp_tools* as its MCP tools, where they stood.

    They go where the first request put them, in the catalog's order, so a
    tool switched on changes the prompt's tool list at one place only.
    """
    tools = [
        t for t in payload.get("tools") or [] if not _tool_definition_name(t).startswith(MCP_TOOL_PREFIX)
    ]
    at = next((i for i, t in enumerate(tools) if _tool_definition_name(t) in _AFTER_MCP_TOOLS), len(tools))
    block = [t.get("openai_tool", t) for t in mcp_tools]
    return {**payload, "tools": [*tools[:at], *block, *tools[at:]]}


def _switched_on(req: _Prepared) -> list[dict[str, Any]]:
    """The MCP tools a request offers, in the catalog's order."""
    return [t for t in req.mcp_findable if t.get("qualified_name") in req.mcp_on]


def _skills_allow(skills: list[ResolvedSkill], name: str) -> bool:
    """Whether the request's skills let the model use tool *name*.

    A skill's ``forbidden_tools`` are out; when any skill lists
    ``allowed_tools``, only the tools they list are in -- and the system
    tools, which do nothing outside the gateway.
    """
    if any(name in (skill.forbidden_tools or ()) for skill in skills):
        return False
    allowed = [skill.allowed_tools for skill in skills if skill.allowed_tools]
    return not allowed or name in system_tools.NAMES or any(name in names for names in allowed)


#: Names the gateway's own tools answer to.
_GATEWAY_TOOLS = (
    system_tools.NAMES | knowledge.NAMES | {attachment_search.NAME, chat_search.NAME, skill_files.NAME}
)


def _short(name: str) -> str:
    """A tool's name without its prefix, "-" and "_" and case: "getsum" for "mcp.everything.get-sum"."""
    return re.sub(r"[-_\s]", "", name.split(".", 2)[-1] if name.startswith(MCP_TOOL_PREFIX) else name).lower()


def _mcp_name(req: _Prepared, name: str) -> str:
    """*name*, or the MCP tool it names without its prefix, when one tool the chat may use has that name.

    A model told "use the get-sum tool" calls "get-sum", or "get_sum".
    """
    if name.startswith(MCP_TOOL_PREFIX) or name in _GATEWAY_TOOLS or not req.system_tools:
        return name
    same = [
        qualified for t in req.mcp_findable
        if _short(qualified := t.get("qualified_name", "")) == _short(name)
    ]
    return same[0] if len(same) == 1 else name


def _uuid_or_none(value: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(value) if value else None
    except ValueError:
        return None


# A name as tools are named -- letters, digits, "_", "." and "-" -- up to what
# some models append ("knowledge_search<|channel|>commentary"). Without "-",
# "mcp.everything.get-sum" was cut to "mcp.everything.get": every hyphenated
# MCP tool failed as unknown (dev stack load test, 2026-09-26).
_TOOL_NAME = re.compile(r"^[\w.-]+")


def _tool_name(call: dict[str, Any]) -> str:
    """A call's tool name, without what some models append to it."""
    raw = (call.get("function") or {}).get("name") or ""
    match = _TOOL_NAME.match(raw)
    return match.group(0) if match else raw


def _ends_round(raw: str, calls: ToolCalls) -> bool:
    """Whether one SSE event of a model's stream ends its round; its tool-call pieces go in *calls*."""
    data = next((line[6:] for line in raw.split("\n") if line.startswith("data: ")), None)
    if data == "[DONE]":
        return True
    try:
        body = json.loads(data) if data else None
    except json.JSONDecodeError:
        return False
    ended = False
    for choice in (body.get("choices") or []) if isinstance(body, dict) else []:
        delta = choice.get("delta") or {}
        if delta.get("tool_calls"):
            calls.add(delta["tool_calls"])
        ended = ended or bool(choice.get("finish_reason"))
    return ended


def _parse_sse(raw: bytes) -> dict[str, Any] | str | None:
    """One SSE event of a model's stream: its JSON body, ``DONE``, or ``None``.

    As the SSE format reads an event: its ``data`` lines joined, each without the one space that may follow
    the colon, so ``data:{...}`` counts as much as ``data: {...}``.
    """
    lines = re.split(r"\r\n|\r|\n", raw.decode("utf-8", errors="replace"))
    data = "\n".join(line[5:].removeprefix(" ") for line in lines if line.startswith("data:"))
    if data.strip() == DONE:
        return DONE
    try:
        body = json.loads(data) if data else None
    except json.JSONDecodeError:
        return None
    return body if isinstance(body, dict) else None


def _unreadable(raw: bytes, request_id: str) -> list[bytes]:
    """An event of a model's stream the gateway cannot read: passed on, unless it may carry a tool call."""
    if b"tool_calls" not in raw:
        return [raw + b"\n\n"]
    logger.warning("Request %s: an unreadable event with tool calls was held back", request_id)
    return []


def _only_call_pieces(body: dict[str, Any]) -> bool:
    """Whether a chunk, its call pieces taken out, has nothing left for the client."""
    return "usage" not in body and all(
        not c.get("delta") and not c.get("finish_reason") for c in body.get("choices") or []
    )


class _HeldCalls:
    """The client's call pieces of a streamed round, taken out of the chunks and kept to the round's end."""

    def __init__(self) -> None:
        self.calls = ToolCalls()
        self.head: dict[str, Any] = {}
        self.dropped: set[Any] = set()  # the other answers (``n``) whose calls were taken out

    def __bool__(self) -> bool:
        return bool(self.calls)

    def add(self, body: dict[str, Any]) -> tuple[bool, bool]:
        """Take *body*'s call pieces out of it: whether it changed, and whether it ends the first answer.

        Only the first answer's calls are kept; another answer's are dropped, and it ends as ``stop``.
        """
        self.head.update({k: body[k] for k in ("id", "object", "created", "model") if k in body})
        took = ended = False
        for choice in body.get("choices") or []:
            first = choice.get("index", 0) == 0
            delta = choice.get("delta")
            if isinstance(delta, dict) and "tool_calls" in delta:
                if first and delta["tool_calls"]:
                    self.calls.add(delta["tool_calls"])
                elif delta["tool_calls"]:
                    self.dropped.add(choice.get("index"))
                choice["delta"] = {k: v for k, v in delta.items() if k != "tool_calls"}
                took = True
            dropped = not first and choice.get("index") in self.dropped
            if dropped and choice.get("finish_reason") == "tool_calls":
                choice["finish_reason"] = "stop"
                took = True
            ended = ended or (first and bool(choice.get("finish_reason")))
        return took, ended

    def take(self) -> list[dict[str, Any]]:
        """The whole calls kept so far, and none kept after."""
        calls, self.calls = self.calls.calls(), ToolCalls()
        return calls

    def handed(self, kept: list[dict[str, Any]], body: dict[str, Any] | None) -> list[bytes]:
        """The chunk that hands *kept* over; with none, *body*'s round ends as ``stop``."""
        if not kept:
            for choice in (body or {}).get("choices") or []:
                if choice.get("index", 0) == 0 and choice.get("finish_reason") == "tool_calls":
                    choice["finish_reason"] = "stop"
            return []
        deltas = [{"index": i, "id": c.get("id"), "type": "function", "function": c.get("function")}
                  for i, c in enumerate(kept)]
        choice = {"index": 0, "delta": {"tool_calls": deltas}, "finish_reason": None}
        return [sse({**self.head, "choices": [choice]})]


def _tool_arguments(call: dict[str, Any]) -> dict[str, Any]:
    """A call's arguments as the gateway reads them: ``{}`` for none, and for any that are not an object."""
    raw = (call.get("function") or {}).get("arguments") or "{}"
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError, RecursionError):  # ValueError: also a number of over 4300 digits
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _no_key_twice(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object of *pairs*; a key given twice raises, as parsers differ on which one counts.

    Keys that differ only in case count as the same: a client may bind arguments case-insensitively.
    """
    if len({key.casefold() for key, _ in pairs}) != len(pairs):
        raise ValueError("a key given twice")
    return dict(pairs)


def _not_json(name: str) -> Any:
    """``NaN``, ``Infinity`` and ``-Infinity``: Python reads them, JSON has no such numbers."""
    raise ValueError(f"{name} is not JSON")


def _finite(text: str) -> float:
    """A JSON number with a fraction or exponent; one too large for a float (``1e999``) raises."""
    value = float(text)
    if math.isinf(value):
        raise ValueError("a number too large to read")
    return value


def _arguments_unread(call: Mapping[str, Any]) -> bool:
    """Whether *call* has arguments the gateway cannot read as a JSON object (ASVS 5.0 V8.3.1).

    Its checks then saw ``{}`` (:func:`_tool_arguments`), where a client's lenient parser may still find
    arguments. So are arguments other parsers may read otherwise: a key given twice at any depth (Python
    keeps the last, others the first; case ignored), ``NaN`` or ``Infinity``, and a number too large for a
    float. None at all (``""`` or missing) is ``{}`` and is read.
    """
    raw = (call.get("function") or {}).get("arguments")
    if raw is None or raw == "" or isinstance(raw, Mapping):
        return False
    if not isinstance(raw, str):
        return True
    try:
        read = json.loads(raw, object_pairs_hook=_no_key_twice, parse_constant=_not_json, parse_float=_finite)
        return not isinstance(read, dict)
    except (ValueError, RecursionError):  # ValueError: also a number of over 4300 digits
        return True


def _message_text(content: Any) -> str:
    """A message's text: its string, or the text of its parts."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, Mapping) and p.get("type") == "text")
    return ""


def _restored(value: Any, mapping: dict[str, str]) -> Any:
    """*value* with PII tokens put back, in every string it holds."""
    if isinstance(value, str):
        return restore_text(value, mapping)
    if isinstance(value, list):
        return [_restored(v, mapping) for v in value]
    if isinstance(value, dict):
        return {k: _restored(v, mapping) for k, v in value.items()}
    return value


def _exchange_record(exchange: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """A turn's tool exchange as the reply keeps it, each tool answer capped.

    The saved history held the final text only, never the tool calls and
    results that led to it, so the model saw tool requests answered in plain
    text and stopped calling tools: on the dev stack every chat called one on
    its first turn and none from its third (2026-09-26). The context
    assembler replays this before the reply.

    Kept as the model saw it -- tokens and redactions of a PII policy in
    place, never the values put back -- since the PII scan reads message
    content and not a tool call's arguments.
    """
    if not exchange:
        return None
    cap = settings.session_tool_result_max_chars
    kept: list[dict[str, Any]] = []
    for message in exchange:
        content = message.get("content")
        long_answer = message.get("role") == "tool" and isinstance(content, str) and len(content) > cap
        kept.append({**message, "content": content[:cap] + " [truncated]"} if long_answer else message)
    return {"exchange": kept}


def _replayed_tool_message(message: dict[str, Any]) -> bool:
    """Whether *message* is part of a tool exchange: a tool answer, or the calls."""
    role = message.get("role")
    return role == "tool" or (role == "assistant" and bool(message.get("tool_calls")))


def _without_replayed_tools(payload: dict[str, Any]) -> dict[str, Any]:
    """*payload* without the tool exchanges its history replays, when it offers no tools.

    A chat template may refuse tool messages in a request without tools. Only
    the history -- what comes before the last user message -- is touched: a
    client running its own tools sends its calls and results after it.
    """
    if payload.get("tools"):
        return payload
    messages = list(payload.get("messages") or [])
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    kept = [m for i, m in enumerate(messages) if i > last_user or not _replayed_tool_message(m)]
    return payload if len(kept) == len(messages) else {**payload, "messages": kept}


def _assistant_turn(content: str | None, calls: list[dict[str, Any]]) -> dict[str, Any]:
    """The model's tool-calling turn, as it goes back to the model with the results.

    Each call carries the arguments the tool was run with, as JSON. A model
    that wrote them malformed (``{"a": 17, "b": }``) had them sent back as
    written, and vLLM, which parses them for the chat template, refused the
    next round: the chat got an error for a reply, and with the exchange kept
    in the history every later turn of it would have been refused too.
    """
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {**call, "function": {**(call.get("function") or {}), "arguments": _json_arguments(call)}}
            for call in calls
        ],
    }


def _unsearchable_dropped(payload: dict[str, Any], dropped: int) -> dict[str, Any]:
    """*payload* with the line for the left-out messages worded for a model that cannot search them."""
    searchable, plain = DROPPED_SEARCHABLE.format(n=dropped), DROPPED.format(n=dropped)
    return {**payload, "messages": [
        {**m, "content": plain} if m.get("role") == "system" and m.get("content") == searchable else m
        for m in payload.get("messages") or []
    ]}


def _context_factor(value: object) -> float:
    """The share of the chat's budget a request asks for, 0.5 to 1; anything else is 1.

    The chat page sends 0.75 once, when the model said the context was too long.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 1.0
    return float(value) if 0.5 <= value <= 1.0 else 1.0


#: A chat whose summary could not be written is not asked again for this long, on this worker: the turn would
#: wait for a failing model each time (0.7.2 K, layer 5).
SUMMARY_RETRY_SEC = 600.0
#: At most this many chats are remembered as failed; the oldest go first.
_SUMMARY_FAILED_MAX = 1000
_summary_failed: dict[uuid.UUID, float] = {}
#: How a summary's answer may not end: cut at its cap, held back by a check, or a tool call instead of text.
_SUMMARY_UNFINISHED = frozenset({"length", "content_filter", "tool_calls", "function_call"})


def _summary_due(sid: uuid.UUID) -> bool:
    """Whether a summary may be written for chat *sid* now: not while its last attempt is recent."""
    until = _summary_failed.get(sid)
    if until is None:
        return True
    if time.monotonic() < until:
        return False
    _summary_failed.pop(sid, None)
    return True


def _summary_failing(sid: uuid.UUID) -> None:
    """Remember that chat *sid*'s summary could not be written (``SUMMARY_RETRY_SEC``)."""
    while len(_summary_failed) >= _SUMMARY_FAILED_MAX:
        _summary_failed.pop(next(iter(_summary_failed)))
    _summary_failed[sid] = time.monotonic() + SUMMARY_RETRY_SEC


def _summary_text(payload: Any) -> str | None:
    """A summary's text from the model's whole answer; None for one that did not end as an answer ends."""
    choices = payload.get("choices") if isinstance(payload, dict) else None
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
    if first is None or first.get("finish_reason") in _SUMMARY_UNFINISHED:
        return None
    text = _answer_text({"choices": [first]}).strip()
    return text or None


def _reply_reserve(payload: dict[str, Any]) -> int:
    """The tokens kept for the reply (0.7.2 K): the request's cap, else 4,096; twice that with thinking."""
    for key in ("max_completion_tokens", "max_tokens"):
        value = payload.get(key)
        if type(value) is int and value > 0:
            return value
    kwargs = payload.get("chat_template_kwargs")
    thinking = (
        str(payload.get("reasoning_effort") or "").lower() not in ("", "none", "off", "minimal")
        or (isinstance(kwargs, dict) and kwargs.get("enable_thinking") is True)
    )
    return REPLY_RESERVE * 2 if thinking else REPLY_RESERVE


def _cap_output(payload: dict[str, Any]) -> None:
    """Cap a chat's reply at ``session_max_output_tokens`` when it sets no cap.

    The chat page sets none, and a model that loops ran to its context limit:
    one reply of 31,136 tokens took 212 s of a model slot, and at 146 KB it
    pushed the rest of the chat's history out of every later turn (dev
    stack, 2026-09-26). Only a chat with a session gets it; an API request
    without one keeps OpenAI's meaning, no cap.
    """
    cap = settings.session_max_output_tokens
    if cap and "max_tokens" not in payload and "max_completion_tokens" not in payload:
        payload["max_tokens"] = cap


def _report_left_out(
    notices: list[dict[str, Any]] | None, assembled: AssembledContext, payload: dict[str, Any],
) -> None:
    """Each of the chat's files the turn's model did not get, as a Faden event on *notices*.

    Pictures for a model that does not take pictures, pictures past the limit of one request, and pictures and
    files that could not be read.
    """
    if notices is None:
        return
    model = str(payload.get("model") or "").strip()
    notices.extend(
        faden_events.picture_left_out(str(p.id), p.filename, model) for p in assembled.pictures_left_out
    )
    for left_out, event in (
        (assembled.pictures_over_limit, faden_events.picture_over_limit),
        (assembled.pictures_unreadable, faden_events.picture_unreadable),
        (assembled.files_unreadable, faden_events.file_unreadable),
    ):
        notices.extend(event(str(file.id), file.filename) for file in left_out)


def _allowing_personal_data(mcp_tools: list[dict[str, Any]] | None) -> set[str]:
    """The MCP tools whose server is set to allow personal data."""
    return {t.get("qualified_name") for t in mcp_tools or [] if t.get("pii_mode") == "allow"}


def _pii_events(req: _Prepared) -> list[dict[str, Any]]:
    """What goes before the answer, when the client asked for events.

    The PII notice (when something was found), that pictures went on unchecked
    (when the scan ran and the request carried any), a chat turn's context use
    (``faden.context``), and the client's tools a rule refused.
    """
    if not req.faden_events:
        return []
    notice = (
        faden_events.pii_notice(req.pii_types, req.pii_policy.egress.mode) if req.pii_policy is not None else None
    )
    unchecked = faden_events.pictures_unchecked(req.pii_pictures_unchecked)
    leading = (notice, unchecked, req.context_usage)
    return [*(event for event in leading if event is not None), *req.faden_leading]


async def _leading(events: list[dict[str, Any]], stream: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    """*stream*, after *events* as named SSE events."""
    for event in events:
        yield faden_events.sse_event(event)
    async for chunk in stream:
        yield chunk


def _replayable(messages: list[dict[str, Any]], mapping: dict[str, str] | None) -> list[dict[str, Any]]:
    """A gateway round as the client keeps it: PII values put back, arguments as valid JSON.

    The client sends it back as history; the next request scans it again.
    """
    if not mapping:
        return messages
    out = []
    for message in messages:
        restored = dict(message)
        if isinstance(restored.get("content"), str):
            restored["content"] = restore_text(restored["content"], mapping)
        if isinstance(restored.get("tool_calls"), list):
            restored["tool_calls"] = restore_tool_calls(restored["tool_calls"], mapping)
        out.append(restored)
    return out


def _approval_arguments(call: dict[str, Any], mapping: dict[str, str] | None) -> tuple[str, str]:
    """A waiting call's arguments as the person's app gets them, and their SHA-256 (sdk/51 8.10).

    As ``faden.gateway_round`` gives them: PII values put back.
    """
    restored = restore_tool_calls([call], mapping)[0] if mapping else call
    function = restored.get("function") if isinstance(restored, dict) else None
    text = function.get("arguments") if isinstance(function, dict) else None
    if not isinstance(text, str):
        text = json.dumps(text if isinstance(text, dict) else {})
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def _mcp_arguments(req: _Prepared, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """A tool's arguments, with the values tokenize mode took out when its server allows them.

    A server set to allow personal data got the tokens: "add 17 and
    [DATE_TIME_1]" called get-sum with b="[DATE_TIME_1]". A server set to
    redact or block still gets the tokens.
    """
    if req.token_mapping and name in req.mcp_pii_allowed:
        return _restored(arguments, req.token_mapping)
    return arguments


def _json_arguments(call: dict[str, Any]) -> str:
    """A call's arguments as the tool got them, in JSON: ``{}`` when malformed."""
    return json.dumps(_tool_arguments(call))


def _turn_outcome(
    *, content: str, error: str | None, status_code: int, closing: bool, finish_reason: str | None,
    interrupted: bool = False,
) -> tuple[str, str | None]:
    """How a streamed reply ended, for its row in the chat: (status, error)."""
    if interrupted:  # the gateway went away while writing it
        return TurnStatus.INTERRUPTED.value, TURN_INTERRUPTED_ERROR
    if error:  # the model's server refused, or failed part way
        return TurnStatus.FAILED.value, error
    if status_code >= 500:
        return TurnStatus.FAILED.value, "The model's answer broke off."
    if not closing:  # the client left, or stopped it: what was written is kept
        return TurnStatus.STOPPED.value, None
    if not content and finish_reason != "tool_calls":
        return TurnStatus.FAILED.value, "The model sent no answer."
    return TurnStatus.COMPLETE.value, None


def _stream_outcome(stats: StreamStats, status_code: int, error_code: str | None) -> tuple[int, str | None]:
    """A stream's status and error code for the log, counting an error event.

    The model's server refused (a 400 from vLLM, say) and the client got
    that event inside a 200: it is logged as the failure it was.
    """
    if stats.error and status_code == 200:
        if stats.error_code == CONTEXT_OVERFLOW:
            # Longer than the model's context window: the caller's to shorten, and to try again.
            return 400, CONTEXT_OVERFLOW
        return 502, "upstream_refused"
    return status_code, error_code


def _mcp_server(name: str) -> str | None:
    parts = name.split(".", 2)
    return parts[1] if len(parts) >= 2 else None


def _add_usage(total: dict[str, Any], usage: Any) -> None:
    """Add one round's token usage to the answer's, its cached and reasoning tokens too."""
    add_usage(total, usage)


def _insert_after_system(payload: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
    """*payload* with *message* after its leading system messages."""
    messages = list(payload.get("messages") or [])
    at = 0
    while at < len(messages) and messages[at].get("role") == "system":
        at += 1
    messages.insert(at, message)
    return {**payload, "messages": messages}


def _insert_before_question(payload: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
    """*payload* with *message* after the history, just before the last user message.

    Where a turn's own context goes: what changes from turn to turn sits
    after what does not, so the prefix vLLM caches stays the same. With no
    user message it goes where the system messages end.
    """
    messages = list(payload.get("messages") or [])
    at = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), None)
    if at is None:
        return _insert_after_system(payload, message)
    messages.insert(at, message)
    return {**payload, "messages": messages}


def _with_skills(payload: dict[str, Any], blocks: list[str]) -> dict[str, Any]:
    """*payload* with a turn's skills, in their order, where ``session_skills_position`` puts them.

    ``user``: in the last user message, before its text. A turn's skills change from one question to the
    next. As system messages, a template that takes one system message, first (Qwen 3.5 and later), had
    them merged into the first (``llm_adapter._system_first``), so a turn with other skills changed the
    start of the prompt and vLLM computed the whole conversation again: 2.0 s instead of 0.6 s to the
    first token at 4k tokens of history, 5.1 s instead of 0.7 s at 10k (the release server's 27B,
    2026-10-31). In the last user message they change only what changes anyway; the message was saved
    without them. ``tail`` and ``prefix``: as system messages, before the question or after the leading
    system messages, for a template that takes them there; also without a user message to open.
    """
    position = settings.session_skills_position
    if position == "user":
        opened = _opened_with(payload, "\n\n".join(blocks))
        if opened is not None:
            return opened
    insert = _insert_after_system if position == "prefix" else _insert_before_question
    for block in blocks:  # each after the last: they keep their order
        payload = insert(payload, {"role": "system", "content": block})
    return payload


def _opened_with(payload: dict[str, Any], text: str) -> dict[str, Any] | None:
    """*payload* with *text* as the first part of its last user message; None without one.

    A part of its own, not joined to the person's words: the PII scan reads a reply to "what is your
    name?" as a name only when the part holds nothing else.
    """
    messages = list(payload.get("messages") or [])
    at = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "user"), None)
    if at is None:
        return None
    content = messages[at].get("content")
    if isinstance(content, str):
        parts = [{"type": "text", "text": content}]
    elif isinstance(content, list):
        parts = list(content)
    else:
        return None
    messages[at] = {**messages[at], "content": [{"type": "text", "text": text}, *parts]}
    return {**payload, "messages": messages}


def _file_types(names: list[tuple[str, str]]) -> list[str]:
    """File types as skill triggers name them ("pdf"), from names and media types."""
    types: set[str] = set()
    for filename, content_type in names:
        suffix = PurePosixPath((filename or "").replace("\\", "/")).suffix.lower().lstrip(".")
        if suffix:
            types.add(suffix)
            continue
        guessed = mimetypes.guess_extension((content_type or "").split(";")[0].strip())
        if guessed:
            types.add(guessed.lstrip(".").lower())
    return sorted(types)


def _stream_error_event(exc: BaseException) -> bytes:
    """An SSE error event, in the shape the OpenAI APIs send mid-stream."""
    if isinstance(exc, GatewayError):
        error = {"message": exc.message, "type": exc.error_type, "code": exc.code, "param": exc.param}
    else:
        error = {
            "message": "The answer was cut off: the model's stream failed.",
            "type": "server_error",
            "code": "upstream_stream_failed",
            "param": None,
        }
    return f"data: {json.dumps({'error': error})}\n\n".encode()


def _privacy_mode(policy: Any | None, req: _Prepared) -> Any:
    """What the trace may keep: for an agent, metadata only -- its sessions stay on the device."""
    if req.agent is not None:
        return PrivacyMode.METADATA_ONLY
    return policy.privacy_mode if policy else None


class ToolModeCheck:
    """The chat's tool mode, as a governance check on each tool call.

    Hidden tools are not offered (``_offer_by_mode``); one called anyway is
    refused here. A tool the mode asks about waits for the user, unless an admin's ``allow`` rule lifts the
    question (``tool_classes.permit``: read and write tools only, never an author's question).
    """

    name = "tool_mode"
    stages = frozenset({gov.GovernanceStage.TOOL})
    output_window_chars = 0
    #: A mode that cannot be checked refuses the call; skipped, the call would run unasked (ASVS 5.0 V16.5.3).
    fail_closed = True

    def __init__(self, classifier: tool_classes.Classifier, mode: tool_classes.ToolMode) -> None:
        self.classifier = classifier
        self.mode = mode

    async def check(self, ctx: gov.GovernanceContext) -> gov.GovernanceDecision | None:
        found = tool_classes.permit(self.mode, self.classifier, ctx.tool_id or "")
        tool, decision = found.tool, found.decision
        if decision is tool_classes.Decision.RUN:
            return None
        return gov.GovernanceDecision(
            outcome="block" if decision is tool_classes.Decision.HIDDEN else "approval_required",
            policy_id=f"tool_mode:{self.mode.value}:{tool.tool_class.value}",
            category="tool_mode",
            message=tool_classes.reason(self.mode, decision, tool.approval, open_world=tool.open_world is True),
            policy_name=f"Tool mode {self.mode.value}",
            decided_by={
                "kind": "author" if tool.approval in ("always", "ask") else "mode", "mode": self.mode.value,
                "toolClass": tool.tool_class.value, "classSource": tool.source,
            },
        )


#: Classes whose calls take an approval for themselves alone, never one that stands for the chat or always.
_ONCE_ONLY_CLASSES = frozenset({
    tool_classes.ToolClass.DESTRUCTIVE.value, tool_classes.ToolClass.UNKNOWN.value,
})


def _floor(req: _Prepared, name: str, verdict: gov.Verdict) -> bool:
    """Whether a call that needs approval is a floor item: asked every time, whatever else stands (38 §4.3).

    The client is told ``rule: true``, so an approval for the chat, one kept always, or the app's bypass never
    answers it, and the gateway takes an approval for that call alone (``gov.refusal``). The items, all here:

    - an admin's rule or a policy: any check but the chat's tool mode;
    - a tool the agent's author marked ``approval: always``, which is also how an author marks a tool that
      decides about people (GDPR Art. 22).

    ``physical`` (desktop 16 F-10, L-12) and ``open_world`` in a tainted turn (intent IM-09, L-20) join here
    when their packages build their markers. Until then, a tool that acts on the physical world needs
    ``approval: always`` or an admin's "Ask first" rule.
    """
    if verdict.check != ToolModeCheck.name:
        return True
    return req.agent is not None and name in req.agent.agent.always_asked


def _unrecorded_lift(req: _Prepared, name: str, rule: tool_classes.AllowRule) -> gov.Verdict:
    """The mode's question for *name* again: the record of the ``allow`` *rule* that lifted it failed (F12).

    The mode's verdict, as without the rule, so it is no floor item: a grant or an approval for the chat
    answers it as before. Its reason says why the tool asks.
    """
    assert req.tool_mode is not None and req.classifier is not None  # noqa: S101 - set before any call
    tool, mode = req.classifier.classify(name), req.tool_mode.mode
    decision = gov.GovernanceDecision(
        outcome="approval_required", policy_id=f"tool_mode:{mode.value}:{tool.tool_class.value}",
        category="tool_mode", policy_name=f"Tool mode {mode.value}",
        message=f'This tool asks first: the record of administrator rule "{rule.pattern}" (allow) could not '
        "be written.",
        decided_by={
            "kind": "mode", "mode": mode.value, "toolClass": tool.tool_class.value, "classSource": tool.source,
        },
    )
    reasons = [{
        "check": ToolModeCheck.name, "outcome": decision.outcome, "policy_id": decision.policy_id,
        "category": decision.category,
    }]
    return gov.Verdict(decision=decision, check=ToolModeCheck.name, reasons=reasons)


def _told_by_place(calls: Sequence[Mapping[str, Any]], call: Mapping[str, Any]) -> bool:
    """Whether only its place in the round tells *call*: it has no id, or another call of *calls* has it too.

    So it can be in a stream passed on as the model sent it; anywhere else the gateway gave such a call an id
    (``tool_stream.assign_ids``).
    """
    call_id = call.get("id") or ""
    return not call_id or sum(1 for c in calls if c.get("id") == call_id) > 1


def _call_index(req: _Prepared, calls: Sequence[Mapping[str, Any]], call: Mapping[str, Any]) -> int | None:
    """``toolCallIndex``: *call*'s place in its round, when the model gave it no id of its own; else ``None``.

    A call the gateway gave an id, and one only its place tells (:func:`_told_by_place`), both of two calls
    with one id: two such calls never share a verdict.
    """
    if not _told_by_place(calls, call) and call.get("id") not in req.assigned_call_ids:
        return None
    return next((i for i, c in enumerate(calls) if c is call), None)


def _same_objection(answered: gov.Verdict, now: gov.Verdict) -> bool:
    """Whether the objection the user answered still stands: the same check objects, in the same way.

    For a rule or a policy, the same one; for the chat's tool mode, whichever mode asks now.
    """
    if answered.blocked != now.blocked or answered.check != now.check:
        return False
    return now.check == ToolModeCheck.name or answered.decision.policy_id == now.decision.policy_id


class _AgentLogFields(TypedDict, total=False):
    agent_id: str | None
    device_id: str | None
    conversation_id: str | None
    turn_id: str | None


def _agent_log_fields(req: _Prepared) -> _AgentLogFields:
    """The agent columns of the request log: which agent, device and conversation."""
    agent = req.agent
    if agent is None:
        return {}
    return {
        "agent_id": agent.id,
        "device_id": agent.device_id,
        "conversation_id": agent.conversation_id,
        "turn_id": agent.turn_id,
    }


def _agent_pii_override(req: _Prepared) -> SessionPIIOverride | None:
    """The PII mode an agent's conversation asks for (``X-Faden-PII-Mode``), as its override.

    An agent's conversation has no server session, so no stored override: the
    SDK sends the mode with each request, as it sends its tool mode. It is
    applied when the agent's setting (or, with none, the tenant's) allows it.
    """
    if req.agent is None or req.agent.pii_mode is None:
        return None
    return SessionPIIOverride(egress_mode=req.agent.pii_mode)


def _agent_tools(payload: dict[str, Any], req: _Prepared) -> dict[str, Any]:
    """Only the gateway tools the agent allows; the caller's own tools stay."""
    tools = payload.get("tools")
    if not tools or req.agent is None or req.agent.agent.server_tools is None:
        return payload
    kept = [
        tool for tool in tools
        if (name := _tool_definition_name(tool)) in req.client_tools or req.agent.allows_server_tool(name)
    ]
    if len(kept) == len(tools):
        return payload
    if not kept:
        return {k: v for k, v in payload.items() if k not in ("tools", "tool_choice")}
    return {**payload, "tools": kept}


def _agent_refuses(req: _Prepared, name: str) -> bool:
    """Whether the agent's server-tool limit rules out running the gateway tool *name*.

    ``_agent_tools`` only trims what the model is offered, and a model (or text
    the app feeds in) can name a tool it was not offered, so the same limit
    is checked where a tool runs. It covers every tool the gateway runs for the
    agent -- MCP, knowledge, attachment and system tools -- except a skill's own
    files, which stay readable. A chat without an agent, or an agent without a
    limit, refuses nothing.
    """
    if req.agent is None or req.agent.agent.server_tools is None:
        return False
    if name == skill_files.NAME:
        return False
    return (name.startswith(MCP_TOOL_PREFIX) or name in _GATEWAY_TOOLS) and not req.agent.allows_server_tool(name)


def _limit_to_agent(req: _Prepared) -> None:
    """Leave out of what the request may find and switch on the tools the agent's limit rules out.

    What is not findable cannot be found by the tool search, picked for the
    question, named in the text, or switched on by an earlier choice of the chat.
    """
    req.mcp_findable = [t for t in req.mcp_findable if not _agent_refuses(req, t.get("qualified_name", ""))]
    req.mcp_on = {n for n in req.mcp_on if not _agent_refuses(req, n)}


def _skills_used(skills: list[ResolvedSkill]) -> list[dict[str, Any]] | None:
    """The skills a request used, for the audit log.

    With the version's content hash: versions are never deleted or changed,
    so the entry names exactly what the model was told.
    """
    if not skills:
        return None
    return [
        {
            "skill_id": str(s.skill_id),
            "name": s.name,
            "slug": s.slug,
            "version": s.version,
            "content_sha256": s.content_sha256,
            "matched_by": s.matched_by,
        }
        for s in skills
    ]


def _skills_note(skills: list[ResolvedSkill]) -> str:
    """The skills' names for the trace, within what a step attribute holds (``trace_steps.py``)."""
    names = ", ".join(s.name for s in skills)
    return names if len(names) <= 120 else names[:119] + "…"


def _pii_note(req: _Prepared) -> dict[str, int]:
    """What the PII scan found, for the trace: how many values, and the pictures it passed on; never which."""
    note = {"entities": sum(req.pii_types.values())}
    if req.pii_pictures_unchecked:
        note["pictures_unchecked"] = req.pii_pictures_unchecked
    return note


def _short_instance(instance_id: Any) -> str:
    """The end of a provider instance's id, as the console shows it for rows without steps."""
    return f"…{str(instance_id)[-8:]}"


def _close_tools(req: _Prepared) -> None:
    """End the tool loop's step with its counts; ``skipped`` when the gateway offered tools and none ran."""
    if req.tools_step is not None:
        req.steps.end(req.tools_step, attrs={"calls": len(req.tool_calls), "rounds": req.tool_iterations})
    elif req.tool_rounds:
        req.steps.skip("tools.loop", "no_tool_called")
    req.tool_rounds = False


def _end_stream_steps(req: _Prepared, stats: Any, *, status_code: int, interrupted: bool) -> None:
    """The steps a stream's end closes.

    A model call without tool rounds ends here (theirs end with each round), and the first token is known
    only now. A later round's call ends here too when its stream was closed before its end: the model failed,
    the client left, or the output check refused the answer. A refused answer's call is ``ok``: the model
    answered, and the check's step says ``blocked``. The check ran while the answer streamed: its step has no
    time of its own.
    """
    failed = status_code >= 400
    status: StepStatus = "error" if failed or interrupted else "ok"
    reason = "upstream_error" if failed else "interrupted" if interrupted else None
    req.steps.end(
        req.model_step, status,
        attrs={"status_code": status_code, "tokens": stats.usage.total_tokens if stats is not None else None},
        reason=reason,
    )
    req.steps.set(req.model_step, ttft_ms=stats.ttft_ms if stats is not None else None)
    req.steps.end(req.steps.last("model.call"), status, reason=reason)  # a step that ended stays as it is
    _close_tools(req)
    if gov.output_window(req.checks):
        req.steps.note(
            "guard.output", "error" if req.blocked_output else "ok",
            reason="blocked" if req.blocked_output else None,
        )


#: What the model is told of a tool that returned nothing. Given an empty tool message, models stopped,
#: guessed, or ended their turn without a word; the SDKs say the same of the host's tools. For the model.
TOOL_RETURNED_NOTHING = "The tool returned no result."


def _or_no_result(content: Any) -> Any:
    """A tool's result as the model gets it: :data:`TOOL_RETURNED_NOTHING` for none, or only spaces."""
    if content is None or (isinstance(content, str) and not content.strip()):
        return TOOL_RETURNED_NOTHING
    return content


@dataclass(slots=True)
class _Prepared:
    """What a request has gathered on its way to the model.

    Filled step by step, so that wherever it fails, the route can release the
    slot it holds and write down how far the request got.
    """

    payload: dict[str, Any]
    egress_payload: dict[str, Any] | None = None
    #: What goes to the model before ``answer_variety`` varied it: a request split into its ``n`` answers
    #: varies each from this.
    unvaried_payload: dict[str, Any] | None = None
    #: How many answers a whole answer is asked for one by one (``answer_variety.split``); ``None``: as sent.
    split_choices: int | None = None
    #: Whether what goes to the model ends in ``answer_variety``'s variation: its answer is stripped of it.
    answer_varied: bool = False
    request_id: str | None = None
    #: The gateway's own id for the request (never the client's ``x-request-id``): what the admission checks
    #: key their reservations on, in ``AdmissionContext`` and ``UsageRecord`` alike.
    reservation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    #: A whole answer's later rounds, its tool loop's: what each sent the model, and its answer once back
    #: (``None`` while on its way). A client that leaves is booked on every round (``_left_usage``).
    later_rounds: list[tuple[dict[str, Any], dict[str, Any] | None]] = field(default_factory=list)
    pii_scope: str = ""
    #: The media URLs the client sent, fetched by the gateway: (url, kind) -> data: URL (media_fetch.py).
    media: dict[tuple[str, str], str] = field(default_factory=dict)
    #: What the client's own pictures leave for the chat's attached ones (picture_check.py); None: no chat.
    picture_room: picture_check.Room | None = None
    token_mapping: dict[str, str] | None = None
    decision: RoutingDecision | None = None
    fallback_outcome: str = "not_used"
    pii_policy: PIIPolicy | None = None
    #: The policy is one an administrator saved for the tenant, not the system
    #: default. Only then does a missing PII service count as a failed scan.
    pii_policy_saved: bool = False
    session_id: str | None = None
    group_id: str | None = None  # the user's usage group, for attribution
    #: The usage group's path at the time of use, root first (``usage_group.py``); empty without one.
    group_path: tuple[str, ...] = ()
    #: The usage group was looked up (it may be none): its row counts for the person's team.
    team_booked: bool = False
    #: The prompt cache the request's model calls may share (``cache_salt.py``); set with the egress payload.
    cache_salt: str | None = None
    project_id: str | None = None  # the session's chat project, for attribution
    #: What admission reserved against the tenant's token caps (``usage.reserved_tokens``).
    estimated_tokens: int = 0
    #: The caps and the admission checks let the request in.
    admitted: bool = False
    #: A cap or an admission check refused the request: its row says so (``refused``), whatever its code.
    refused: bool = False
    #: What the request holds on the tenant's caps until its real usage is known (``ratelimit.py``).
    reservation: Reservation | None = None
    skills: list[ResolvedSkill] = field(default_factory=list)
    #: Skills the user asked for by name (the chat's skill picker).
    requested_skills: list[str] = field(default_factory=list)
    #: Whether the model was offered ``read_skill_file``.
    skill_files: bool = False
    rag_context: dict[str, Any] | None = None
    trace_context: Any = None
    released: bool = False
    #: The slot being taken back after an approval (``_take_slot_back``); ``_release`` stops it.
    retake: asyncio.Task[bool] | None = None
    #: Whether the knowledge tools were offered to the model.
    knowledge: bool = False
    #: Whether the caller has anything in the knowledge base to search; ``None``: not asked, as the tools
    #: could not be offered anyway. With nothing, they are not offered, and a call of one is told so.
    knowledge_to_search: bool | None = None
    #: Attached files too long to include, which the model can search.
    attachments: list[attachment_search.SearchableFile] = field(default_factory=list)
    #: The tools the gateway ran, for the audit log, and in how many rounds.
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    tool_iterations: int = 0
    #: The MCP tools whose server is set to allow personal data.
    mcp_pii_allowed: set[str] = field(default_factory=set)
    #: The tools the client defined: its own to run.
    client_tools: set[str] = field(default_factory=set)
    #: Every tool the client sent, also those a rule or the mode then left out: a call of any of them is
    #: screened as it is handed to the client.
    client_offered: frozenset[str] = frozenset()
    #: The call ids the gateway gave calls that came without one, or with a repeated one (``assign_ids``).
    assigned_call_ids: set[str] = field(default_factory=set)
    #: The names the model gets for the MCP tools, and the names it calls them by (tool_names.py).
    tool_names: ToolNames = field(default_factory=ToolNames)
    #: Whether the system tools were offered (current_time, get_available_tools).
    system_tools: bool = False
    #: The MCP tools the chat may use, in the catalog's order: what
    #: get_available_tools searches.
    mcp_findable: list[dict[str, Any]] = field(default_factory=list)
    #: The MCP tools switched on in the chat: offered, and run when called.
    mcp_on: set[str] = field(default_factory=set)
    #: MCP tools switched on this round, not yet kept with the chat.
    mcp_found: list[str] = field(default_factory=list)
    #: MCP tools offered because the question names them: kept on in the
    #: chat once the model calls them.
    mcp_picked: set[str] = field(default_factory=set)
    #: Whether tools were switched on this round: the next offers them.
    mcp_changed: bool = False
    #: What the model and the tools said to each other, round by round (the
    #: assistant's tool_calls turn, then the tool answers), as the model saw it.
    tool_exchange: list[dict[str, Any]] = field(default_factory=list)
    #: How a streamed answer ended.
    finish_reason: str | None = None
    #: The agent the request runs under (``/v1/agents/{agent}/...``).
    agent: AgentRequest | None = None
    #: Whether the client asked for Faden's events (``X-Faden-Events``).
    faden_events: bool = False
    #: What the egress PII scan found: entity type -> count.
    pii_types: dict[str, int] = field(default_factory=dict)
    #: Pictures the PII scan passed on unchecked (it reads text only): the most any scan of this request
    #: saw, as each scan reads the whole conversation (0.7.2 G).
    pii_pictures_unchecked: int = 0
    #: The pictures of the project's Files the chat's context carries (their names): they go with every
    #: chat of the project, so a refusal of pictures names them.
    project_pictures: list[str] = field(default_factory=list)
    #: A request the gateway makes for itself (``chat_summary``): no session, skills, knowledge or tools.
    internal: str | None = None
    #: The share of the prompt budget the chat's context is fitted to: 0.75 for the one retry after the
    #: model said the context was too long (0.7.2 K).
    context_factor: float = 1.0
    #: How many of the chat's earlier messages its context leaves out, since when the rest go, and the chat:
    #: ``search_chat`` searches the ones left out (0.7.2 K).
    chat_dropped: int = 0
    chat_kept_from: Any = None
    chat_session: uuid.UUID | None = None
    #: Whether ``search_chat`` is offered: a route that calls tools, a chat with messages left out.
    chat_search: bool = False
    #: The chat turn's context use, for ``faden.context`` (0.7.2 K); None outside a chat.
    context_usage: dict[str, Any] | None = None
    #: Faden events not yet sent (tool ends, citations, gateway rounds).
    faden_pending: list[dict[str, Any]] = field(default_factory=list)
    #: Faden events of a whole answer, sent in its ``faden`` object.
    faden_whole: list[dict[str, Any]] = field(default_factory=list)
    #: Faden events sent before the answer (tools the client offered and a rule refuses, the
    #: chat's pictures a model that does not take pictures did not get).
    faden_leading: list[dict[str, Any]] = field(default_factory=list)
    #: The exempt work the request declared (``faden.purpose``, text_marking.py); ``None``: none.
    purpose: str | None = None
    #: The route answers without a mark, as an administrator allowed it.
    unmarked: bool = False
    #: The governance checks this request runs: EE's, and the tenant's tool rules.
    checks: list[Any] = field(default_factory=list)
    #: The calls of this round a grant covered: call id -> the grant. Counted once; the check after a wait
    #: reads it.
    grant_covered: dict[str, uuid.UUID] = field(default_factory=dict)
    #: The calls of this round whose grant records results (L-60): call id -> its evidence row, which gets the
    #: outcome and the start of the result once the call ran.
    grant_results: dict[str, uuid.UUID] = field(default_factory=dict)
    #: The user's messages this request stored in its session.
    user_message_ids: list[uuid.UUID] = field(default_factory=list)
    #: An output check refused the answer: the decision and the answer's HMAC.
    blocked_output: tuple[uuid.UUID | None, str | None] | None = None
    #: The ``X-Faden-Tool-Mode`` header, for a request without a session setting.
    tool_mode_header: str | None = None
    #: The tool mode this request runs under, and what classifies its tools.
    tool_mode: tool_classes.EffectiveMode | None = None
    classifier: tool_classes.Classifier | None = None
    #: The reply's row in the chat session (a turn), written as it starts.
    turn_id: str | None = None
    #: Writing that row, which runs beside the model call.
    turn_written: asyncio.Future[Any] | None = None
    #: A streamed answer's ``faden.provenance`` event, sent before its ``[DONE]`` (``text_receipts``).
    provenance_event: bytes | None = None
    #: The request's steps, as the console's trace shows them (``trace_steps.py``).
    steps: TraceRecorder = field(default_factory=TraceRecorder)
    #: The first model call's step: a stream's first token and tokens are added once it ends.
    model_step: str | None = None
    #: The tool loop's step, from the gateway's first round of tools: the calls and the later model calls sit
    #: under it.
    tools_step: str | None = None
    #: The gateway ran its tool rounds for the request: it offered tools it runs itself.
    tool_rounds: bool = False

    @property
    def instance_id(self) -> str | None:
        return str(self.decision.candidate.instance_id) if self.decision is not None else None

    @property
    def trace_id(self) -> str | None:
        return self.trace_context.trace_id if self.trace_context is not None else None

    @property
    def fallback_error_code(self) -> str | None:
        if self.fallback_outcome == "fallback_to_local_succeeded":
            return "pii_fallback_to_local_succeeded"
        return None

    @property
    def caps_headers(self) -> dict[str, str]:
        """The ``x-ratelimit-*`` headers of the request's answer: none for a tenant without caps."""
        return dict(self.reservation.headers) if self.reservation is not None else {}


class GatewayService:
    """Core shared pipeline for chat + embeddings + models."""

    def __init__(
        self,
        *,
        dao: GatewayDAO,
        router: RouterService,
        proxy: UpstreamProxy,
        adapter: LLMAdapter,
        limiter: RateLimiter,
        audit: AuditService,
        observability: GatewayObservability,
        pii_client: PIIClient | None = None,
        rag_lite_client: RagLiteClient | None = None,
        session_dao: SessionDAO | None = None,
        file_store: FileStore | None = None,
        mcp_client: MCPClient | None = None,
        mcp_tool_cache: MCPToolCache | None = None,
        skills_client: SkillsClient | None = None,
        tool_router: ToolRouter | None = None,
        usage_groups: UsageGroupResolver[Any] | None = None,
        group_memberships: UsageGroupResolver[tuple[str, ...]] | None = None,
        provenance_client: ProvenanceClient | None = None,
    ) -> None:
        self.dao = dao
        self.router = router
        self.proxy = proxy
        self.adapter = adapter
        self.limiter = limiter
        self.audit = audit
        self.observability = observability
        self.pii_client = pii_client
        self.rag_lite_client = rag_lite_client
        self.session_dao = session_dao
        self._file_store = file_store
        self.mcp_client = mcp_client
        self.mcp_tool_cache = mcp_tool_cache
        self.skills_client = skills_client
        self.tool_router = tool_router
        self.usage_groups = usage_groups
        self.group_memberships = group_memberships
        #: Marks each picture an answer carries before it leaves, and signs each answer's text a receipt;
        #: ``None`` with the provenance module off.
        self.provenance_client = provenance_client
        self.stream_buffer: StreamBuffer | None = None

    async def list_models(self, auth: AuthContext) -> dict[str, Any]:
        aliases = await self.dao.list_enabled_aliases_for_tenant(auth.tenant_id)
        # What each one is for, so a chat screen offers chat models and a
        # retrieval setting embedding ones. With models of several kinds behind
        # one gateway, a list that did not say offered an embedding model as a
        # chat model, and picking it failed.
        kinds = await self.dao.alias_kinds([a.alias for a in aliases])
        # Whether each takes pictures (true, false, or null when not known): the chat says so at a
        # picture it would not get. An extra field, as kind is: OpenAI clients read the rest as ever.
        visions = await self.dao.alias_visions([a.alias for a in aliases])
        # How many tokens each takes (null when not known), so a governed client sizes its context to it
        # (0.7.2 K): the smallest of its instances', which a request may go to.
        windows = await self.dao.alias_context_lengths([a.alias for a in aliases])
        # Which thinking levels each tells apart (null: not known), so a chat offers only those (0.7.2 I.2).
        levels = await self.dao.alias_reasoning_levels([a.alias for a in aliases])
        return {
            "object": "list",
            "data": [
                {
                    "id": alias.alias,
                    "alias": alias.alias,
                    "object": "model",
                    "created": int(alias.created_at.timestamp()),
                    "owned_by": "fadenstack",
                    "description": alias.description,
                    "enabled": alias.enabled,
                    "kind": kinds.get(alias.alias),
                    "vision": visions.get(alias.alias),
                    "context_length": windows.get(alias.alias),
                    "reasoning_levels": levels.get(alias.alias),
                }
                for alias in aliases
            ],
        }

    async def route_non_stream(
        self,
        *,
        auth: AuthContext,
        endpoint: str,
        payload: dict[str, Any],
        request_id: str,
        session_id: str | None = None,
        skills: list[str] | None = None,
        agent: AgentRequest | None = None,
        faden_events: bool = False,
        tool_mode: str | None = None,
        purpose: str | None = None,
        context_factor: float = 1.0,
        internal: str | None = None,
    ) -> GatewayResponse:
        started = time.perf_counter()
        rerank: dict[str, Any] | None = None
        images: dict[str, Any] | None = None
        if endpoint == "/v1/rerank":
            rerank, payload = payload, _as_input(payload)
        elif endpoint == "/v1/images/generations":
            if not image_generation.ENABLED:
                # The routes refuse first; this holds for any other caller too: no image model is asked.
                raise image_generation.refusal()
            # The prompt as the pipeline knows texts (``input``): PII, limits and the trace read it there.
            prompt = str(payload.get("prompt") or "")
            images, payload = payload, {"model": payload.get("model"), "input": [prompt]}
        model_alias = _require_model(payload)
        policy = await self.dao.get_tenant_policy(auth.tenant_id)

        req = _Prepared(
            payload=payload, requested_skills=list(skills or []), agent=agent, faden_events=faden_events,
            tool_mode_header=tool_mode, purpose=purpose, context_factor=_context_factor(context_factor),
            internal=internal, steps=TraceRecorder(started, endpoint=endpoint, stream=False),
        )
        result: UpstreamResult | None = None
        error_code: str | None = None
        status_code = 500
        usage_prompt = None
        usage_completion = None
        usage_total = None
        usage: Usage = NO_USAGE
        # ── Observability tracking ──────────────────────────────────────
        retry_count = 0
        finish_reason: str | None = None
        try:
            # Inside the try: a request refused here (rate limit, unknown
            # model) gets its audit row like any other; it got none.
            candidates = await self._admit(
                req, auth=auth, payload=payload, policy=policy, endpoint=endpoint, model_alias=model_alias,
                request_id=request_id, session_id=session_id,
            )
            if rerank is not None:
                candidates = _rerank_routes(model_alias, candidates)
            await self._prepare(
                req,
                auth=auth,
                endpoint=endpoint,
                candidates=candidates,
                request_id=request_id,
                session_id=session_id,
                policy=policy,
                stream=False,
            )
            decision = req.decision
            assert decision is not None and req.egress_payload is not None  # noqa: S101

            req.model_step = req.steps.start("model.call")
            for attempt in range(settings.retry_pre_first_token + 1):
                try:
                    if endpoint == "/v1/embeddings":
                        # Embeddings go to the embeddings API. They were sent
                        # through the chat path, which an embedding model
                        # refuses ("does not support Chat Completions API"),
                        # so /v1/embeddings could not reach one at all.
                        adapter_result = await self.adapter.embedding(
                            **_candidate_adapter_kwargs(decision.candidate),
                            payload=req.egress_payload,
                            cache_salt=req.cache_salt,
                        )
                    elif images is not None:
                        adapter_result = await self.adapter.image_generation(
                            **_candidate_adapter_kwargs(decision.candidate),
                            payload={
                                "model": model_alias,
                                "prompt": req.egress_payload["input"][0],
                                **{k: images[k] for k in _IMAGE_FIELDS if images.get(k) is not None},
                            },
                        )
                    elif rerank is not None:
                        texts = req.egress_payload["input"]
                        query, documents = _in_model_format(decision.candidate, model_alias, texts[0], texts[1:])
                        adapter_result = await self.adapter.rerank(
                            **_candidate_adapter_kwargs(decision.candidate),
                            requested_model=model_alias,
                            query=query,
                            documents=documents,
                            top_n=rerank.get("top_n"),
                            cache_salt=req.cache_salt,
                        )
                    else:
                        adapter_result = await self._whole_chat(req)
                        req.tool_names.answer_back(adapter_result.payload)
                    from faden_gateway.services.gateway.llm_adapter import CompletionResult  # noqa: PLC0415
                    assert isinstance(adapter_result, CompletionResult)  # noqa: S101
                    result = UpstreamResult(
                        status_code=adapter_result.status_code,
                        payload=adapter_result.payload,
                        headers={},
                    )
                    status_code = result.status_code
                    retry_count = attempt
                    break
                except GatewayError:
                    # Refused before the model was asked (request_fields.py): the same request would be again.
                    raise
                except Exception as exc:
                    if attempt >= settings.retry_pre_first_token:
                        # The cause -- a machine's address and port, a TLS alert, a
                        # library's own words -- is the log's; the caller gets the
                        # request id to quote.
                        logger.exception("Request %s: the upstream request failed", request_id)
                        raise GatewayError(
                            status_code=502,
                            message=(
                                "Upstream request failed; the gateway's log has the details "
                                f"under request id {request_id}."
                            ),
                            error_type="server_error",
                            code="upstream_request_failed",
                        ) from exc
            if result is None:
                raise GatewayError(
                    status_code=502,
                    message="Upstream returned no response.",
                    error_type="server_error",
                    code="upstream_request_failed",
                )
            upstream_failed = result.status_code >= 400
            req.steps.end(
                req.model_step, "error" if upstream_failed else "ok",
                attrs={"retries": retry_count, "status_code": result.status_code,
                       "tokens": usage_from_payload(result.payload).total_tokens},
                reason="upstream_error" if upstream_failed else None,
            )
            # The tools the gateway runs: its own, knowledge, attached files,
            # skill files, MCP, the tool router's.
            if endpoint == "/v1/chat/completions" and (
                req.system_tools or req.knowledge or req.attachments or req.skill_files
                or self.mcp_client or self.tool_router
            ):
                req.tool_rounds = True
                result = await self._tool_loop(req, result, auth=auth, request_id=request_id)
                _close_tools(req)
            if endpoint == "/v1/chat/completions" and (req.agent is not None or req.faden_events):
                # Calls of the client's own tools: what it must hear about them, or only the ones it may run
                # unasked. Also where it offered none: a model may still make a call.
                result = await self._hand_whole(req, result, auth=auth, request_id=request_id)

            # The model is done with this request: its slot is free for the
            # next one while the answer is saved and logged.
            await self._release(req)
            if rerank is not None and result.status_code == 200:
                result = UpstreamResult(
                    status_code=200, payload=_reranked(result.payload, rerank, model_alias), headers={},
                )

            # Extract finish_reason from the final result
            _choices = (result.payload or {}).get("choices") or []
            if _choices:
                finish_reason = _choices[0].get("finish_reason")

            usage = usage_from_payload(result.payload)
            usage_prompt = usage.prompt_tokens
            usage_completion = usage.completion_tokens
            usage_total = usage.total_tokens
            # Pictures leave marked as made by AI, or the request fails (the provenance module).
            result, receipts = await self._marked(
                req, result, endpoint=endpoint, model=decision.candidate.litellm_model or model_alias,
                request_id=request_id,
            )
            latency_ms = int((time.perf_counter() - started) * 1000)

            # The client gets the values tokenize mode took out; the trace
            # keeps the answer as the model gave it, with the tokens. Pictures
            # hold no text to restore, and stay out of the trace.
            response_payload = (
                result.payload if images is not None
                else restore_payload(result.payload, req.token_mapping, req.client_tools)
            )
            if req.answer_varied:
                # Before the receipt: it covers the answer as the client gets it.
                response_payload = answer_variety.strip_payload(response_payload)
            if req.faden_events and isinstance(response_payload, dict):
                # Beside the OpenAI fields, which an OpenAI client reads as ever.
                events = [*_pii_events(req), *req.faden_whole]
                faden = response_payload.get("faden") or {}  # a refused tool round's notice stays
                response_payload = {**response_payload, "faden": {**faden, "events": events}}
            if endpoint == "/v1/chat/completions" and gov.output_window(req.checks):
                guard = req.steps.start("guard.output")
                response_payload = await self._check_whole_answer(
                    req, response_payload, auth=auth, request_id=request_id,
                )
                req.steps.end(
                    guard, "error" if req.blocked_output else "ok",
                    reason="blocked" if req.blocked_output else None,
                )
                finish_reason = "content_filter" if req.blocked_output else finish_reason
            text_receipt: str | None = None
            if endpoint == "/v1/chat/completions" and result.status_code == 200 and not req.blocked_output:
                # The answer's text leaves with its receipt, with the module on (text_receipts).
                pictures = receipts
                response_payload, receipts = await self._receipted(
                    req, response_payload, receipts, completion_tokens=usage_completion,
                    model_alias=model_alias, request_id=request_id,
                )
                text_receipt = receipts[0] if len(receipts) > len(pictures) else None

            if req.trace_context is not None:
                self.observability.record_success(
                    req.trace_context,
                    status_code=result.status_code,
                    latency_ms=latency_ms,
                    ttft_ms=None,
                    prompt_tokens=usage_prompt,
                    completion_tokens=usage_completion,
                    total_tokens=usage_total,
                    provider_instance_id=req.instance_id,
                    # A refused answer: the trace gets the model's payload emptied, never the refused
                    # text (only its keyed fingerprint is kept, in the decision record), and no restored
                    # PII. ASVS 5.0 V16.2.5.
                    output_payload=(
                        _emptied(result.payload) if req.blocked_output and isinstance(result.payload, dict)
                        else _image_trace(result.payload) if images is not None else result.payload
                    ),
                )
            # Persist assistant response in session
            await self._persist_assistant_response(
                session_id_str=req.session_id,
                response_payload=response_payload,
                model_alias=model_alias,
                provider_instance_id=req.instance_id,
                trace_id=req.trace_id,
                tool_exchange=req.tool_exchange,
                blocked=req.blocked_output,
                receipt_id=text_receipt,
            )

            # Best effort, and the client need not wait for it.
            _in_background(self._record_skills_usage(req.skills, auth, session_id=req.session_id))

            return GatewayResponse(
                status_code=result.status_code,
                payload=response_payload,
                provider_instance_id=str(decision.candidate.instance_id),
                latency_ms=latency_ms,
                trace_id=req.trace_id,
                provenance=receipts,
                unmarked=req.unmarked,
                headers=req.caps_headers,
            )
        except GatewayError as exc:
            exc.logged = True  # the finally below writes its row
            exc.headers = {**req.caps_headers, **exc.headers}
            error_code = exc.code
            status_code = exc.status_code
            req.steps.fail_running(exc.code)
            if req.trace_context is None:
                req.trace_context = self.observability.start_request_trace(
                    request_id=request_id,
                    tenant_id=auth.tenant_id,
                    user_id=auth.user_id,
                    endpoint=endpoint,
                    model_alias=model_alias,
                    payload={"model": payload.get("model"), "_pii_mode": "pre_upstream_error"},
                    privacy_mode=_privacy_mode(policy, req),
                    stream=False,
                    routing_metadata={"pii_fallback_outcome": req.fallback_outcome},
                )
            self.observability.record_failure(
                req.trace_context,
                status_code=exc.status_code,
                latency_ms=int((time.perf_counter() - started) * 1000),
                provider_instance_id=req.instance_id,
                error_code=exc.code,
                error_message=exc.message,
            )
            raise
        except asyncio.CancelledError:
            # The client left first (views._while_connected); the call to the model is closed with this.
            status_code, error_code = CLIENT_CLOSED, CLIENT_CLOSED_CODE
            req.steps.fail_running(CLIENT_CLOSED_CODE)
            raise
        finally:
            await self._release(req)
            if status_code >= 400:
                await self._mark_turn(req, TurnStatus.FAILED.value)
            metered, source = _whole_metered(
                req, usage, status_code=status_code, input_obj=_input_of(req.egress_payload or payload),
                answer=result.payload if result is not None else None, picture=images is not None,
            )
            await self._settle(req, metered)
            await self._book_team(req, auth)
            await self.audit.log(
                request_id=request_id,
                trace_id=req.trace_id,
                tenant_id=auth.tenant_id,
                user_id=auth.user_id,
                model_alias=model_alias,
                provider_instance_id=req.instance_id,
                endpoint=endpoint,
                status_code=status_code,
                latency_ms=int((time.perf_counter() - started) * 1000),
                ttft_ms=None,
                **_usage_fields(metered, source),
                estimated_tokens=req.estimated_tokens if req.admitted else 0,
                reservation_id=req.reservation_id,
                admitted=req.admitted,
                refused=req.refused,
                error_code=error_code or req.fallback_error_code,
                stream=False,
                provider_name=(
                    req.decision.candidate.litellm_provider
                    if req.decision is not None else None
                ),
                session_id=req.session_id or session_id,
                group_id=req.group_id,
                group_path=req.group_path,
                project_id=req.project_id,
                finish_reason=finish_reason,
                retry_count=retry_count,
                skills_used=_skills_used(req.skills),
                rag_context=req.rag_context,
                mcp_tool_call_count=len(req.tool_calls),
                mcp_tool_loop_iterations=req.tool_iterations,
                pii_pictures_unchecked=req.pii_pictures_unchecked or None,
                tool_calls=req.tool_calls,
                steps=req.steps.finish(status_code=status_code, finish_reason=finish_reason),
                **_agent_log_fields(req),
            )

    async def _marked(
        self, req: _Prepared, result: UpstreamResult, *, endpoint: str, model: str, request_id: str,
    ) -> tuple[UpstreamResult, tuple[str, ...]]:
        """*result* with each picture it carries marked by the provenance engine, and the pictures' receipts.

        As it is with the module off, and for an answer with no pictures. A
        picture that cannot be marked raises the 503 (``picture_marking``):
        none of the answer's pictures leaves.

        While image generation is off, a chat answer that carries a picture is refused instead
        (``image_generation``): neither it nor the rest of the answer leaves, nor is it stored.
        """
        if (
            not image_generation.ENABLED and endpoint == "/v1/chat/completions"
            and result.status_code == 200 and image_generation.answer_carries_pictures(result.payload)
        ):
            logger.warning("Request %s: the model answered with a picture; refused (image generation is off)",
                           request_id)
            raise image_generation.refusal()
        client = self.provenance_client
        if client is None or result.status_code != 200 or not isinstance(result.payload, dict):
            return result, ()
        agent = req.agent.id if req.agent is not None else None
        if endpoint == "/v1/images/generations":
            payload, receipts = await picture_marking.mark_images(
                client, result.payload, model=model, agent=agent, request_id=request_id,
            )
        elif endpoint == "/v1/chat/completions":
            payload, receipts = await picture_marking.mark_chat(
                client, result.payload, model=model, agent=agent, request_id=request_id,
            )
        else:
            return result, ()
        if not receipts:
            return result, ()
        return UpstreamResult(status_code=200, payload=payload, headers=result.headers), tuple(receipts)

    def _pictures_marked(
        self, req: _Prepared, stream: Any, *, model_alias: str, request_id: str,
    ) -> Any:
        """A streamed answer whose pictures leave marked, as a whole answer's do; as it is, the module off.

        While image generation is off, the stream ends with the refusal where a picture would come
        (``image_generation.refuse_pictures``), with the module on or off.
        """
        if not image_generation.ENABLED:
            return image_generation.refuse_pictures(stream)
        if self.provenance_client is None or req.decision is None:
            return stream
        return picture_marking.mark_stream(
            self.provenance_client, stream, model=req.decision.candidate.litellm_model or model_alias,
            agent=req.agent.id if req.agent is not None else None, request_id=request_id,
        )

    def _answer_receipt(
        self, req: _Prepared, text: str, *, completion_tokens: int | None, model_alias: str, request_id: str,
    ) -> Awaitable[SignedReceipt | None] | None:
        """The engine's receipt for the turn's output *text*, to await; ``None``: none asked.

        *text* is the answer's text and its tool calls' arguments
        (``text_receipts.turn_output``). None is with the module off, or for a
        turn with neither. The awaitable never raises: an engine that fails
        gives ``None``.
        """
        client = self.provenance_client
        if client is None or req.decision is None or not text_receipts.has_text(text):
            return None
        candidate = req.decision.candidate
        return text_receipts.sign(
            client,
            text,
            candidate=candidate,
            sent=req.egress_payload or {},
            completion_tokens=completion_tokens,
            model=candidate.litellm_model or model_alias,
            agent=req.agent.id if req.agent is not None else None,
            request_id=request_id,
            purpose=req.purpose,
        )

    async def _receipted(
        self,
        req: _Prepared,
        payload: Any,
        pictures: tuple[str, ...],
        *,
        completion_tokens: int | None,
        model_alias: str,
        request_id: str,
    ) -> tuple[Any, tuple[str, ...]]:
        """A whole answer with its text's receipt: the id before the pictures' receipts (the header).

        A client that asked for events gets ``faden.provenance`` in the
        answer's ``faden`` object, signed or saying it is unsigned. Without a
        receipt -- no text, the module off, the engine failing -- the answer
        is as it was and the receipts are the pictures' alone. An answer with
        several choices (``n``) gets one receipt per choice, in their order;
        the usage counts them all, so each choice's tokens are counted from its
        text for the short-text rule.
        """
        outputs = text_receipts.answer_outputs(payload) or [""]
        tokens = completion_tokens if len(outputs) == 1 else None
        signings = [
            self._answer_receipt(
                req, output, completion_tokens=tokens, model_alias=model_alias, request_id=request_id,
            )
            for output in outputs
        ]
        if all(signing is None for signing in signings):
            return payload, pictures
        signed = await asyncio.gather(*(s for s in signings if s is not None))
        if req.faden_events and isinstance(payload, dict):
            faden = payload.get("faden") if isinstance(payload.get("faden"), dict) else {}
            events = [*(faden.get("events") or []), *(text_receipts.event(s) for s in signed)]
            payload = {**payload, "faden": {**faden, "events": events}}
        return payload, (*(s.receipt_id for s in signed if s is not None), *pictures)

    def _stream_receipt(
        self,
        req: _Prepared,
        *,
        content: str,
        status_code: int,
        closing: bool,
        interrupted: bool,
        stats: Any,
        model_alias: str,
        request_id: str,
        tool_calls: list[dict[str, Any]] | None = None,
    ) -> asyncio.Future[Any] | None:
        """A streamed answer's receipt, being asked for; ``None`` for an answer that gets none.

        Only a complete answer with text or tool calls gets one (both are
        covered): not one that failed, was stopped or refused.
        """
        if not closing or interrupted or status_code >= 400 or req.blocked_output:
            return None
        signing = self._answer_receipt(
            req, text_receipts.turn_output(content, tool_calls),
            completion_tokens=stats.usage.completion_tokens if stats is not None else None,
            model_alias=model_alias, request_id=request_id,
        )
        return _kept(signing) if signing is not None else None

    @staticmethod
    async def _receipt_event(req: _Prepared, signing: asyncio.Future[Any] | None) -> None:
        """The streamed answer's ``faden.provenance`` event, in ``req.provenance_event``.

        Only for a client that reads the gateway's events: signed, or saying
        the answer is unsigned when the engine failed. A client that reads no
        events does not wait for the receipt.
        """
        if signing is not None and req.faden_events:
            req.provenance_event = faden_events.sse_event(text_receipts.event(await signing))

    async def route_stream_chat(
        self,
        *,
        auth: AuthContext,
        payload: dict[str, Any],
        request_id: str,
        session_id: str | None = None,
        skills: list[str] | None = None,
        agent: AgentRequest | None = None,
        faden_events: bool = False,
        tool_mode: str | None = None,
        background: bool = False,
        purpose: str | None = None,
        context_factor: float = 1.0,
    ) -> StreamingGatewayResponse:
        """A streamed chat completion.

        *background* (the chat page): a reply in a chat runs on its own, so
        the page may leave and come back to it; the response only reads it.
        Otherwise the client leaving ends the reply, as it always did.
        """
        started = time.perf_counter()
        endpoint = "/v1/chat/completions"
        model_alias = _require_model(payload)
        policy = await self.dao.get_tenant_policy(auth.tenant_id)

        req = _Prepared(
            payload=payload, requested_skills=list(skills or []), agent=agent, faden_events=faden_events,
            tool_mode_header=tool_mode, purpose=purpose, context_factor=_context_factor(context_factor),
            steps=TraceRecorder(started, endpoint=endpoint, stream=True),
        )
        background = background and bool(session_id) and self.session_dao is not None
        stream_started = False
        stats: StreamStats | None = None
        pre_stream_status_code = 500
        pre_stream_error_code: str | None = None
        pre_stream_error = "The request failed before the model answered."
        try:
            candidates = await self._admit(
                req, auth=auth, payload=payload, policy=policy, endpoint=endpoint, model_alias=model_alias,
                request_id=request_id, session_id=session_id,
            )
            if background:
                await self._check_turn_limits(auth, str(session_id))
            await self._prepare(
                req,
                auth=auth,
                endpoint=endpoint,
                candidates=candidates,
                request_id=request_id,
                session_id=session_id,
                policy=policy,
                stream=True,
            )
            decision = req.decision
            egress_payload = req.egress_payload
            assert decision is not None and egress_payload is not None  # noqa: S101
            # The reply's row, written beside the model call: whatever becomes
            # of the stream, the chat keeps how the reply ended.
            self._start_turn(req, model_alias=model_alias)
            mcp_tools_injected = any(
                (t.get("function", {}).get("name") or "").startswith(MCP_TOOL_PREFIX)
                for t in (egress_payload.get("tools") or [])
            )

            if (
                req.system_tools or req.knowledge or req.attachments or req.skill_files
                or (mcp_tools_injected and (self.mcp_client or self.tool_router))
            ):
                # Rounds: the answer's text streams as it comes, and the tools
                # run between rounds. With tools, a streamed chat used to be
                # answered whole and then replayed: nothing reached the client
                # until every tool had run and the answer was complete.
                req.tool_rounds = True
                wrapped_stream, stats = await wrap_sse_stream(
                    _leading(_pii_events(req), self._govern_output(
                        req, self._stream_tool_rounds(req, auth=auth, request_id=request_id),
                        auth=auth, request_id=request_id, model_alias=model_alias,
                    )),
                )
            else:
                # Ended with the stream (_finish_stream), when its first token and tokens are known.
                req.model_step = req.steps.start("model.call")
                raw_stream = self.adapter.completion(
                    **_candidate_adapter_kwargs(decision.candidate),
                    payload=req.tool_names.out(egress_payload),
                    stream=True,
                    first_token_timeout_sec=_first_token_wait(decision.candidate),
                    cache_salt=req.cache_salt,
                )
                # raw_stream is a coroutine returning AsyncIterator[bytes]
                raw_stream = await raw_stream  # type: ignore[misc]
                raw_stream = self._pictures_marked(
                    req, raw_stream, model_alias=model_alias, request_id=request_id,
                )
                # The tokens tokenize mode put in go back to the values as the
                # answer streams. They were not: the mapping was dropped here,
                # and the chat page -- which always streams -- showed
                # "Hello [PERSON_1]".
                restored = restore_sse(raw_stream, req.token_mapping, req.client_tools)
                if req.answer_varied:
                    restored = answer_variety.strip_sse(restored)
                if req.agent is not None or req.faden_events:  # also where the client offered no tools
                    restored = self._client_stream(req, restored, auth=auth, request_id=request_id)
                wrapped_stream, stats = await wrap_sse_stream(
                    _leading(_pii_events(req), self._govern_output(
                        req, restored, auth=auth, request_id=request_id, model_alias=model_alias,
                    )),
                )
            stream_started = True

            # Start stream buffer for SSE reconnection
            _sbuf = self.stream_buffer
            _sbuf_sid = req.session_id
            if _sbuf and _sbuf_sid:
                _sbuf.start(_sbuf_sid, trace_id=req.trace_id, turn_id=req.turn_id)

            def _finish(
                content: str, status_code: int, error_code: str | None, closing: bool, saved: asyncio.Event,
                *, interrupted: bool = False, tool_calls: list[dict[str, Any]] | None = None,
            ) -> Awaitable[None]:
                return self._finish_stream(
                    req,
                    auth=auth,
                    request_id=request_id,
                    endpoint=endpoint,
                    model_alias=model_alias,
                    session_id=session_id,
                    started=started,
                    stats=stats,
                    content=content,
                    status_code=status_code,
                    error_code=error_code,
                    closing=closing,
                    stream_buffer=_sbuf,
                    buffer_session_id=_sbuf_sid,
                    saved=saved,
                    interrupted=interrupted,
                    tool_calls=tool_calls,
                )

            if background and req.turn_id and _sbuf and _sbuf_sid:
                self._own_session()
                _kept(self._run_turn(req, wrapped_stream, stats, buffer=_sbuf, finish=_finish))

                async def _follow() -> AsyncIterator[bytes]:
                    # The reply as any page that comes back reads it.
                    async for chunk in await _sbuf.subscribe(_sbuf_sid):
                        yield chunk

                return StreamingGatewayResponse(
                    stream=_follow(),
                    provider_instance_id=str(decision.candidate.instance_id),
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    stats=stats,
                    trace_id=req.trace_id,
                    turn_id=req.turn_id,
                    unmarked=req.unmarked,
                    headers=req.caps_headers,
                )

            async def _stream_with_finalize() -> AsyncIterator[bytes]:
                stream_status_code = 200
                stream_error_code: str | None = None
                accumulated_content: list[str] = []
                handed = ToolCalls()
                closing = False
                failure: bytes | None = None
                # Set while the client has not taken a piece: one that takes nothing for long keeps no slot.
                waiting = req.decision.client_wait if req.decision is not None else ClientWait()
                try:
                    async for chunk in wrapped_stream:
                        # The closing [DONE] is held back until the answer is
                        # saved and the request logged. A client that stops at
                        # [DONE] and closes -- as the OpenAI SDKs do -- had
                        # Starlette cancel that work half way: the reply and
                        # the usage row were lost for every such request.
                        piece, seen = _split_done(chunk)
                        closing = closing or seen
                        if not piece:
                            continue
                        # Collect assistant content for persistence, and the tool calls for the receipt
                        _accumulate_stream_content(piece, accumulated_content, handed)
                        # Push to reconnection buffer
                        if _sbuf and _sbuf_sid:
                            _sbuf.push(_sbuf_sid, piece)
                        waiting.since = time.monotonic()
                        yield piece
                        waiting.since = None
                except asyncio.CancelledError:
                    # Starlette stops the stream when its client leaves; the call to the model ends with it.
                    stream_status_code, stream_error_code = CLIENT_CLOSED, CLIENT_CLOSED_CODE
                    raise
                except Exception as exc:
                    stream_status_code = 502
                    stream_error_code = "upstream_stream_failed"
                    # The response has started, so no HTTP error can say it
                    # any more: an error event does, before [DONE]. Without it
                    # a cut-off answer looked like a whole one.
                    failure = _stream_error_event(exc)
                    if isinstance(exc, GatewayError) and exc.code:
                        stream_error_code = exc.code
                    del exc
                    closing = True
                finally:
                    stream_status_code, stream_error_code = _stream_outcome(
                        stats, stream_status_code, stream_error_code,
                    )
                    # Finished even when the client has gone: see _to_the_end.
                    # The closing [DONE] waits only for the saved reply, which a
                    # client can see (the chat page reloads the session there);
                    # the audit row and the trace follow on their own.
                    saved = asyncio.Event()
                    await _to_the_end(_finish(
                        "".join(accumulated_content), stream_status_code, stream_error_code, closing, saved,
                        tool_calls=handed.calls(),
                    ), until=saved)
                if failure is not None:
                    yield failure
                if closing:
                    # The answer's receipt, after its last token (``_finish_stream`` asks for it).
                    if req.provenance_event is not None:
                        yield req.provenance_event
                    yield _DONE_EVENT

            return StreamingGatewayResponse(
                stream=_stream_with_finalize(),
                provider_instance_id=str(decision.candidate.instance_id),
                latency_ms=int((time.perf_counter() - started) * 1000),
                stats=stats,
                trace_id=req.trace_id,
                turn_id=req.turn_id,
                unmarked=req.unmarked,
                headers=req.caps_headers,
            )
        except GatewayError as exc:
            exc.logged = True  # the finally below writes its row
            exc.headers = {**req.caps_headers, **exc.headers}
            pre_stream_status_code = exc.status_code
            pre_stream_error_code = exc.code
            pre_stream_error = exc.message
            req.steps.fail_running(exc.code)
            if req.trace_context is None:
                req.trace_context = self.observability.start_request_trace(
                    request_id=request_id,
                    tenant_id=auth.tenant_id,
                    user_id=auth.user_id,
                    endpoint=endpoint,
                    model_alias=model_alias,
                    payload={"model": payload.get("model"), "_pii_mode": "pre_upstream_error"},
                    privacy_mode=_privacy_mode(policy, req),
                    stream=True,
                    routing_metadata={"pii_fallback_outcome": req.fallback_outcome},
                )
            self.observability.record_failure(
                req.trace_context,
                status_code=exc.status_code,
                latency_ms=int((time.perf_counter() - started) * 1000),
                provider_instance_id=req.instance_id,
                error_code=exc.code,
                error_message=exc.message,
            )
            raise
        finally:
            if not stream_started:
                await self._release(req)
                # The question was saved before this failed: the chat keeps the
                # failure with it, to be seen and tried again after a reload.
                if req.session_id:
                    try:
                        await self._persist_stream_assistant_response(
                            session_id_str=req.session_id,
                            content="",
                            model_alias=model_alias,
                            trace_id=req.trace_id,
                            status=TurnStatus.FAILED.value,
                            error=pre_stream_error,
                            turn=req,
                        )
                    except Exception:
                        logger.warning("Failed to keep the failed reply", exc_info=True)
                # It never reached the model: it used nothing of what it reserved.
                await self._settle(req, NO_USAGE)
                await self._book_team(req, auth)
                await self.audit.log(
                    request_id=request_id,
                    trace_id=req.trace_id,
                    tenant_id=auth.tenant_id,
                    user_id=auth.user_id,
                    model_alias=model_alias,
                    provider_instance_id=req.instance_id,
                    endpoint=endpoint,
                    status_code=pre_stream_status_code,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    ttft_ms=None,
                    prompt_tokens=None,
                    completion_tokens=None,
                    total_tokens=None,
                    estimated_tokens=req.estimated_tokens if req.admitted else 0,
                    reservation_id=req.reservation_id,
                    admitted=req.admitted,
                    refused=req.refused,
                    error_code=pre_stream_error_code or req.fallback_error_code,
                    stream=True,
                    provider_name=(
                        req.decision.candidate.litellm_provider
                        if req.decision is not None else None
                    ),
                    session_id=session_id,
                    group_id=req.group_id,
                    group_path=req.group_path,
                    project_id=req.project_id,
                    finish_reason=None,
                    retry_count=0,
                    skills_used=_skills_used(req.skills),
                    rag_context=req.rag_context,
                    mcp_tool_call_count=0,
                    mcp_tool_loop_iterations=0,
                    pii_pictures_unchecked=req.pii_pictures_unchecked or None,
                    tool_calls=[],
                    steps=req.steps.finish(status_code=pre_stream_status_code),
                    **_agent_log_fields(req),
                )

    # ------------------------------------------------------------------
    # On the way to the model
    # ------------------------------------------------------------------

    async def _admit(
        self,
        req: _Prepared,
        *,
        auth: AuthContext,
        payload: dict[str, Any],
        policy: Any | None,
        endpoint: str,
        model_alias: str,
        request_id: str,
        session_id: str | None,
    ) -> list[Any]:
        """The tenant's caps, the extensions' admission checks, then the routes; raises when it cannot go on.

        The request reserves its estimate against the caps (``req.reservation``, settled with the real
        usage once it is known: :meth:`_settle`). A refusal counts nothing: an extension's refusal gives
        the caps' reservation back, the request with it.
        """
        req.estimated_tokens = reserved_tokens(payload, endpoint)
        caps = Caps.of(policy)
        checks = extension_registry.admission_checks
        # A step only where there is something to check: a refusal ends it as an error (its code the reason).
        limit_step = req.steps.start("admission.limit") if caps or checks else None
        if caps:
            admitted = await self.limiter.admit(
                tenant_id=auth.tenant_id, caps=caps, tokens=req.estimated_tokens,
                zone=usage_settings.current().zone,
            )
            if isinstance(admitted, CapRefusal):
                req.refused = True
                raise admitted.error()
            req.reservation = admitted
        if checks:  # none in core: no lookups for them either
            context = await self._admission_context(
                req, auth, model_alias=model_alias, endpoint=endpoint, request_id=request_id,
                session_id=session_id,
            )
            refusal = await usage_hooks.first_refusal(checks, context)
            if refusal is not None:
                req.refused = True
                if req.reservation is not None:
                    await self.limiter.release(req.reservation)
                raise usage_hooks.refused(refusal, req.caps_headers)
        req.steps.end(limit_step)
        req.admitted = True
        routing = req.steps.start("route.model", attrs={"model": model_alias})
        candidates = await self.router.resolve_alias(alias=model_alias, tenant_id=auth.tenant_id)
        _check_kind(endpoint, model_alias, candidates)
        req.steps.end(routing, attrs={"routes": len(candidates)})
        return candidates

    async def _admission_context(
        self, req: _Prepared, auth: AuthContext, *, model_alias: str, endpoint: str, request_id: str,
        session_id: str | None,
    ) -> AdmissionContext:
        """The request as an admission check sees it: the person's team and its path, the chat's project.

        A failed team lookup gives the person's last known team (``usage_group.py``); with none known, the
        check is told (``team_unknown``) instead of seeing a person without a team.
        """
        team_unknown = False
        if self.usage_groups is not None:
            team, team_unknown = await self.usage_groups.resolve_known(auth.user_id)
            self._book_on(req, team)
        return AdmissionContext(
            tenant_id=auth.tenant_id,
            user_id=auth.user_id,
            group_id=req.group_id,
            project_id=await self._project_of(auth, session_id),
            agent_id=req.agent.id if req.agent is not None else None,
            model_alias=model_alias,
            endpoint=endpoint,
            request_id=request_id,
            estimated_tokens=req.estimated_tokens,
            group_path=req.group_path,
            reservation_id=req.reservation_id,
            team_unknown=team_unknown,
        )

    async def _project_of(self, auth: AuthContext, session_id: str | None) -> str | None:
        """The project the caller's chat *session_id* is in, if any."""
        if not session_id or self.session_dao is None:
            return None
        try:
            sid = uuid.UUID(session_id)
        except ValueError:
            return None
        sess = await self.session_dao.get_session(
            session_id=sid, tenant_id=auth.tenant_id, user_id=auth.user_id,
        )
        return str(sess.project_id) if sess is not None and sess.project_id else None

    @staticmethod
    def _book_on(req: _Prepared, value: Any) -> None:
        """Book the request on the team the resolver answered (``UsageTeam``, or its id), with its path."""
        team = usage_team(value)
        req.group_id = team.group_id if team is not None else None
        req.group_path = team.path if team is not None else ()
        req.team_booked = True

    async def _book_team(self, req: _Prepared, auth: AuthContext) -> None:
        """Look the person's usage group up for a request whose row is about to be written without it.

        A request refused before the lookups (a cap, an unmarked route, a missing model) counted as
        unassigned, so its team never saw its refusals. The resolver is cached: mostly no round trip.
        """
        if req.team_booked or self.usage_groups is None:
            return
        try:
            self._book_on(req, await self.usage_groups.resolve(auth.user_id))
        except Exception:  # the row is written either way
            logger.warning("Could not look up the usage group of a refused request", exc_info=True)

    async def _settle(self, req: _Prepared, usage: Usage) -> None:
        """Replace the request's reservation on the caps by its real input and output, once.

        A request that did not reach a model (or reported nothing) used none.
        """
        if req.reservation is None or req.reservation.settled:
            return
        try:
            await self.limiter.settle(req.reservation, usage.tokens)
        except Exception:
            logger.warning("Settling request %s on the caps failed", req.request_id, exc_info=True)

    # ------------------------------------------------------------------
    # Governance (services/gateway/governance.py)
    # ------------------------------------------------------------------

    def _context(
        self, req: _Prepared, auth: AuthContext, request_id: str, stage: gov.GovernanceStage,
        session_id: str | None = None, **fields: Any,
    ) -> gov.GovernanceContext:
        return gov.GovernanceContext(
            stage=stage,
            tenant_id=auth.tenant_id,
            user_id=auth.user_id,
            agent_id=req.agent.agent.id if req.agent is not None else None,
            session_id=session_id or req.session_id,
            request_id=request_id,
            **fields,
        )

    async def _resolve_tool_mode(
        self, req: _Prepared, auth: AuthContext, annotations: Mapping[str, Mapping[str, Any]] | None,
    ) -> None:
        """The chat's tool mode (narrowed by any ceiling), what classifies its tools, and its check.

        The session's setting when it has one, else the ``X-Faden-Tool-Mode``
        header, else Ask; both given, the narrower. EE ceilings narrow it
        further (``registry.tool_mode_ceilings``). *annotations*: the MCP
        tools' own, by qualified name.
        """
        header = tool_classes.parse_mode(req.tool_mode_header)
        chosen = header
        sid = _uuid_or_none(req.session_id)
        if sid is not None:
            policy = await self.dao.get_session_execution_policy(sid)
            stored = tool_classes.parse_mode(policy.tool_mode if policy else None)
            if stored is not None:
                chosen = tool_classes.narrowest(stored, header) if header else stored
        groups: tuple[str, ...] = ()
        groups_unavailable = False
        if extension_registry.tool_mode_ceilings and self.group_memberships is not None:
            # A failed lookup is not "in no group": the ceilings are told (usage_group.resolve_for_policy).
            try:
                groups = await self.group_memberships.resolve_for_policy(auth.user_id) or ()
            except GroupsUnavailableError:
                groups_unavailable = True
                logger.warning("Groups unreadable for request %s; ceilings are told", req.request_id)
        # An agent's conversations start in its default level and go no higher than its highest (sdk/38 §5).
        default, limit = req.agent.agent.levels() if req.agent is not None else (None, None)
        # Bypass only where the installation allows it (sdk/09 L-57); read only when a chat asks for it.
        bypass_allowed = False
        if chosen is tool_classes.ToolMode.BYPASS and limit is tool_classes.ToolMode.BYPASS:
            found = await approval_settings.current(self.dao.session.bind)
            bypass_allowed = found.bypass_allowed
        req.tool_mode = await tool_classes.effective(
            chosen, extension_registry.tool_mode_ceilings,
            tool_classes.CeilingContext(
                tenant_id=auth.tenant_id, user_id=auth.user_id,
                agent_id=req.agent.agent.id if req.agent is not None else None,
                session_id=req.session_id, groups=tuple(groups), groups_unavailable=groups_unavailable,
            ),
            default=default, limit=limit, bypass_allowed=bypass_allowed,
        )
        tools = req.agent.agent.host_tool_contract if req.agent is not None else ()
        class_rows = await self.tenant_class_rules(auth.tenant_id)
        if class_rows is None and not any(isinstance(c, gov.UnreadableRulesCheck) for c in req.checks):
            req.checks.append(gov.UnreadableRulesCheck())  # every call that would run asks (F7)
        # The admins' allow rules, read with the tool rules (``_governance_checks``), for ``permit``.
        rule_check = next((c for c in req.checks if isinstance(c, gov.ToolRuleCheck)), None)
        req.classifier = tool_classes.Classifier(
            rules=class_rows if class_rows is not None else tool_classes.TenantRules(),
            gateway_tools=frozenset(_GATEWAY_TOOLS),
            contract={str(t.get("name", "")): str(t.get("risk") or "") for t in tools} if req.agent else None,
            annotations=annotations,
            approvals={str(t.get("name", "")): str(t["approval"]) for t in tools if t.get("approval")},
            # An SDK's tool an admin accepted counts for that agent alone (tool_classes.Classifier, step 4).
            agent_id=req.agent.agent.id if req.agent is not None else None,
            allows=rule_check.allows() if rule_check is not None else (),
        )
        req.checks.append(ToolModeCheck(req.classifier, req.tool_mode.mode))

    async def tenant_class_rules(self, tenant_id: str) -> tool_classes.TenantRules | None:
        """The tenant's tool class rows, at most 30 s old; ``None`` when they cannot be read.

        Through :meth:`_read_rules`: then every call that would run asks.
        """
        return await self._read_rules(
            lambda: tool_classes.class_rules.for_tenant(self.dao.session, tenant_id),
        )

    async def _read_rules(self, read: Callable[[], Awaitable[Any]]) -> Any:
        """*read*'s rules, or ``None`` when they cannot be read: then every call that would run asks (F7).

        Asks, not refuses: owner decision, 28 Dec 2026 (``gov.UnreadableRulesCheck``). Only a database or
        network error counts as unreadable (``gov.UNREADABLE_ERRORS``); any other error is a fault in the code
        and ends the request refused. ASVS 5.0 V16.5.3: fail closed, never open.

        On Postgres the read runs in a savepoint of the request's session. A statement that fails aborts a
        Postgres transaction; rolled back to the savepoint, the request's session reads and writes on, so the
        call asks and its record says the rules were unreadable, on a tool round and in the host-command check
        as at the start (ASVS 5.0 V16.5.2). Only a database that is gone ends the request refused: the
        rollback fails too, and so does the next statement. Elsewhere (SQLite, in tests) a failed read leaves
        the transaction open, and a savepoint cannot open while another statement is still being read.
        """
        session = self.dao.session
        try:
            if session.bind.dialect.name != "postgresql":
                return await read()
            async with session.begin_nested():
                return await read()
        except gov.UNREADABLE_ERRORS:
            logger.exception("Tool rules unreadable; every tool call that would run asks")
            return None

    async def _grant_snapshot(self, req: _Prepared, auth: AuthContext) -> None:
        """``faden.grants`` before the answer when the device has live grants for the agent (sdk/40 A2.1).

        The SDK replaces its copy with it, so a grant revoked elsewhere or spent leaves its marker. A device
        without grants hears nothing, nor does a client that reads no events; a failed read sends nothing.
        """
        if not req.faden_events or req.agent is None or not req.agent.device_id:
            return
        profile = req.agent.agent
        owner = grants.Owner(
            tenant_id=auth.tenant_id, user_id=auth.user_id, agent_id=profile.id,
            agent_version=profile.version, device_id=req.agent.device_id,
        )
        event = await grants.snapshot(self.dao.session.bind, owner)
        if event is not None:
            req.faden_leading.append(event)

    async def _read_tool_policy(self, req: _Prepared, auth: AuthContext) -> None:
        """The tool rules, the chat's tool mode and its ceilings, read again for the calls about to be run.

        A request runs up to ``mcp_tool_loop_max_iterations`` tool rounds and may wait
        ``governance_approval_timeout_s`` for the user, so what an admin or the user changed meanwhile -- a
        rule turned to deny, a ceiling lowered, the chat set to Read only -- holds for the next call that
        runs, not the next request (ASVS 5.0 V8.3.2). The connection goes back at once: the user may be asked
        next, for minutes.
        """
        req.checks = await self._governance_checks(auth)
        await self._resolve_tool_mode(req, auth, req.classifier.annotations if req.classifier else None)
        await self._release_request_connection()

    def _hidden(self, req: _Prepared, name: str) -> bool:
        if req.tool_mode is None or req.classifier is None:
            return False
        decision = tool_classes.permit(req.tool_mode.mode, req.classifier, name).decision
        return decision is tool_classes.Decision.HIDDEN

    def _asked_unheard(self, req: _Prepared, name: str) -> bool:
        """Whether *name* is a tool of an agent's client that would ask first, and the client reads no events.

        The client runs its own tools, and only a client that reads the gateway's events is told to ask about
        a call (:meth:`_client_call_events`). One that cannot be told is not offered a tool that the chat's
        tool mode or the agent's author asks about (``tool_classes.decide``: the class, ``approval``, a tool
        that reaches outside), as for a rule (:meth:`_screen_client_tools`): the gateway decides, not a client
        that may not ask (ASVS 5.0 V8.3.1). Without a tool mode it is offered none. ``/v1/chat/completions``
        without an agent offers a caller's functions as it sends them.
        """
        if req.faden_events or req.agent is None or name not in req.client_tools:
            return False
        if req.tool_mode is None or req.classifier is None:
            return True
        decision = tool_classes.permit(req.tool_mode.mode, req.classifier, name).decision
        return decision is not tool_classes.Decision.RUN

    def _offer_by_mode(self, req: _Prepared, egress: dict[str, Any]) -> dict[str, Any]:
        """The tools the mode lets the model see; the others are not offered at all.

        A client that reads no events is offered only those of its own tools that run without asking
        (:meth:`_asked_unheard`). An agent's client offers its tools as ``tools``: the older ``functions``
        and ``function_call`` would reach the model past the tool mode, so they are not sent on.
        """
        if req.agent is not None and {"functions", "function_call"} & egress.keys():
            egress = {k: v for k, v in egress.items() if k not in {"functions", "function_call"}}
        tools = egress.get("tools") or []
        kept = [
            t for t in tools
            if not self._hidden(req, name := _tool_definition_name(t)) and not self._asked_unheard(req, name)
        ]
        hidden = [_tool_definition_name(t) for t in tools if t not in kept]
        if req.faden_events and req.tool_mode is not None:
            req.faden_leading.append({"type": "CUSTOM", "name": "faden.tool_mode", "value": {
                **req.tool_mode.as_dict(), "hidden": hidden,
            }})
        if not hidden:
            return egress
        for name in hidden:
            req.client_tools.discard(name)
        out = {k: v for k, v in egress.items() if k != "tools"}
        if kept:
            out["tools"] = kept
        choice = out.get("tool_choice")
        if not kept or (isinstance(choice, dict) and (choice.get("function") or {}).get("name") in hidden):
            out.pop("tool_choice", None)
        if not kept:
            out.pop("parallel_tool_calls", None)  # a model server may refuse it without tools
        return out

    async def _governance_checks(self, auth: AuthContext) -> list[Any]:
        """EE's checks, the tenant's tool rules and the person's own; empty in a core install without rules.

        Rules that cannot be read make every call that would run ask (``gov.UnreadableRulesCheck``, F7).
        """
        checks: list[Any] = list(extension_registry.governance_checks)
        rules = await self._read_rules(
            lambda: gov.tool_rules.for_tenant(self.dao.session, auth.tenant_id, auth.user_id),
        )
        if rules is None:
            checks.append(gov.UnreadableRulesCheck())
        elif rules:
            checks.append(gov.ToolRuleCheck(rules))
        return checks

    async def check_host_tool(
        self,
        *,
        auth: AuthContext,
        agent: AgentRequest,
        name: str,
        arguments: dict[str, Any],
        mode: str,
        request_id: str,
    ) -> tuple[dict[str, Any], gov.Verdict | None]:
        """Check a named device tool without a model call or native execution.

        Uses the chat pipeline's mode/classification and governance checks. A
        user command must be explicitly in a published host contract; an empty
        contract is not authority for an arbitrary out-of-band command.

        Returns the result and the verdict to record: the checks' verdict, or, for a call that runs only
        because an admin's ``allow`` rule lifted the mode's question, that rule's record
        (``gov.lifted_verdict``), as the chat paths keep it (F12). Its message names the rule.
        """
        if not agent.agent.published or name not in agent.agent.host_tools:
            return {
                "decision": "deny",
                "tool_class": "unknown",
                "effective_tool_mode": "off",
                "required_by_rule": False,
                "message": "This command is not in the published host tool contract.",
            }, None
        req = _Prepared(payload={}, agent=agent, tool_mode_header=mode)
        req.checks = await self._governance_checks(auth)
        await self._resolve_tool_mode(req, auth, None)
        ctx = self._context(
            req,
            auth,
            request_id,
            gov.GovernanceStage.TOOL,
            tool_id=name,
            arguments=arguments,
        )
        verdict = await gov.decide(req.checks, ctx)
        assert req.classifier is not None and req.tool_mode is not None  # noqa: S101
        found = tool_classes.permit(req.tool_mode.mode, req.classifier, name)
        classified, decision = found.tool, found.decision
        blocked = decision is tool_classes.Decision.HIDDEN or bool(
            verdict and verdict.blocked
        )
        asks = not blocked and (
            decision is tool_classes.Decision.ASK or verdict is not None
        )
        lifted = found.lifted_by if verdict is None and not blocked and not asks else None
        if lifted is not None:
            allowed = f'Runs without asking: administrator rule "{lifted.pattern}" (allow).'
        else:
            allowed = "Allowed by current tool policy."
        return {
            "decision": "deny" if blocked else "ask" if asks else "run",
            "tool_class": classified.tool_class.value,
            "effective_tool_mode": req.tool_mode.mode.value,
            "required_by_rule": bool(verdict and _floor(req, name, verdict)),
            "message": (
                verdict.decision.message
                if verdict
                else (
                    tool_classes.reason(req.tool_mode.mode, decision, classified.approval, open_world=classified.open_world is True)
                    if blocked or asks
                    else allowed
                )
            ),
        }, verdict if verdict is not None else gov.lifted_verdict(lifted) if lifted is not None else None

    async def _check_input(
        self,
        req: _Prepared,
        *,
        auth: AuthContext,
        session_id: str | None,
        request_id: str,
    ) -> None:
        """Refuse the prompt before anything is stored; the turn stays as a notice, not text."""
        messages = req.payload.get("messages") or []
        ctx = self._context(
            req,
            auth,
            request_id,
            gov.GovernanceStage.INPUT,
            session_id,
            messages=messages,
        )
        verdict = await gov.decide(req.checks, ctx)
        if verdict is None:
            return
        decision_id, digest = await gov.record(
            self.dao.session, ctx, verdict, text=gov.text_of(messages), outcome="block",
        )
        stored_session: str | None = None
        message_id: uuid.UUID | None = None
        sid = _uuid_or_none(session_id)
        if sid is not None and self.session_dao is not None:
            owned = await self.session_dao.get_session(session_id=sid, tenant_id=auth.tenant_id, user_id=auth.user_id)
            if owned is not None:
                stored = await self.session_dao.append_message(
                    session_id=sid, role="user", content="", status=TurnStatus.BLOCKED_INPUT.value,
                    decision_id=decision_id, content_hmac=digest,
                )
                stored_session, message_id = str(sid), stored.id
        await self.dao.session.commit()
        raise gov.prompt_blocked(gov.governance_object(
            verdict, outcome="prompt_blocked", stage=gov.GovernanceStage.INPUT, decision_id=decision_id,
            request_id=request_id, session_id=stored_session, message_id=message_id,
        ))

    async def _screen_client_tools(self, req: _Prepared, *, auth: AuthContext, request_id: str) -> None:
        """The client's tools a rule refuses are not offered to the model.

        The client runs its own tools, so refusing a call would come too late:
        the model never sees the tool. One that needs approval stays for a
        client that reads events: its calls are marked as they are handed over
        (:meth:`_client_call_events`), and the client asks its user. A client
        that cannot be told is not offered it.
        """
        if not any(gov.GovernanceStage.TOOL in c.stages for c in req.checks):
            return
        tools = req.payload.get("tools") or []
        kept = []
        for tool in tools:
            name = _tool_definition_name(tool)
            ctx = self._context(req, auth, request_id, gov.GovernanceStage.TOOL, tool_id=name)
            verdict = await gov.decide(req.checks, ctx)
            if verdict is None or not (verdict.blocked or not req.faden_events):
                kept.append(tool)
                continue
            decision_id, _ = await gov.record(self.dao.session, ctx, verdict, text=None)
            req.client_tools.discard(name)
            req.faden_leading.append(gov.tool_denied_event(
                {}, name, verdict.decision.message, decision_id, decided_by=verdict.decision.decided_by,
            ))
        if len(kept) == len(tools):
            return
        payload = {k: v for k, v in req.payload.items() if k != "tools"}
        if kept:
            payload["tools"] = kept
        choice = payload.get("tool_choice")
        if not kept or (isinstance(choice, dict) and (choice.get("function") or {}).get("name") not in req.client_tools):
            payload.pop("tool_choice", None)
        req.payload = payload

    async def _screen_calls(
        self, req: _Prepared, calls: list[dict[str, Any]], *, auth: AuthContext, request_id: str,
        recheck: bool = False,
    ) -> dict[str, tuple[str, gov.Verdict]]:
        """The gateway's calls a check objects to: call id -> (tool, verdict).

        A call a grant covers is not among them: it runs (:meth:`_covered`). *recheck*: the same round again,
        after a wait; a grant is only read again then, never counted twice.
        """
        if not recheck:
            req.grant_covered = {}
            req.grant_results = {}
        if not any(gov.GovernanceStage.TOOL in c.stages for c in req.checks):
            return {}
        found: dict[str, tuple[str, gov.Verdict]] = {}
        for call in calls:
            name = _mcp_name(req, _tool_name(call))
            if _agent_refuses(req, name):
                continue  # refused when it runs: the user is not asked to approve a call that cannot run
            ctx = self._context(
                req, auth, request_id, gov.GovernanceStage.TOOL, tool_id=name, arguments=_tool_arguments(call),
            )
            verdict = await gov.decide(req.checks, ctx)
            if verdict is None and not recheck:
                await self._bypass_evidence(req, auth, call, name)
                verdict = await self._note_lifted(req, ctx, name)  # asks when the allow's record failed
            if verdict is None:
                continue
            if await self._covered(req, auth, call, name, verdict, recheck=recheck):
                continue
            found[call.get("id", "")] = (name, verdict)
        return found

    async def _note_lifted(self, req: _Prepared, ctx: gov.GovernanceContext, name: str) -> gov.Verdict | None:
        """Record a call that runs unasked only because an admin's ``allow`` rule lifted the question.

        One decision record per such call, naming the rule (id and pattern): what let it run is on file
        (F12). Nothing for a call the mode runs anyway. On a session of its own, as every record during a
        stream.

        ``None``: the call runs. When its record cannot be written, the mode's question comes back instead
        (:func:`_unrecorded_lift`): the call asks, as the host-command check refuses then (ASVS 5.0 V16.3.4,
        V16.5.3). No call runs unasked by an allow that the records do not name.
        """
        if req.tool_mode is None or req.classifier is None:
            return None
        rule = tool_classes.permit(req.tool_mode.mode, req.classifier, name).lifted_by
        if rule is None:
            return None
        decision_id, _ = await gov.record_on_own_session(
            self.dao.session.bind, ctx, gov.lifted_verdict(rule), text=None,
        )
        if decision_id is not None:
            return None
        logger.error("Request %s: the record of allow rule %s could not be written; %s asks", req.request_id,
                     rule.id, name)
        return _unrecorded_lift(req, name, rule)

    def _grant_call(self, req: _Prepared, call: dict[str, Any], name: str, side: str) -> grants.Call:
        """*call* as a grant is checked against it: its class, its author's ``approval``, place and level.

        Only for a request of an agent (``req.agent``).
        """
        agent = cast("AgentRequest", req.agent)
        tool = req.classifier.classify(name) if req.classifier is not None else None
        arguments = _tool_arguments(call)
        entry = next((t for t in agent.agent.host_tool_contract if t.get("name") == name), None)
        return grants.Call(
            request_id=req.request_id or "", call_id=str(call.get("id") or ""), tool_id=name,
            tool_class=tool.tool_class.value if tool is not None else "unknown",
            approval=tool.approval if tool is not None else None,
            place=grants.place_of(entry, arguments), arguments=arguments,
            bypass=req.tool_mode is not None and req.tool_mode.mode is tool_classes.ToolMode.BYPASS,
            side=side,
        )

    def _grant_owner(self, req: _Prepared, auth: AuthContext) -> grants.Owner:
        """Whose grants a call of this request may use; only for an agent's request from a device."""
        agent = cast("AgentRequest", req.agent)
        return grants.Owner(
            tenant_id=auth.tenant_id, user_id=auth.user_id, agent_id=agent.agent.id,
            agent_version=agent.agent.version, device_id=agent.device_id or "",
            conversation_id=agent.conversation_id,
        )

    async def _bypass_evidence(
        self, req: _Prepared, auth: AuthContext, call: dict[str, Any], name: str, *, side: str = "gateway",
    ) -> None:
        """Record a call no check objects to against the chat's Bypass grant; none for a chat not in Bypass.

        Every call under Bypass is evidence (sdk/09 L-60), not only those it spared a question.
        """
        if req.tool_mode is None or req.tool_mode.mode is not tool_classes.ToolMode.BYPASS:
            return
        if req.agent is None or not req.agent.device_id or not call.get("id"):
            return
        covered = await grants.record_call(
            self.dao.session.bind, self._grant_owner(req, auth), self._grant_call(req, call, name, side),
        )
        self._keep_for_result(req, call, covered)

    async def _note_client_results(self, req: _Prepared, auth: AuthContext, egress: Mapping[str, Any]) -> None:
        """The device's results of covered calls, in this request's tool messages after its egress scan (L-61).

        Only on an agent's route from a device, and only when the request carries tool results.
        """
        if req.agent is None or not req.agent.device_id:
            return
        results = {
            str(m.get("tool_call_id")): _message_text(m.get("content"))
            for m in egress.get("messages") or () if isinstance(m, Mapping) and m.get("role") == "tool"
            and m.get("tool_call_id")
        }
        if results:
            chars = (await approval_settings.current(self.dao.session.bind)).result_summary_chars
            await grants.note_client_results(self.dao.session.bind, self._grant_owner(req, auth), results, chars)

    @staticmethod
    def _keep_for_result(req: _Prepared, call: dict[str, Any], covered: grants.Covered | None) -> None:
        """Remember a covered call whose grant records results, so its run can leave them (L-60)."""
        if covered is not None and covered.evidence_level == "results":
            req.grant_results[str(call.get("id") or "")] = covered.record_id

    async def _covered(
        self, req: _Prepared, auth: AuthContext, call: dict[str, Any], name: str, verdict: gov.Verdict,
        *, recheck: bool = False, side: str = "gateway",
    ) -> uuid.UUID | None:
        """The grant that lets *call* run instead of asking, counted against its budget; ``None``: it asks.

        Only a call that asks because of the chat's tool mode alone looks one up (sdk/38 §6): never a refused
        call, never a floor item (an admin's rule, a policy, the author's ``approval: always``,
        :func:`_floor`), and only on the agent's route from a device -- a grant is the device's. The class and
        the place are checked in ``grants.in_scope``; a Bypass grant covers only while the chat's level is
        Bypass. After a wait (*recheck*) all of this is checked again on *verdict* and the class as they are
        now: a covered call stays covered only while its own grant is active and still covers it (ASVS 5.0
        V8.3.2). Nothing counts twice then, and no other grant is looked up.
        """
        call_id = str(call.get("id") or "")
        if verdict.blocked or any(r.get("check") != ToolModeCheck.name for r in verdict.reasons):
            return None
        if req.agent is None or not req.agent.device_id or not call_id or _floor(req, name, verdict):
            return None
        asked = self._grant_call(req, call, name, side)
        if recheck:
            grant_id = req.grant_covered.get(call_id)
            if grant_id is not None and await grants.still_covers(self.dao.session.bind, grant_id, asked):
                return grant_id
            return None
        covered = await grants.cover_call(self.dao.session.bind, self._grant_owner(req, auth), asked)
        if covered is None:
            return None
        req.grant_covered[call_id] = covered.grant_id
        self._keep_for_result(req, call, covered)
        return covered.grant_id

    async def _ask_approvals(
        self, req: _Prepared, calls: list[dict[str, Any]], screened: dict[str, tuple[str, gov.Verdict]],
        answered: dict[str, bool], *, auth: AuthContext, request_id: str,
    ) -> AsyncIterator[bytes]:
        """Ask the user about each call that needs approval, one at a time; answers go in *answered*.

        Only a stream to a client that reads events can ask; anywhere else the
        call is refused, saying it needs approval. A destructive or
        unclassified call, or one a rule asks about, takes an approval for
        itself alone (``gov.refusal``); the answer's scope is recorded.

        The call waits for its answer from before it is announced, so an
        answer that comes at once -- on any worker -- is heard. While the
        person decides, ``gov.KEEPALIVE`` goes out every
        ``governance_approval_keepalive_s``: the stream is quiet, not gone.
        """
        if not req.faden_events:
            return
        timeout = float(settings.governance_approval_timeout_s)
        keepalive = float(settings.governance_approval_keepalive_s) or timeout
        for call in calls:
            call_id = call.get("id", "")
            name, verdict = screened.get(call_id, ("", None))  # type: ignore[assignment]
            if verdict is None or verdict.blocked:
                continue
            approval_id = uuid.uuid4().hex
            tool_class, rule = self._class_of(req, name), _floor(req, name, verdict)
            arguments, digest = _approval_arguments(call, req.token_mapping)
            pending = await gov.approvals.open(
                tenant_id=auth.tenant_id, user_id=auth.user_id, approval_id=approval_id, timeout=timeout,
                once_only=rule or tool_class in _ONCE_ONLY_CLASSES,
            )
            try:
                yield faden_events.sse_event(gov.approval_event(
                    approval_id, call, name, verdict.decision.message, timeout,
                    tool_class=tool_class, rule=rule, open_world=self._open_world_of(req, name),
                    arguments=arguments, arguments_sha256=digest, index=_call_index(req, calls, call),
                    decided_by=verdict.decision.decided_by,
                ))
                while await pending.answer(within=keepalive) is None and not pending.expired:
                    yield gov.KEEPALIVE
            finally:
                answer = await pending.close()
            answered[call_id] = bool(answer and answer.approved)
            ctx = self._context(req, auth, request_id, gov.GovernanceStage.TOOL, tool_id=name)
            outcome = "expired" if answer is None else "approved" if answer.approved else "rejected"
            # The gateway holds the arguments it showed: the record keeps its own hash, not a client's.
            await gov.record_on_own_session(
                self.dao.session.bind, ctx, verdict, text=None, outcome=outcome,
                answer_scope=answer.scope if answer else None, arguments_sha256=digest,
            )

    async def _recheck_after_wait(
        self, req: _Prepared, calls: list[dict[str, Any]], screened: dict[str, tuple[str, gov.Verdict]],
        answered: dict[str, bool], *, auth: AuthContext, request_id: str,
    ) -> frozenset[str]:
        """After the user's answers, the round's calls checked again on the policy read now (39 F2).

        The answers took up to ``governance_approval_timeout_s``. A call whose verdict is now stricter than
        what the user answered -- refused now, or asking for another reason, such as an "Ask first" rule
        added while the chat's mode asked -- does not run; its new objection goes in *screened*, and its id in
        what this returns, so the refusal says the policy changed. A call that no longer needs approval runs;
        one the user declined still does not.
        """
        await self._read_tool_policy(req, auth)
        now = await self._screen_calls(req, calls, auth=auth, request_id=request_id, recheck=True)
        changed: set[str] = set()
        for call in calls:
            call_id = call.get("id", "")
            before, after = screened.get(call_id), now.get(call_id)
            if after is None or answered.get(call_id) is False:
                continue  # nothing objects now, or the user said no: it runs, or it does not, as answered
            if before is not None and (before[1].blocked or _same_objection(before[1], after[1])):
                continue  # refused already, or what the user answered still stands
            screened[call_id] = after
            changed.add(call_id)
        return frozenset(changed)

    @staticmethod
    def _class_of(req: _Prepared, name: str) -> str:
        """The class the gateway holds for *name*: a rule's, the agent's contract's, else unknown."""
        return req.classifier.classify(name).tool_class.value if req.classifier is not None else "unknown"

    @staticmethod
    def _open_world_of(req: _Prepared, name: str) -> bool:
        """Whether the gateway holds *name* open-world (an admin's rule, the server's hint under one, the SDKs' search)."""
        return req.classifier is not None and req.classifier.classify(name).open_world is True

    async def _client_call_events(
        self, req: _Prepared, calls: list[dict[str, Any]], *, auth: AuthContext, request_id: str,
    ) -> list[dict[str, Any]]:
        """What the client must hear about the calls of its own tools before it runs them.

        The client runs them, so the gateway cannot hold them; it tells the
        client. A call a rule refuses, or of a tool the mode hides, is
        ``faden.tool_denied``. A call a rule says needs approval, or that the
        tool mode asks about, is ``faden.approval_required`` without an
        ``approvalId``: the client asks its user. ``rule`` says the call is a
        floor item (:func:`_floor`: an admin's rule, a policy, the author's
        ``approval: always``) -- the SDK then asks every time, whatever else it
        allowed -- and ``toolClass`` is the class the gateway holds, which the
        SDK never takes looser than its own: with no contract it is unknown,
        so the SDK asks. Refusals and admins' rules and policies are recorded.
        A call a grant covers is ``faden.grant_used``: counted here, the client runs it without asking. That
        event names the call by its id alone, so a call only its place tells is asked about instead: the
        client would take the one grant for every call with that id.

        A call whose arguments the gateway cannot read as a JSON object (:func:`_arguments_unread`) is asked
        about with ``rule: true`` where it is not refused, and no grant covers it: the checks saw none.
        A call by any name but that of a tool the client offered is ``faden.tool_denied`` (ASVS 5.0 V8.3.1):
        a model may name a tool it was not offered, a variant of a name, or a tool of the gateway's.
        """
        if not req.faden_events or not (req.checks or any(
            _arguments_unread(c) or _tool_name(c) not in req.client_offered for c in calls
        )):
            return []
        req.grant_covered = {}
        req.grant_results = {}  # the device's results come in its next request (:meth:`_note_client_results`)
        events: list[dict[str, Any]] = []
        for call in calls:
            name = _tool_name(call)
            if name not in req.client_offered:
                events.append(gov.tool_denied_event(
                    call, name, _UNOFFERED_TOOL_MESSAGE, None, index=_call_index(req, calls, call),
                ))
                continue
            unread = _arguments_unread(call)
            ctx = self._context(
                req, auth, request_id, gov.GovernanceStage.TOOL, tool_id=name,
                arguments=_tool_arguments(call),
            )
            verdict = await gov.decide(req.checks, ctx)
            if verdict is None and unread:
                events.append(gov.client_approval_event(
                    call, name, _UNREAD_ARGUMENTS_MESSAGE, None, tool_class=self._class_of(req, name),
                    rule=True, open_world=self._open_world_of(req, name), index=_call_index(req, calls, call),
                ))
                continue
            if verdict is None:
                await self._bypass_evidence(req, auth, call, name, side="client")
                verdict = await self._note_lifted(req, ctx, name)  # asks when the allow's record failed
                if verdict is None:
                    continue
            if not unread and not _told_by_place(calls, call):
                grant_id = await self._covered(req, auth, call, name, verdict, side="client")
                if grant_id is not None:
                    events.append(grants.used_event(call, name, grant_id))
                    continue
            rule = unread or _floor(req, name, verdict)
            decision_id = None
            if verdict.blocked or verdict.check != ToolModeCheck.name:
                decision_id, _ = await gov.record_on_own_session(
                    self.dao.session.bind, ctx, verdict, text=None,
                )
            message = verdict.decision.message
            index = _call_index(req, calls, call)
            decided_by = verdict.decision.decided_by
            events.append(
                gov.tool_denied_event(call, name, message, decision_id, index=index, decided_by=decided_by)
                if verdict.blocked
                else gov.client_approval_event(
                    call, name, message, decision_id, tool_class=self._class_of(req, name), rule=rule,
                    open_world=self._open_world_of(req, name), index=index, decided_by=decided_by,
                ),
            )
        return events

    async def _screen_client_stream(
        self, req: _Prepared, stream: AsyncIterator[bytes], *, auth: AuthContext, request_id: str,
    ) -> AsyncIterator[bytes]:
        """The model's stream as it is, with :meth:`_client_call_events` before the round ends.

        A stream without the gateway's tools goes to the client as the model
        sends it; the client's tool calls come in pieces. They are put together
        on the way, and what the client must hear about them goes out before
        the chunk that ends the round, so the client has it before it runs them.
        """
        calls = ToolCalls()
        told = False
        buffer = b""  # bytes: a chunk may end inside a character

        async def tell() -> list[bytes]:
            screened = await self._client_call_events(req, calls.calls(), auth=auth, request_id=request_id)
            return [faden_events.sse_event(event) for event in screened]

        async for chunk in stream:
            buffer += chunk
            while b"\n\n" in buffer:
                raw, buffer = buffer.split(b"\n\n", 1)
                if _ends_round(raw.decode("utf-8", errors="replace"), calls) and calls and not told:
                    told = True
                    for event in await tell():
                        yield event
                yield raw + b"\n\n"
        if calls and not told:
            for event in await tell():
                yield event
        if buffer:
            yield buffer

    async def _withheld_calls(
        self, req: _Prepared, calls: list[dict[str, Any]], *, auth: AuthContext, request_id: str,
    ) -> set[int]:
        """The places of the calls an agent's client that reads no events is not handed (ASVS 5.0 V8.3.1).

        Such a client cannot be told to ask first, so a call of one of its own tools reaches it only where
        the policy as it is now runs the call unasked. A call :meth:`_client_call_events` would mark or refuse
        (a rule, a policy, the tool mode, the author's ``approval``, a tool that reaches outside) is held
        back. So is a call by any name but that of a tool the client was offered (:meth:`_asked_unheard`):
        a model may still name a tool it was not offered, a variant of a name, or a tool of the gateway's.
        So is a call whose arguments the gateway cannot read as a JSON object (:func:`_arguments_unread`):
        its checks saw none. A refusal and a rule's or policy's verdict are recorded.
        ``/v1/chat/completions`` without an agent hands a caller's calls over as the model makes them.
        """
        if req.faden_events or req.agent is None:
            return set()
        withheld: set[int] = set()
        for place, call in enumerate(calls):
            name = _tool_name(call)
            if name not in req.client_tools or self._asked_unheard(req, name):
                withheld.add(place)
                continue
            ctx = self._context(
                req, auth, request_id, gov.GovernanceStage.TOOL, tool_id=name,
                arguments=_tool_arguments(call),
            )
            verdict = await gov.decide(req.checks, ctx) if req.checks else None
            if verdict is None:
                # Held back too when the record of the allow that would let it run failed: it would ask.
                if _arguments_unread(call) or await self._note_lifted(req, ctx, name) is not None:
                    withheld.add(place)
                continue
            withheld.add(place)
            if verdict.blocked or verdict.check != ToolModeCheck.name:
                await gov.record_on_own_session(self.dao.session.bind, ctx, verdict, text=None)
        return withheld

    async def _kept_calls(
        self, req: _Prepared, calls: list[dict[str, Any]], *, auth: AuthContext, request_id: str,
    ) -> list[dict[str, Any]]:
        """*calls* without the ones :meth:`_withheld_calls` holds back."""
        withheld = await self._withheld_calls(req, calls, auth=auth, request_id=request_id)
        if withheld:
            logger.info(
                "Request %s: %d tool call(s) held back from a client that reads no events",
                request_id, len(withheld),
            )
        return [call for place, call in enumerate(calls) if place not in withheld]

    async def _hand_whole(
        self, req: _Prepared, result: UpstreamResult, *, auth: AuthContext, request_id: str,
    ) -> UpstreamResult:
        """A whole answer's calls of the client's own tools, as the client may have them.

        A client that reads events hears what it must about them beside the answer. Any other agent's
        client gets only the calls it may run unasked (:meth:`_withheld_calls`); an answer left with no
        call ends as ``stop``.
        """
        choices = (result.payload or {}).get("choices") or [{}]
        if req.faden_events:
            handed = (choices[0].get("message") or {}).get("tool_calls") or []
            req.assigned_call_ids |= assign_ids(handed)  # in place: the client gets the same ids
            req.faden_whole.extend(
                await self._client_call_events(req, handed, auth=auth, request_id=request_id),
            )
            return result
        out = []
        for choice in choices:
            message = choice.get("message") or {}
            handed = message.get("tool_calls") or []
            kept = await self._kept_calls(req, handed, auth=auth, request_id=request_id)
            if len(kept) == len(handed):
                out.append(choice)
                continue
            message = {k: v for k, v in message.items() if k != "tool_calls"}
            message |= {"tool_calls": kept} if kept else {}
            stop = not kept and choice.get("finish_reason") == "tool_calls"
            out.append({**choice, "message": message} | ({"finish_reason": "stop"} if stop else {}))
        if out == choices:
            return result
        return UpstreamResult(
            status_code=result.status_code, payload={**result.payload, "choices": out},
            headers=dict(result.headers),
        )

    def _client_stream(
        self, req: _Prepared, stream: AsyncIterator[bytes], *, auth: AuthContext, request_id: str,
    ) -> AsyncIterator[bytes]:
        """The model's stream as the client may have it.

        A client that reads events is told about its calls; any other agent's client gets only the ones it may
        run unasked.
        """
        if req.faden_events:
            return self._screen_client_stream(req, stream, auth=auth, request_id=request_id)
        if req.agent is not None:
            return self._hold_client_calls(req, stream, auth=auth, request_id=request_id)
        return stream

    async def _hold_client_calls(
        self, req: _Prepared, stream: AsyncIterator[bytes], *, auth: AuthContext, request_id: str,
    ) -> AsyncIterator[bytes]:
        """The model's stream for an agent's client that reads no events: its calls held to the round's end.

        The text goes on as it comes. The client's tool calls come in pieces, and whether one is handed over
        can turn on its arguments, so they are put together and handed over whole before the chunk that ends
        the first answer, without the ones :meth:`_withheld_calls` holds back; a round left with no call ends
        as ``stop``. Calls in a second answer (``n``) are never handed over. An event the gateway cannot read
        is passed on unless it names tool calls.
        """
        held = _HeldCalls()

        async def release(body: dict[str, Any] | None) -> list[bytes]:
            kept = await self._kept_calls(req, held.take(), auth=auth, request_id=request_id)
            req.assigned_call_ids |= assign_ids(kept)  # a call the model sent without an id gets one
            return held.handed(kept, body)

        async def event(raw: bytes) -> list[bytes]:
            body = _parse_sse(raw)
            if body == DONE:
                return [*(await release(None) if held else []), raw + b"\n\n"]
            if not isinstance(body, dict):
                return _unreadable(raw, request_id)
            took, ended = held.add(body)
            released = ended and bool(held)
            out = await release(body) if released else []  # *body* may now end as "stop"
            if not took and not released:
                return [raw + b"\n\n"]
            return [*out, *([] if took and _only_call_pieces(body) else [sse(body)])]

        buffer = b""  # bytes: a chunk may end inside a character
        async for chunk in stream:
            buffer += chunk
            while b"\n\n" in buffer:
                raw, buffer = buffer.split(b"\n\n", 1)
                for out in await event(raw):
                    yield out
        for out in [*(await event(buffer) if buffer else []), *(await release(None) if held else [])]:
            yield out

    async def _refused(
        self, req: _Prepared, call: dict[str, Any], name: str, verdict: gov.Verdict, answer: bool | None,
        *, changed: bool = False, auth: AuthContext, request_id: str, index: int | None = None,
    ) -> str:
        """Record a refused call and tell the client; what the model is told.

        *changed*: the policy turned against the call while the user was asked (:meth:`_recheck_after_wait`).
        """
        message = verdict.decision.message
        if changed:
            message = f"The tool policy changed before this call ran: {message}"
        elif not verdict.blocked:
            message = (
                f"{message} The user declined." if answer is False
                else f"{message} It needs the user's approval, which could not be asked for here."
            )
        ctx = self._context(req, auth, request_id, gov.GovernanceStage.TOOL, tool_id=name)
        decision_id = None
        if verdict.blocked or answer is None or changed:
            decision_id, _ = await gov.record_on_own_session(self.dao.session.bind, ctx, verdict, text=None)
        event = gov.tool_denied_event(
            call, name, message, decision_id, index=index, decided_by=verdict.decision.decided_by,
        )
        if req.faden_events:
            req.faden_pending.append(event)
        return gov.denied_result(name, message, unchecked=verdict.decision.category == gov.UNAVAILABLE)

    def _govern_output(
        self, req: _Prepared, stream: AsyncIterator[bytes], *, auth: AuthContext, request_id: str, model_alias: str,
    ) -> AsyncIterator[bytes]:
        """*stream*, checked before it is forwarded -- unchanged without a check that reads answers."""
        window = gov.output_window(req.checks)
        if not window:
            return stream

        async def check(text: str) -> gov.Verdict | None:
            ctx = self._context(req, auth, request_id, gov.GovernanceStage.OUTPUT, text=text)
            return await gov.decide(req.checks, ctx)

        async def on_block(verdict: gov.Verdict, text: str) -> AsyncIterator[bytes]:
            ctx = self._context(req, auth, request_id, gov.GovernanceStage.OUTPUT)
            decision_id, digest = await gov.record_on_own_session(
                self.dao.session.bind, ctx, verdict, text=text, outcome="block",
            )
            req.blocked_output = (decision_id, digest)
            req.finish_reason = "content_filter"
            found = gov.governance_object(
                verdict, outcome="response_blocked", stage=gov.GovernanceStage.OUTPUT, decision_id=decision_id,
                request_id=request_id, session_id=req.session_id,
            )
            if req.faden_events:
                yield faden_events.sse_event(gov.governance_event(found))
            yield gov.content_filter_chunk({"id": f"chatcmpl-{request_id}", "model": model_alias})
            yield _DONE_EVENT

        return gov.govern_sse(stream, window=window, check=check, on_block=on_block)

    async def _check_whole_answer(
        self, req: _Prepared, payload: Any, *, auth: AuthContext, request_id: str,
    ) -> Any:
        """A whole answer an output check refuses: empty, ``content_filter``, ``faden.governance``."""
        choices = (payload or {}).get("choices") or [] if isinstance(payload, dict) else []
        # Every choice, and an answer in text parts too: what is not read is not checked (ASVS 5.0 V2.2.1).
        text = "\n\n".join(t for t in (_choice_text(c) for c in choices) if t)
        if not text:
            return payload
        ctx = self._context(req, auth, request_id, gov.GovernanceStage.OUTPUT, text=text)
        verdict = await gov.decide(req.checks, ctx)
        if verdict is None or not verdict.blocked:
            return payload
        decision_id, digest = await gov.record_on_own_session(
            self.dao.session.bind, ctx, verdict, text=text, outcome="block",
        )
        req.blocked_output = (decision_id, digest)
        found = gov.governance_object(
            verdict, outcome="response_blocked", stage=gov.GovernanceStage.OUTPUT, decision_id=decision_id,
            request_id=request_id, session_id=req.session_id,
        )
        return {**_emptied(payload), "faden": {**(payload.get("faden") or {}), "governance": found}}

    async def _mark_turn(self, req: _Prepared, status: str) -> None:
        """Set the status of the user's messages this request stored (``failed``: left out of context)."""
        if not req.user_message_ids or self.session_dao is None:
            return
        from sqlalchemy import update  # noqa: PLC0415
        from sqlalchemy.ext.asyncio import AsyncSession  # noqa: PLC0415

        try:
            async with AsyncSession(self.dao.session.bind) as own:
                await own.execute(
                    update(ChatMessage).where(ChatMessage.id.in_(req.user_message_ids)).values(status=status),
                )
                await own.commit()
        except Exception:
            logger.warning("Could not mark the turn %s", status, exc_info=True)

    async def _prepare(
        self,
        req: _Prepared,
        *,
        auth: AuthContext,
        endpoint: str,
        candidates: list[Any],
        request_id: str,
        session_id: str | None,
        policy: Any | None,
        stream: bool,
    ) -> None:
        """Gather the context, pass it through PII, then take a model slot.

        One path for streamed and whole answers alike; they had a copy each,
        and the streaming copy had dropped the PII token mapping.

        The slot is taken last. It used to be taken first and held while RAG,
        the session and the PII scans ran -- close to a second with PII on --
        during which the model could have been answering someone else.

        The session, skills and the MCP tool list do not depend on one
        another, so they are looked up side by side: the request waits for the
        slowest of them, not for their sum.
        """
        req.request_id = request_id
        import hashlib
        req.pii_scope = hashlib.sha256(f"{auth.tenant_id}:{session_id or ''}".encode()).hexdigest()
        chat = endpoint == "/v1/chat/completions"
        # A chat the gateway asks for itself (a chat's summary): checked, routed, marked and logged as any chat,
        # but with no session, skills, knowledge or tools of its own.
        tooled = chat and req.internal is None
        payload = req.payload
        req.client_tools = {_tool_definition_name(t) for t in payload.get("tools") or []}
        req.client_offered = frozenset(req.client_tools)
        req.tool_names = ToolNames(taken=req.client_offered | _GATEWAY_TOOLS)
        if "rag" in payload:
            # Retrieval before the model, on every turn that asked for it, is
            # gone: the model searches when it needs to (knowledge_search).
            raise GatewayError(
                status_code=400,
                message=(
                    "The rag field is no longer supported: models search the "
                    "knowledge base themselves, with the knowledge_search tool."
                ),
                error_type="invalid_request_error",
                code="unsupported_parameter",
                param="rag",
            )
        if chat and not image_generation.ENABLED and image_generation.asks_for_pictures(payload):
            # A chat that asks for pictures in its answer is refused before any model is asked.
            raise image_generation.refusal()
        # A provider at a link-local or cloud metadata address gets no prompt (provider_address.py). Each name
        # not looked up yet can take 2 s: the request holds no pooled database connection meanwhile.
        await self._release_request_connection()
        candidates = await provider_address.usable(candidates)
        # With the provenance module on, a chat answer that would carry no mark is refused, unless an
        # administrator allowed it for the route or the request declared exempt work (text_marking.py).
        if chat and self.provenance_client is not None and req.purpose is None:
            candidates = text_marking.admit(candidates)
        if chat:
            # What a request may not carry is refused before any of it is fetched (picture_check.py).
            picture_check.checked({"messages": payload.get("messages")})
        if chat and media_fetch.needed(payload.get("messages")):
            # The media URLs the client sent, checked and fetched by the gateway before anything is
            # stored or sent: the model gets them as data: URLs (inlined below), and nothing after the
            # gateway fetches a URL a client named. The session step adds the chat's own pictures
            # after this, as data: URLs, which are never fetched. A fetch can take seconds: the
            # request holds no pooled database connection meanwhile.
            await self._release_request_connection()
            req.media = await media_fetch.fetch_messages(payload.get("messages"))
        # Read before anything runs: the session step rewrites the messages.
        question = _last_user_text(payload)
        if chat:
            # Each picture the client sent, by its first bytes, as the gateway fetched it: refused (400)
            # before anything is stored or a model asked, at the place the client put it. Checked again on
            # what leaves, which holds the chat's own pictures too (picture_check.py). Those get what room the
            # client's leave.
            client_media = await media_fetch.inline({"messages": payload.get("messages")}, req.media)
            req.picture_room = picture_check.Room.for_request()
            picture_check.checked(client_media, req.picture_room)
            # Before anything is stored or sent: a refused prompt leaves no text.
            req.checks = await self._governance_checks(auth)
            if gov.output_window(req.checks) and payload.get("n", 1) not in (None, 1):
                # Answers are checked one at a time: more than one per request would leave the others
                # unchecked, or mix their streamed pieces (ASVS 5.0 V2.2.1, closed by default).
                raise GatewayError(
                    status_code=400,
                    message="This installation checks answers, so a request may ask for one answer only: "
                            "leave n out or set it to 1.",
                    error_type="invalid_request_error",
                    code="unsupported_parameter",
                    param="n",
                )
            if req.checks:
                # A check a module installed may ask another service: no pooled connection meanwhile.
                await self._release_request_connection()
                guard = req.steps.start("guard.input", attrs={"checks": len(req.checks)})
                await self._check_input(req, auth=auth, session_id=session_id, request_id=request_id)
                await self._screen_client_tools(req, auth=auth, request_id=request_id)
                req.steps.end(guard)
                payload = req.payload

        # A file too long to include is searched by the model, if every route
        # the request may take calls tools; told apart before the slot.
        searchable = chat and payload.get("tool_choice") != "none" and all(
            knowledge.calls_tools(c) for c in candidates
        )
        # The files the chat has, for skills that come in on a file type. Read
        # before the lookups below: the session step uses the same database
        # session, which cannot run two queries at once.
        file_types = await self._chat_file_types(auth, session_id) if tooled and self.skills_client else []
        session_lookup: Awaitable[Any]
        if not tooled:
            session_lookup = _value((payload, None, None))
        else:
            session_lookup = self._inject_session_context(
                payload, auth, session_id, req=req, searchable=searchable, saved=req.user_message_ids,
                # Sent before the answer, to a client that asked for the events.
                notices=req.faden_leading,
            )
            if session_id:
                # A step of its own only for a chat that has a session to read.
                session_lookup = req.steps.timed("session.context", session_lookup)
        # The skills, knowledge, MCP and usage-team lookups beside it ask other services and can take
        # seconds. Only the session step uses the connection, and it gives it back when it is done, also
        # when it stored nothing (a chat that is not the user's, a retry).
        session_lookup = self._then_released(session_lookup)
        (
            (payload, req.session_id, req.project_id),
            req.skills,
            mcp_tools,
            team,
            req.knowledge_to_search,
        ) = await _together(
            session_lookup,
            req.steps.timed("skills", self._resolve_skills(
                question,
                auth,
                session_id,
                req.requested_skills,
                file_types=file_types,
                # A model that cannot call read_skill_file gets the files inline.
                inline_files_chars=0 if searchable else skill_files.INLINE_CHARS,
                agent=req.agent,
            ))
            if tooled
            else _value([]),
            req.steps.timed("tools.catalog", self.mcp_tool_cache.get_tools(auth.tenant_id))
            if tooled and self.mcp_tool_cache else _value(None),
            self.usage_groups.resolve(auth.user_id) if self.usage_groups else _value(None),
            # Asked before the slot, beside the lookups above; kept a minute (knowledge.py), so most
            # turns wait for nothing.
            self._knowledge_to_search(req, auth, payload, candidates) if tooled else _value(None),
        )
        if tooled:
            # The lookups' results, now known: a skill lookup that matched none is skipped.
            if req.skills:
                req.steps.set(req.steps.last("skills"), skills=_skills_note(req.skills))
            else:
                req.steps.amend(req.steps.last("skills"), status="skipped", reason="no_skill_used")
            req.steps.set(req.steps.last("tools.catalog"), tools=len(mcp_tools or []))
        self._book_on(req, team)
        # The tenant's whole catalog, so that a tool keeps its name from chat to chat (tool_names.py).
        req.tool_names.add(t.get("qualified_name", "") for t in mcp_tools or [])
        if req.skills:
            blocks = [skill_files.skill_block(skill, as_tool=searchable) for skill in req.skills]
            payload = _with_skills(payload, blocks)
        req.payload = payload
        if tooled:
            # The session is resolved (and the user's): its tool mode applies.
            await self._resolve_tool_mode(req, auth, {
                t.get("qualified_name", ""): t["annotations"] for t in mcp_tools or [] if t.get("annotations")
            })
            await self._grant_snapshot(req, auth)
        if mcp_tools:
            req.mcp_findable, req.mcp_on = await self._chat_tools(mcp_tools, auth, req.session_id, req.skills)
            # A tool the mode hides is not found by the tool search either.
            req.mcp_findable = [
                t for t in req.mcp_findable if not self._hidden(req, t.get("qualified_name", ""))
            ]
            req.mcp_on = {n for n in req.mcp_on if not self._hidden(req, n)}
            _limit_to_agent(req)
            picked = {t.get("qualified_name", "") for t in system_tools.picked_for(req.mcp_findable, question)}
            req.mcp_picked = picked - req.mcp_on
            req.mcp_on |= req.mcp_picked
        req.mcp_pii_allowed = _allowing_personal_data(req.mcp_findable)

        req.pii_policy = _resolve_pii_policy(
            policy,
            session_override=(
                await self._session_pii_override(req.session_id or (session_id if req.internal else None), auth)
                or _agent_pii_override(req)
            ),
            agent_allow_mode_override=(
                req.agent.agent.pii_allow_mode_override if req.agent is not None else None
            ),
        )
        req.pii_policy_saved = tenant_set_policy(policy)
        # The request session's last read before the model call is done. The PII scan can take seconds, the
        # slot wait up to ``capacity_wait_sec``: the request holds no pooled database connection meanwhile
        # (ASVS 5.0 V15.2.2).
        await self._release_request_connection()
        scanned, candidates = await self._scan_egress(req, candidates=candidates, request_id=request_id)
        telemetry_payload = None
        if req.pii_policy and not self.pii_client and req.pii_policy_saved and req.pii_policy.telemetry.enabled:
            # Same as a failed telemetry scan: no text in the trace.
            telemetry_payload = {"model": payload.get("model"), "_pii_mode": "fallback"}
        elif req.pii_policy and self.pii_client and req.pii_policy.telemetry.enabled:
            if scanned is not None and req.pii_policy.telemetry.mode != "metrics_only":
                # One scan serves both what leaves and what the trace keeps:
                # the same text was scanned a second time for the trace, which
                # doubled what PII cost every request.
                telemetry_payload = redact_tokens(*scanned)
            else:
                telemetry_payload = await self._apply_telemetry_pii(
                    payload=payload,
                    pii_policy=req.pii_policy,
                    request_id=request_id,
                )

        # Everything that waits on another service is done: now the slot.
        slot = req.steps.start("route.provider")
        req.decision = await self._lease(req, auth, candidates=candidates, request_id=request_id)
        req.steps.end(slot, attrs={"provider": _short_instance(req.decision.candidate.instance_id)})
        if chat and self.provenance_client is not None and req.purpose is None:
            unmarked = text_marking.notice(req.decision.candidate)
            if unmarked is not None:
                req.unmarked = True
                req.faden_leading.append(unmarked)

        egress = payload
        if scanned is not None and _needs_scan(req.pii_policy, req.decision.candidate):
            egress, req.token_mapping = scanned
            egress = self._inject_pii_system_prompt(egress, req.pii_policy)  # type: ignore[arg-type]
        await self._note_client_results(req, auth, egress)

        req.trace_context = self.observability.start_request_trace(
            request_id=request_id,
            tenant_id=auth.tenant_id,
            user_id=auth.user_id,
            endpoint=endpoint,
            model_alias=_require_model(payload),
            payload=telemetry_payload if telemetry_payload is not None else egress,
            privacy_mode=_privacy_mode(policy, req),
            stream=stream,
            routing_metadata={"pii_fallback_outcome": req.fallback_outcome},
        )
        # From here the console can watch the request live, by the trace id the client gets with the answer.
        trace_live.register(req.trace_id, req.steps, tenant_id=auth.tenant_id, user_id=auth.user_id)

        if tooled:
            # Inject current date/time so the model is aware of "today"
            egress = self._inject_datetime_context(egress)
            # Tools only to a route that calls them, when the client has not
            # ruled them out: vLLM refuses a request offering tools otherwise.
            if self._offers_system_tools(req.decision.candidate, payload):
                egress = _with_tools(egress, system_tools.tools(find=bool(req.mcp_findable)))
                req.system_tools = True
                if req.mcp_on:
                    egress = self._merge_mcp_tools(egress, _switched_on(req), auth.tenant_id)
            else:
                req.mcp_on = set()
            if self._offers_knowledge(req, req.decision.candidate, payload):
                egress = _with_tools(egress, knowledge.TOOLS)
                req.knowledge = True
            if req.attachments:
                egress = _with_tools(egress, attachment_search.TOOLS)
            if req.chat_dropped:
                # The chat's left-out messages: searched by a model that calls tools; for one that cannot,
                # the line in their place says to ask the person instead.
                if req.system_tools:
                    egress = _with_tools(egress, chat_search.TOOLS)
                    req.chat_search = True
                else:
                    egress = _unsearchable_dropped(egress, req.chat_dropped)
        # Apply skill-based tool constraints (after all tools are merged)
        if req.skills:
            egress = self._apply_skill_tool_constraints(egress, req.skills)
        if req.agent is not None:
            egress = _agent_tools(egress, req)
        # A skill's own files are always readable: offered after the
        # constraints, which would otherwise take the tool away again.
        if chat and searchable and skill_files.has_files(req.skills):
            egress = _with_tools(egress, skill_files.TOOLS)
            req.skill_files = True
        egress = _without_replayed_tools(egress)
        if chat:
            egress = self._offer_by_mode(req, egress)
            # Last, on what leaves: every media URL as the data: URL the gateway fetched for it. The
            # tool rounds, the retries and the background turn all send this payload on.
            egress = await media_fetch.inline(egress, req.media)
            # Then every picture by its first bytes (PNG, JPEG, WebP, GIF only), their number and size
            # together, and no field that names a multimodal item held elsewhere (picture_check.py; vLLM
            # 0.31.0's advisories, release plan §12.3).
            egress = picture_check.checked(egress)
            # A watermarked model would give the same request the same answer: the request ends in an
            # invisible variation, and n answers are asked for one by one (answer_variety).
            req.unvaried_payload = egress
            try:
                req.split_choices = answer_variety.split(egress, req.decision.candidate, stream=stream)
            except ValueError as exc:
                raise GatewayError(
                    status_code=400, message=str(exc), error_type="invalid_request_error",
                    code="n_not_supported",
                ) from exc
            egress = answer_variety.vary(egress, req.decision.candidate)
            # vary gives the payload itself back where it adds nothing; a split request varies each answer.
            req.answer_varied = req.split_choices is not None or egress is not req.unvaried_payload
        # Every model call of the request -- each tool round, retry and split answer -- keys the engine's
        # prompt cache on the person, or their team (cache_salt.py); the team is known by now.
        req.cache_salt = cache_salt.salt(
            tenant_id=auth.tenant_id, user_id=auth.user_id, group_id=req.group_id,
        )
        req.egress_payload = egress
        # The model call is next, and it lasts seconds.
        await self._release_request_connection()

    async def _release_request_connection(self) -> None:
        """End the request session's transaction, so it holds no pooled connection.

        What the request read or wrote so far is committed here rather than by
        ``get_db_session`` after the response. A session left in its
        transaction kept a connection "idle in transaction" for the whole model
        call: at 64 concurrent streams the gateway held 59 connections, and
        Postgres (100) refused every other service. Later reads and writes
        open a new transaction only for as long as they need it.
        """
        session = self.dao.session
        if session.in_transaction():
            await session.commit()

    async def _then_released(self, step: Awaitable[Any]) -> Any:
        """*step*'s result, once the request session has given its connection back."""
        result = await step
        await self._release_request_connection()
        return result

    async def _search_chat(self, req: _Prepared, arguments: dict[str, Any]) -> tuple[str, bool]:
        """``search_chat`` over this chat's messages older than the first one still in its context.

        The chat was resolved for its owner before the turn (``_inject_session_context``); its messages are
        read oldest first and numbered from 1, so a message keeps its number from one search to the next.
        """
        if req.chat_session is None or self.session_dao is None:
            return chat_search.ChatSearch([]).run(arguments)
        rows = await self.session_dao.list_messages(session_id=req.chat_session)
        earlier = [
            chat_search.EarlierMessage(
                id=str(m.id), number=number, role=m.role, written=m.created_at.isoformat(),
                text=m.content or "",
            )
            for number, m in enumerate(rows, start=1)
            if m.role in ("user", "assistant") and in_context(m)
            and (req.chat_kept_from is None or m.created_at < req.chat_kept_from)
        ]
        return chat_search.ChatSearch(earlier).run(arguments)

    async def _release(self, req: _Prepared) -> None:
        """Give the request's model slot back, once, and stop taking it back if that still waits."""
        if req.retake is not None and not req.retake.done():
            # Its own clean-up, shielded, leaves the queues and gives back a slot it took as it was stopped.
            req.retake.cancel()
        if req.decision is not None and not req.released:
            req.released = True
            await self.router.release(req.decision)

    async def _set_slot_aside(self, req: _Prepared) -> bool:
        """Give the request's model slot back while it waits on a person; whether it held one."""
        held = req.decision is not None and not req.released
        try:
            await self._release(req)
        except Exception:
            # Redis failing here: the slot is no longer renewed and runs out by itself; the answer goes on.
            logger.warning("Giving the model slot back during an approval failed", exc_info=True)
        return held

    async def _take_slot_back(self, req: _Prepared, person: str | None) -> AsyncIterator[bytes]:
        """Take the slot set aside back on the same instance, waiting in turn as a new request would.

        ``RouterService.lease_again`` waits with the request's own lease id and *person*'s turn, so it does
        not go before requests that wait for the model. Keep-alives go out while it waits. Should no slot come
        free within ``capacity_wait_sec``, the answer goes on without one rather than failing after the
        person's answer; the log says so.
        """
        decision = req.decision
        if decision is None:
            return

        async def take_back() -> bool:
            try:
                taken = await self.router.lease_again(decision, person=person)
            except Exception:
                # Redis failing here: the answer goes on, as when no slot comes free.
                logger.warning("Taking the model slot back after an approval failed", exc_info=True)
                return False
            if not taken:
                return False
            # No await in between: a request that ends from here on gives the slot back (``_release``).
            req.released = False
            return True

        retake = req.retake = asyncio.ensure_future(take_back())
        every = max(settings.governance_approval_keepalive_s, 0.1)
        try:
            while not retake.done():
                done, _ = await asyncio.wait({retake}, timeout=every)
                if not done:
                    yield gov.KEEPALIVE
        finally:
            if not retake.done():
                # The client left meanwhile. The wait's own clean-up, shielded, leaves the queues and the
                # person's set and gives back a slot taken as it was cancelled (``RouterService``).
                retake.cancel()
                retake.add_done_callback(lambda t: t.cancelled() or t.exception())
        if retake.cancelled():  # stopped by the request's end (``_release``)
            return
        if not retake.result():
            logger.warning(
                "No slot came free on %s within %s s after an approval; the answer goes on uncounted",
                decision.candidate.instance_id, settings.capacity_wait_sec,
            )

    async def _session_pii_override(self, session_id: str | None, auth: AuthContext) -> Any | None:
        """The PII settings a user chose for this chat session, if any."""
        if not session_id:
            return None
        try:
            sid = uuid.UUID(session_id)
        except (ValueError, TypeError):
            return None
        return await self.dao.get_session_pii_override(sid, auth.tenant_id, auth.user_id)

    @staticmethod
    def _before_pii_settings(req: _Prepared, candidates: list[Any]) -> list[Any]:
        """The routes a request may take while the gateway does not know its PII settings yet.

        ``settings_loader.pii_settings_pending``: the start could not read the
        stored settings, or the PII module is on and no stored default PII
        policy was read (the backend stores it when it starts, which can end
        after the gateway's start; the loader reads it again). What they ask
        for is not known, so a request with no PII policy of its own goes to
        local routes only, as with no policy, and is refused when it has none
        (ASVS 5.0 V16.5.3, fail securely).
        """
        if req.pii_policy is not None or not any(_is_cloud(c) for c in candidates):
            return candidates
        if not settings_loader.pii_settings_pending():
            return candidates
        local = [c for c in candidates if not _is_cloud(c)]
        if local:
            return local
        req.steps.note("pii.scan", "error", reason="refused")
        raise _pii_settings_unavailable()

    async def _scan_egress(
        self,
        req: _Prepared,
        *,
        candidates: list[Any],
        request_id: str,
    ) -> tuple[tuple[dict[str, Any], dict[str, str] | None] | None, list[Any]]:
        """Scan what will leave, when any route it may take calls for it.

        Returns the scan (payload and token mapping), or ``None`` when there is
        none, and the candidates left: only the local ones when a failed scan
        falls back to them. The route is chosen after this -- by the slot -- so
        the scan is made if any candidate needs it, and a route that does not
        gets the payload as it was. While the PII settings are not known, only
        local routes are left (``_before_pii_settings``).
        """
        candidates = self._before_pii_settings(req, candidates)
        pii_policy = req.pii_policy
        if pii_policy is None or not any(_needs_scan(pii_policy, c) for c in candidates):
            req.steps.skip("pii.scan", "not_needed")
            return None, candidates
        if self.pii_client is None and not req.pii_policy_saved:
            # Only the system default applies, and the PII module was never switched on
            # (the backend seeds that default on every install): nothing to enforce.
            _note_default_policy_unenforced()
            req.steps.skip("pii.scan", "pii_off")
            return None, candidates
        scan = req.steps.start("pii.scan")
        if pii_policy.egress.refuse_pictures:
            # The organisation's choice: a picture cannot be checked, so a request with one is refused here,
            # before the scan and whatever fail_action says (0.7.2 G). By default it goes on, with a note.
            _refuse_pictures(req.payload, req.project_pictures)
        try:
            # A policy someone saved, with the PII module off, fails like a scan that errors:
            # fail_action decides. It used to send the payload unscanned, without a word.
            scanned = await self._sanitize(req.payload, pii_policy, req)
            req.steps.end(scan, attrs=_pii_note(req))
            return scanned, candidates
        except Exception as exc:
            req.steps.end(scan, "error", reason="scan_failed")
            fail_action = pii_policy.egress.fail_action
            if fail_action == "block":
                raise _pii_blocked(
                    exc,
                    _PII_MODULE_OFF_MESSAGE if self.pii_client is None
                    else "PII service unavailable and fail_action=block.",
                ) from None
            if fail_action == "fallback_to_local" and any(_is_cloud(c) for c in candidates):
                req.fallback_outcome = "fallback_to_local_attempted"
                local = [c for c in candidates if not _is_cloud(c)]
                if not local:
                    req.fallback_outcome = "fallback_to_local_failed"
                    raise GatewayError(
                        status_code=503,
                        message="PII fallback requested but no local provider candidate is available.",
                        error_type="server_error",
                        code="pii_fallback_no_local_provider",
                    ) from None
                if any(_needs_scan(pii_policy, c) for c in local):
                    again = req.steps.start("pii.scan")
                    try:
                        scanned = await self._sanitize(req.payload, pii_policy, req)
                        req.steps.end(again, attrs=_pii_note(req))
                        return scanned, local
                    except Exception:
                        req.steps.end(again, "error", reason="scan_failed")
                        # Local is let through, as it was before.
                        logger.warning(
                            "PII egress scan failed again for %s; sending to local unscanned", request_id,
                        )
                return None, local
            logger.warning(
                "PII egress scan failed for %s; fail_action=%s, allowing through",
                request_id,
                fail_action,
            )
            return None, candidates

    async def _sanitize(
        self, payload: dict[str, Any], pii_policy: PIIPolicy, req: _Prepared | None = None,
    ) -> tuple[dict[str, Any], dict[str, str] | None]:
        if self.pii_client is None:
            raise PIIModuleOffError
        result = await self.pii_client.sanitize(
            payload=payload,
            policy=pii_policy,
            mode=pii_policy.egress.mode,
            request_id=getattr(req, "request_id", None),
            cache_scope=getattr(req, "pii_scope", ""),
        )
        if req is not None:
            # Types and counts only, for a notice in the UI -- never the values.
            for kind, count in result.entity_types.items():
                req.pii_types[kind] = req.pii_types.get(kind, 0) + count
            req.pii_pictures_unchecked = max(req.pii_pictures_unchecked, result.pictures_unchecked)
        return result.sanitized_payload, result.token_mapping

    async def _lease(
        self, req: _Prepared, auth: AuthContext, *, candidates: list[Any], request_id: str,
    ) -> RoutingDecision:
        """Take a model slot among *candidates*, in the caller's turn."""
        person = person_of(auth.tenant_id, auth.user_id)
        take = self.router.pick_and_lease(candidates=candidates, request_id=request_id, person=person)
        if req.fallback_outcome != "fallback_to_local_attempted":
            return await take
        try:
            decision = await take
        except GatewayError as exc:
            req.fallback_outcome = "fallback_to_local_failed"
            if exc.code == "no_capacity":
                raise GatewayError(
                    status_code=503,
                    message="PII fallback requested but no local provider has free capacity.",
                    error_type="server_error",
                    code="pii_fallback_no_local_capacity",
                    headers=exc.headers,
                ) from exc
            raise
        req.fallback_outcome = "fallback_to_local_succeeded"
        return decision

    # ------------------------------------------------------------------
    # PII helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _mcp_pii_mode_override(
        pii_policy: PIIPolicy | None,
        decision: RoutingDecision | None,
    ) -> str | None:
        """Compute PII mode override for MCP tool calls.

        When the egress PII policy disables scanning for the current
        provider type (e.g. ``enabled_for_local=false`` and the provider
        is local), returns ``"allow"`` so the MCP proxy skips PII
        scanning.  Otherwise returns ``None`` (use server default).
        """
        if pii_policy is None or decision is None:
            return None
        is_cloud = decision.candidate.provider_type.value.startswith("remote_")
        should_scan = (
            (is_cloud and pii_policy.egress.enabled_for_cloud)
            or (not is_cloud and pii_policy.egress.enabled_for_local)
        )
        if not should_scan:
            return "allow"
        return None

    @staticmethod
    def _inject_datetime_context(
        egress_payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Prepend a system message with the current date.

        Ensures the model knows "today's" date so it can reason about
        recency, scheduled events, etc.  Inserted as the very first
        system message so it doesn't displace user-provided prompts.

        The date, not the time: it is the first thing the model reads, and
        vLLM reuses its cache only for an identical prefix. With the minute
        in it, every turn a minute after the last recomputed the whole
        history -- 2 to 3 times the time to the first token at 4k to 10k
        tokens on qwen-chat (2026-09-25).
        """
        messages = egress_payload.get("messages")
        if not isinstance(messages, list):
            return egress_payload

        now = datetime.now(timezone.utc)
        # %-d (no zero-pad) is a GNU/POSIX extension that raises
        # ValueError on Windows; zero-padded %d works everywhere.
        date_str = now.strftime("%A, %B %d, %Y")
        prompt = f"Current date: {date_str}."
        date_msg: dict[str, str] = {"role": "system", "content": prompt}

        new_messages = [date_msg, *messages]
        return {**egress_payload, "messages": new_messages}

    @staticmethod
    def _inject_pii_system_prompt(
        egress_payload: dict[str, Any],
        pii_policy: PIIPolicy,
    ) -> dict[str, Any]:
        """Prepend a system message explaining PII redaction/tokenization.

        Only modifies ``messages``-based payloads (chat completions).
        Returns a shallow-copied payload with the injected message.
        """
        messages = egress_payload.get("messages")
        if not isinstance(messages, list):
            return egress_payload

        prompt = (
            _PII_TOKENIZE_SYSTEM_PROMPT
            if pii_policy.egress.mode == "tokenize_reversible"
            else _PII_REDACT_SYSTEM_PROMPT
        )

        pii_system_msg: dict[str, str] = {"role": "system", "content": prompt}
        # Insert after any existing leading system messages so we don't
        # displace the user's own system prompt.
        insert_idx = 0
        for i, msg in enumerate(messages):
            if msg.get("role") == "system":
                insert_idx = i + 1
            else:
                break

        new_messages = list(messages)
        new_messages.insert(insert_idx, pii_system_msg)
        return {**egress_payload, "messages": new_messages}

    async def _apply_telemetry_pii(
        self,
        *,
        payload: dict[str, Any],
        pii_policy: PIIPolicy,
        request_id: str,
    ) -> dict[str, Any]:
        """Produce a PII-clean version of *payload* for observability.

        If the telemetry mode is ``metrics_only`` we return a minimal
        stub so that Langfuse still gets token counts but no text.
        """
        assert self.pii_client is not None  # noqa: S101

        if pii_policy.telemetry.mode == "metrics_only":
            # Strip all text content; keep only model + metadata
            return {"model": payload.get("model"), "_pii_mode": "metrics_only"}

        try:
            result = await self.pii_client.sanitize(
                payload=payload,
                policy=pii_policy,
                request_id=request_id,
                mode="redact",  # always redact for telemetry
            )
            return result.sanitized_payload
        except Exception:
            logger.warning(
                "PII telemetry scan failed for %s; falling back to metadata-only",
                request_id,
            )
            return {"model": payload.get("model"), "_pii_mode": "fallback"}

    def _takes_pictures(self, payload: dict[str, Any]) -> Callable[[], Awaitable[bool | None]]:
        """Whether the turn's model takes pictures, for the assembler to ask once the chat has one.

        The alias the request names is the one the turn runs on: routing picks
        among its instances, and ``alias_vision`` answers for all of them.
        """
        model = str(payload.get("model") or "").strip()

        async def lookup() -> bool | None:
            return await self.dao.alias_vision(model) if model else None

        return lookup

    async def _inject_session_context(
        self,
        payload: dict[str, Any],
        auth: AuthContext,
        session_id_str: str | None,
        req: _Prepared | None = None,
        saved: list[uuid.UUID] | None = None,
        notices: list[dict[str, Any]] | None = None,
        *,
        searchable: bool | None = None,
    ) -> tuple[dict[str, Any], str | None, str | None]:
        """Inject session history and memory into the payload.

        Returns ``(updated_payload, resolved_session_id_hex)``
        where the session id is ``None`` when sessions are disabled.
        With *searchable* (the route calls tools), attached files too long to
        include are left for the model to search, on ``req.attachments``; *req*
        also hears what the context left out (``chat_dropped``, the project's
        pictures). *searchable* not given: whether *req* is. The chat's pictures go only
        to a model that takes them; each one left out goes on *notices*, as a
        Faden event for the client.
        """
        if not session_id_str or not self.session_dao:
            return payload, None, None

        import uuid as _uuid  # noqa: PLC0415

        from faden_gateway.services.gateway.context_assembler import ContextAssembler  # noqa: PLC0415

        try:
            sid = _uuid.UUID(session_id_str)
        except ValueError:
            return payload, None, None

        sess = await self.session_dao.get_session(
            session_id=sid, tenant_id=auth.tenant_id, user_id=auth.user_id,
        )
        if not sess:
            return payload, None, None

        # Resolve project if the session belongs to one
        project = None
        if sess.project_id:
            project = await self.session_dao.get_project(
                project_id=sess.project_id,
                tenant_id=auth.tenant_id,
                user_id=auth.user_id,
            )

        # The reply's cap first: its reserve comes off the model's window (0.7.2 K).
        _cap_output(payload)
        model = str(payload.get("model") or "").strip()
        assembler = ContextAssembler(
            dao=self.session_dao,
            max_recent_messages=settings.session_max_recent_messages,
            token_budget=settings.session_token_budget or FALLBACK_BUDGET,
            # The file store, for the chat's attached pictures.
            file_store=getattr(self, "_file_store", None),
            searchable=(req is not None) if searchable is None else searchable,
            vision=self._takes_pictures(payload),
            window=await self.dao.alias_context_length(model) if model else None,
            reply_reserve=_reply_reserve(payload),
            budget_cap=settings.session_token_budget,
            history_cap=settings.session_history_max_tokens,
            factor=req.context_factor if req is not None else 1.0,
            room=req.picture_room if req is not None else None,
        )

        # Current request messages become the "tail" of the assembled context
        current_messages = payload.get("messages", [])

        # ── Dedup: detect retry / reload-retry ──────────────────
        # If the last persisted message already matches the incoming
        # user message, this is a retry.  Skip persistence and drop
        # the duplicate from current_messages so the assembler
        # (which already loads it from history) doesn't double it.
        # A reply that failed or was stopped after that message is
        # replaced: asking again is trying again.
        replaced = False
        if current_messages:
            last_msgs = await self.session_dao.get_recent_messages(
                session_id=sid, limit=2,
            )
            first_cur = current_messages[0]
            cur_content = first_cur.get("content", "")
            if isinstance(cur_content, list):
                cur_content = _parts_text(cur_content)

            def same(message: Any) -> bool:
                return message.role == first_cur.get("role") and message.content == cur_content

            if (
                len(last_msgs) == 2
                and last_msgs[-1].role == "assistant"
                and last_msgs[-1].status in TURNS_RETRYABLE
                and same(last_msgs[-2])
            ):
                await self.session_dao.delete_message(message_id=last_msgs[-1].id)
                last_msgs = last_msgs[:-1]
                replaced = True
            # A message that was blocked or failed is not in the history the
            # model gets: sending it again is a new turn, not a retry.
            if last_msgs and same(last_msgs[-1]) and in_context(last_msgs[-1]):
                current_messages = current_messages[1:]

        assembled = await assembler.assemble(
            session_id=sid,
            tenant_id=auth.tenant_id,
            user_id=auth.user_id,
            current_messages=current_messages,
            project=project,
        )
        summarised = False
        if req is not None and await self._summary_wanted(req, sid, model, assembled):
            summarised = await self._summarise(
                auth, sid=sid, model=model, previous=assembled.summary_used, left_out=assembled.uncovered,
            )
            if summarised:
                # The messages just left out are in the chat's summary now: the context again, with it.
                assembled = await assembler.assemble(
                    session_id=sid,
                    tenant_id=auth.tenant_id,
                    user_id=auth.user_id,
                    current_messages=current_messages,
                    project=project,
                )

        _report_left_out(notices, assembled, payload)
        payload["messages"] = assembled.messages
        if req is not None:
            req.chat_dropped, req.chat_kept_from = assembled.dropped, assembled.kept_from
            req.context_usage = faden_events.context_usage(
                tokens=assembled.total_token_estimate, budget=assembled.budget, window=assembled.window,
                dropped=assembled.dropped, summary=assembled.summary_used is not None, summarised=summarised,
            )
            req.chat_session = sid
            req.project_pictures = [
                a.filename for a in assembled.attachments_used
                if a.session_id is None and a.project_id is not None and a.content_type.startswith("image/")
            ]
            req.attachments = [
                attachment_search.SearchableFile(id=str(a.id), filename=a.filename, text=a.extracted_text or "")
                for a in assembled.searchable
            ]

        # Persist only genuinely new user/system messages
        first_user_text: str | None = None
        for msg in current_messages:
            if msg.get("role") in ("user", "system"):
                content = msg.get("content", "")
                # Handle multimodal content arrays
                content_parts_json = None
                if isinstance(content, list):
                    content_parts_json = content
                    content = _parts_text(content)
                stored = await self.session_dao.append_message(
                    session_id=sid,
                    role=msg["role"],
                    content=content,
                    content_parts_json=content_parts_json,
                )
                if saved is not None and msg["role"] == "user":
                    saved.append(stored.id)
                if msg["role"] == "user" and first_user_text is None:
                    first_user_text = content

        # A session created without a title (the API, the SDK, a script) is
        # named from its first message, as the chat page names the ones it
        # creates; untitled, it stayed "Untitled chat" for good.
        if sess.title is None and first_user_text:
            sess.title = title_from_message(first_user_text)

        # Commit user messages immediately so they survive if the
        # streaming response is interrupted (e.g. page reload).
        if current_messages or replaced:
            await self.session_dao.session.commit()

        return payload, str(sid), (str(sess.project_id) if sess.project_id else None)

    async def _summary_wanted(self, req: _Prepared, sid: uuid.UUID, model: str, assembled: Any) -> bool:
        """Whether this turn writes the chat's summary: messages were just left out that no summary covers, on
        a person's own chat (not an agent's, not the gateway's own request), on a model an administrator
        switched summaries on for (``chat_settings``, off by default), and not soon after one failed."""
        return bool(
            assembled.uncovered and req.internal is None and req.agent is None and model
            and _summary_due(sid) and await chat_settings.summary_on(model)
        )

    async def _summarise(
        self, auth: AuthContext, *, sid: uuid.UUID, model: str, previous: Any, left_out: list[Any],
    ) -> bool:
        """Fold the messages just *left_out* into the chat's summary (``summarizer``; 0.7.2 K, layer 5).

        The chat's own model writes it through the gateway's answer path, as the gateway's own request
        (``internal``): its personal data checked under the chat's settings, on a route that marks what it
        writes, logged as a request of the chat, with no session, skills, knowledge or tools of its own and
        nothing stored as a message. With the provenance module on, the summary is signed as content of the
        kind ``summarised`` (linked to the answer's receipt), or not kept at all. Then it is stored, encrypted,
        with the chat. Anything failing leaves the chat with the line in place of the left-out messages, and
        the next try waits ``SUMMARY_RETRY_SEC``. Returns whether a summary was stored.
        """
        if self.session_dao is None:
            return False
        body: dict[str, Any] = {
            "model": model,
            "messages": summarizer.prompt(previous.summary_text if previous is not None else None, left_out),
            "max_tokens": summarizer.MAX_TOKENS,
            "temperature": 0.2,
        }
        # A model that thinks first would spend the summary's tokens on it: where it can be turned off, it is.
        if "off" in ((await self.dao.alias_reasoning_levels([model])).get(model) or []):
            body["reasoning_effort"] = "none"
        request_id = f"chat-summary-{uuid.uuid4().hex}"
        # What the turn wrote so far is kept, whatever becomes of the summary.
        await self._release_request_connection()
        try:
            answer = await self.route_non_stream(
                auth=auth, endpoint="/v1/chat/completions", payload=body, request_id=request_id,
                session_id=str(sid), internal="chat_summary",
            )
            text = _summary_text(answer.payload) if answer.status_code == 200 else None
            if text is None:
                raise ValueError(f"the model's answer was not a summary (status {answer.status_code})")
            record_id = None
            if self.provenance_client is not None:
                signed = await self.provenance_client.sign_record({
                    "content_sha256": content_hash.text_sha256(text),
                    "media_type": "text/plain",
                    "edit_kind": "summarised",
                    "receipt_id": answer.provenance[0] if answer.provenance else None,
                    "model": model,
                }, agent=None)
                record_id = str(signed["record"]["id"])
            # A savepoint: a summary that cannot be stored takes nothing else of the turn with it (a rollback of
            # the whole session would also expire what the turn has loaded).
            async with self.session_dao.session.begin_nested():
                await self.session_dao.create_summary(
                    session_id=sid, summary_text=text, last_message_id=left_out[-1].id,
                    token_estimate=len(summarizer.as_context(text)) // 4 + 1, model_alias=model,
                    record_id=record_id,
                )
            await self.session_dao.session.commit()
        except Exception as exc:  # the chat goes on without a summary: the line stands for the messages
            _summary_failing(sid)
            logger.warning("Chat %s: no summary was written (%s): %s", sid, request_id, exc)
            return False
        return True

    # ── Skills helpers ───────────────────────────────────────────────────────

    async def _resolve_skills(
        self,
        question: str,
        auth: AuthContext,
        session_id: str | None = None,
        requested: list[str] | None = None,
        *,
        file_types: list[str] | None = None,
        inline_files_chars: int = 0,
        agent: AgentRequest | None = None,
    ) -> list[ResolvedSkill]:
        """The skills that apply to *question*, for ``_prepare`` to put in.

        Resolved while the session loads, so the session id is the one the
        request named; the skills service does not use it to resolve. It
        resolves among the skills the user can see, which takes their groups:
        a skill shared with a group reaches its members.

        A request of an *agent* names it (its id) and its version: a skill assigned to the agent (target
        ``assistant``) comes in on that agent only. Without it no such assignment ever matched (sdk/51 F01, C-1).
        """
        if not self.skills_client:
            return []
        groups: tuple[str, ...] = ()
        if self.group_memberships is not None:
            groups = await self.group_memberships.resolve(auth.user_id) or ()
        result = await self.skills_client.resolve_skills(
            tenant_id=auth.tenant_id,
            user_id=auth.user_id,
            group_ids=groups,
            requested=requested,
            assistant_id=agent.id if agent is not None else None,
            assistant_version=agent.agent.version if agent is not None else None,
            session_id=session_id,
            user_query=question or None,
            file_types=file_types,
            inline_files_chars=inline_files_chars,
        )
        return result.skills

    async def _chat_file_types(self, auth: AuthContext, session_id: str | None) -> list[str]:
        """The types of the files a chat has ("pdf", "xlsx"), for skill triggers.

        The gateway never said which files a chat had, so a skill set to come
        in on a file type never did.
        """
        if not session_id or self.session_dao is None:
            return []
        try:
            sid = uuid.UUID(session_id)
        except ValueError:
            return []
        try:
            names = await self.session_dao.attachment_names(
                session_id=sid, tenant_id=auth.tenant_id, user_id=auth.user_id,
            )
        except Exception:  # a missing trigger must not fail the chat
            logger.warning("Reading the chat's file types failed", exc_info=True)
            return []
        return _file_types(names)

    def _apply_skill_tool_constraints(
        self,
        payload: dict[str, Any],
        skills: list[ResolvedSkill],
    ) -> dict[str, Any]:
        """Filter the tools array based on skill constraints.

        If any resolved skill specifies ``forbidden_tools``, those tools
        are removed.  If any skill specifies ``allowed_tools``, only the
        union of allowed tools across all skills is kept.
        """
        if not skills:
            return payload

        tools = payload.get("tools")
        if not tools:
            return payload
        if not any(skill.forbidden_tools or skill.allowed_tools for skill in skills):
            return payload
        filtered = [tool for tool in tools if _skills_allow(skills, tool.get("function", {}).get("name", ""))]
        return {**payload, "tools": filtered}

    async def _record_skills_usage(
        self,
        skills: list[ResolvedSkill],
        auth: AuthContext,
        session_id: str | None = None,
    ) -> None:
        """Fire-and-forget usage telemetry for resolved skills."""
        if not self.skills_client or not skills:
            return
        for skill in skills:
            await self.skills_client.record_usage(
                tenant_id=auth.tenant_id,
                skill_id=skill.skill_id,
                version=skill.version,
                session_id=session_id,
                user_id=auth.user_id,
                matched_by=skill.matched_by,
            )

    # ── MCP tool helpers ─────────────────────────────────────────────────────

    async def _chat_tools(
        self,
        mcp_tools: list[dict[str, Any]],
        auth: AuthContext,
        session_id: str | None,
        skills: list[ResolvedSkill],
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """The MCP tools a chat may use, and those it has switched on.

        The model was given every tool in the tenant, whatever the chat had
        switched off or its execution mode allowed: 48 GitHub tools, ~14.7k
        prompt tokens a turn, with one of them left on (release VM,
        2026-09-25). Now it is given the ones switched on -- none, until the
        user or get_available_tools switches one on -- and can find the others.
        A request without a chat session has none on.
        """
        sid = _uuid_or_none(session_id)
        if sid is None:
            usable, on = {t.get("qualified_name") for t in mcp_tools}, set()
        else:
            usable, on = await ToolAvailabilityService(dao=self.dao).chat_mcp_tools(
                session_id=sid, tenant_id=auth.tenant_id, mcp_catalog=mcp_tools,
            )
        findable = [
            t for t in mcp_tools
            if t.get("qualified_name") in usable and _skills_allow(skills, t.get("qualified_name", ""))
        ]
        return findable, on & {t.get("qualified_name") for t in findable}

    @staticmethod
    def _merge_mcp_tools(
        payload: dict[str, Any],
        mcp_tools: list[dict[str, Any]],
        tenant_id: str,
    ) -> dict[str, Any]:
        """Merge MCP tools into the outgoing payload's ``tools`` array."""
        existing = list(payload.get("tools") or [])
        existing.extend(
            t["openai_tool"] if "openai_tool" in t else t for t in mcp_tools
        )
        payload = {**payload, "tools": existing}
        # Ensure tool_choice allows the model to call tools
        if "tool_choice" not in payload:
            payload["tool_choice"] = "auto"
        logger.info(
            "MCP tool injection: %d tool(s) merged for tenant %s: %s",
            len(mcp_tools),
            tenant_id,
            [
                (t.get("openai_tool", t).get("function", {}).get("name", "?") if isinstance(t, dict) else "?")
                for t in mcp_tools
            ],
        )
        return payload

    # ── Tools the gateway runs ───────────────────────────────────────────────

    @staticmethod
    def _offers_system_tools(candidate: Any, payload: dict[str, Any]) -> bool:
        """Whether the model gets the system tools.

        When its route answers with tool calls and the client has not ruled
        tools out.
        """
        return payload.get("tool_choice") != "none" and knowledge.calls_tools(candidate)

    def _run_system_tool(
        self, req: _Prepared, name: str, arguments: dict[str, Any], *, routed: bool,
    ) -> tuple[str, bool] | None:
        """A system tool's answer, or the answer to a call of a tool not offered.

        ``None`` for a tool to run elsewhere. The model need not find a tool
        before it calls it: an MCP tool the chat may use is switched on and
        run, and a name no tool has is searched for, as get_available_tools
        would -- the 0.5B model on the dev stack invented "add_numbers" and
        gave up when told there was no such tool, but never searched.
        """
        if _agent_refuses(req, name):
            # Not offered, and not run when named anyway: the agent's limit holds where a tool runs.
            return json.dumps({
                "error": f"The tool {name} is not available to this agent. Do not call it again; "
                "use only the tools you were given.",
            }), True
        if name in knowledge.NAMES and req.knowledge_to_search is False:
            # Not offered, as there is nothing to search: a model that calls it anyway hears so, no error.
            return knowledge.NOTHING_TO_SEARCH, False
        can_find = req.system_tools and bool(req.mcp_findable)
        if name == system_tools.FIND and req.system_tools:
            return self._find_tools(req, arguments)
        if name == system_tools.TIME and req.system_tools:
            return system_tools.current_time(arguments)
        if name.startswith(MCP_TOOL_PREFIX):
            if name in req.mcp_picked:  # offered for the question, and used: kept on
                req.mcp_picked.discard(name)
                req.mcp_found.append(name)
            if name in req.mcp_on:
                return None
            if can_find and any(t.get("qualified_name") == name for t in req.mcp_findable):
                self._switch_on(req, [name])
                return None
        elif (
            (name in knowledge.NAMES and req.knowledge)
            or (name == attachment_search.NAME and req.attachments)
            or (name == chat_search.NAME and req.chat_search)
            or (name == skill_files.NAME and req.skill_files)
            or (routed and name.startswith(("client.", "server.")))
        ):
            return None
        # By the tool's part of an MCP name: its server's matches all of its tools.
        query = name.split(".", 2)[-1] if name.startswith(MCP_TOOL_PREFIX) else name
        found = system_tools.find(req.mcp_findable, {"query": query}) if can_find else []
        self._switch_on(req, [t.get("qualified_name", "") for t in found])
        return system_tools.unknown_tool(name, found, can_find=can_find), True

    @staticmethod
    def _find_tools(req: _Prepared, arguments: dict[str, Any]) -> tuple[str, bool]:
        """Run get_available_tools: the tools it finds are switched on."""
        try:
            found = system_tools.find(req.mcp_findable, arguments)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}), True
        GatewayService._switch_on(req, [tool.get("qualified_name", "") for tool in found])
        return system_tools.found_answer(str(arguments.get("query") or ""), found, req.mcp_findable), False

    @staticmethod
    def _switch_on(req: _Prepared, names: list[str]) -> None:
        """Switch MCP tools on: offered from the next round, and kept on in the chat."""
        for name in names:
            if name not in req.mcp_on:
                req.mcp_on.add(name)
                req.mcp_found.append(name)
                req.mcp_changed = True

    async def _keep_found(self, req: _Prepared) -> None:
        """Keep the tools switched on this round with the chat, as if the user had.

        Its tool panel shows them on, and the tool router, which reads the
        chat's switches, runs them.
        """
        if not req.mcp_found:
            return
        found, req.mcp_found = req.mcp_found, []
        sid = _uuid_or_none(req.session_id)
        if sid is not None:
            await self.dao.upsert_session_tool_overrides(
                sid, [(name, True) for name in found], updated_by="model",
            )
            await self._release_request_connection()

    async def _offering_found(self, req: _Prepared, payload: dict[str, Any]) -> dict[str, Any]:
        """*payload* offering the tools switched on this round, kept with the chat."""
        await self._keep_found(req)
        if not req.mcp_changed:
            return payload
        req.mcp_changed = False
        return _with_mcp_tools(payload, _switched_on(req))

    def _knowledge_on(self, payload: dict[str, Any]) -> bool:
        """Whether a request may get the knowledge tools at all: RAG Lite is on, the client allows tools."""
        return (
            self.rag_lite_client is not None
            and settings.rag_lite_enabled
            and not settings.rag_enabled
            and payload.get("tool_choice") != "none"
        )

    async def _knowledge_to_search(
        self, req: _Prepared, auth: AuthContext, payload: dict[str, Any], candidates: list[Any],
    ) -> bool | None:
        """Whether the caller has anything to search (knowledge.py); ``None``: the tools cannot be offered.

        Not asked when no route the request may take calls tools, or the agent's limit rules the search out.
        """
        if (
            not self._knowledge_on(payload)
            or not any(knowledge.calls_tools(c) for c in candidates)
            or _agent_refuses(req, knowledge.SEARCH)
        ):
            return None
        assert self.rag_lite_client is not None  # noqa: S101
        return await knowledge.has_something_to_search(self.rag_lite_client, auth)

    def _offers_knowledge(self, req: _Prepared, candidate: Any, payload: dict[str, Any]) -> bool:
        """Whether the model gets the knowledge tools.

        When RAG Lite is on, the client has not ruled tools out, the route's
        model answers with tool calls -- vLLM refuses a request that offers
        tools otherwise -- and the caller has something to search.
        """
        return (
            self._knowledge_on(payload)
            and knowledge.calls_tools(candidate)
            and req.knowledge_to_search is True
        )

    def _router_session(self, session_id: str | None) -> uuid.UUID | None:
        """The session the tool router runs tools for, when it is in use."""
        if self.tool_router is None or not session_id:
            return None
        try:
            return uuid.UUID(session_id)
        except ValueError:
            return None

    async def _tool_loop(
        self, req: _Prepared, result: UpstreamResult, *, auth: AuthContext, request_id: str,
    ) -> UpstreamResult:
        """Run the gateway's tools until the model answers (a whole answer).

        Each round the model asks for tools, the gateway runs them and asks
        again, at most ``mcp_tool_loop_max_iterations`` times. A round that
        asks for a tool the gateway cannot run -- one the client defined --
        goes back to the client as it is.

        The answer's ``usage`` is that of every round, as a streamed answer's is: each round was
        processed, and the last alone under-counted what the request used.
        """
        payload = req.egress_payload
        assert payload is not None  # noqa: S101
        used: dict[str, Any] = {}
        for iteration in range(settings.mcp_tool_loop_max_iterations):
            choices = (result.payload or {}).get("choices") or []
            message = choices[0].get("message") if choices else None
            if not message or not message.get("tool_calls"):
                break
            if gov.output_window(req.checks) and _choice_text(choices[0]):
                # The text the model writes beside its calls is answer text too: checked before a call
                # runs or the round reaches the client in its event. Refused, the round is the answer,
                # emptied (ASVS 5.0 V2.2.1).
                # Read as the client would get it: with the values tokenize mode took out put back.
                restored = restore_payload(result.payload, req.token_mapping, req.client_tools)
                checked = await self._check_whole_answer(req, restored, auth=auth, request_id=request_id)
                if req.blocked_output:
                    result = UpstreamResult(
                        status_code=result.status_code, payload=checked, headers=dict(result.headers),
                    )
                    break
            # Each call its own id before anything is keyed by it (tool_stream.assign_ids); changed in place,
            # so a round handed to the client carries the same ids.
            req.assigned_call_ids |= assign_ids(message["tool_calls"])
            await self._read_tool_policy(req, auth)
            answers = await self._run_tool_calls(
                req, message["tool_calls"], iteration=iteration, auth=auth, request_id=request_id,
            )
            if answers is None:
                break
            req.tool_iterations = iteration + 1
            turn = _assistant_turn(message.get("content"), message["tool_calls"])
            req.tool_exchange.extend([turn, *answers])
            if req.faden_events:
                done = message["tool_calls"]
                starts = [
                    faden_events.tool_start(c, _tool_definition_name(c), index=_call_index(req, done, c))
                    for c in done
                ]
                req.faden_whole.extend([*starts, *self._take_faden_events(req, [turn, *answers])])
            payload = {**payload, "messages": [*payload["messages"], turn, *answers]}
            payload = await self._offering_found(req, payload)
            _add_usage(used, (result.payload or {}).get("usage"))
            result = await self._complete(req, payload)
        if used and isinstance(result.payload, dict):
            _add_usage(used, result.payload.get("usage"))
            result = UpstreamResult(
                status_code=result.status_code,
                payload={**result.payload, "usage": used},
                headers=result.headers,
            )
        req.later_rounds.clear()  # the answer carries them from here
        return result

    async def _stream_tool_rounds(
        self, req: _Prepared, *, auth: AuthContext, request_id: str,
    ) -> AsyncIterator[bytes]:
        """A streamed answer, with the gateway's tools run between rounds.

        The answer's text reaches the client as it comes, with PII tokens put
        back. A round that ends in tool calls the gateway runs is not shown:
        they are run, and the next round streams on. Calls the client defined
        go to the client, as a streamed answer's tool calls do.
        """
        payload = req.egress_payload
        assert payload is not None and req.decision is not None  # noqa: S101
        usage: dict[str, Any] = {}
        head: dict[str, Any] = {}
        for iteration in range(settings.mcp_tool_loop_max_iterations + 1):
            # The first round sits under the request, a later one under the tool loop (as _complete's).
            call = req.steps.start(
                "model.call", parent=req.tools_step or STEP_ROOT,
                attrs={"round": iteration + 1} if iteration else None,
            )
            if not iteration:
                req.model_step = call
            tokens_before = usage.get("total_tokens") or 0
            raw = await self.adapter.completion(
                **_candidate_adapter_kwargs(req.decision.candidate), payload=req.tool_names.out(payload),
                stream=True, first_token_timeout_sec=_first_token_wait(req.decision.candidate),
                cache_salt=req.cache_salt,
            )
            raw = self._pictures_marked(
                req, raw, model_alias=str(payload.get("model") or ""), request_id=request_id,
            )
            calls = ToolCalls()
            said: list[str] = []
            ended: dict[str, Any] = {"finish": None, "failed": False}

            async def answer(raw: Any = raw, calls: ToolCalls = calls, said: list[str] = said,
                             ended: dict[str, Any] = ended) -> AsyncIterator[bytes]:
                async for event in sse_events(raw):  # type: ignore[arg-type]
                    if event == DONE:
                        continue
                    assert isinstance(event, dict)  # noqa: S101
                    if "error" in event and not event.get("choices"):
                        ended["failed"] = True
                        yield sse(event)
                        continue
                    own = {k: event[k] for k in ("id", "object", "created", "model") if k in event}
                    head.update(own)
                    _add_usage(usage, event.get("usage"))
                    for choice in event.get("choices") or []:
                        delta = choice.get("delta") or {}
                        if delta.get("tool_calls"):
                            calls.add(delta["tool_calls"])
                        if choice.get("finish_reason"):
                            ended["finish"] = choice["finish_reason"]
                        # The model's thinking reaches the client as it comes, as on
                        # a stream without tools: a reasoning model answered after
                        # 1-14 s of nothing in the chat (OpenRouter, 2026-09-27).
                        # It is not part of the turn sent back with the tools' answers.
                        thinking = reasoning_of(delta)
                        if thinking:
                            yield sse({**own, "choices": [{
                                "index": choice.get("index", 0),
                                "delta": {"reasoning_content": thinking},
                                "finish_reason": None,
                            }]})
                        if delta.get("content"):
                            said.append(delta["content"])
                            yield sse({**own, "choices": [{
                                "index": choice.get("index", 0),
                                "delta": {"content": delta["content"]},
                                "finish_reason": None,
                            }]})

            said_out = restore_sse(answer(), req.token_mapping)
            async for chunk in answer_variety.strip_sse(said_out) if req.answer_varied else said_out:
                yield chunk
            round_tokens = (usage.get("total_tokens") or 0) - tokens_before
            req.steps.end(
                call, "error" if ended["failed"] else "ok", attrs={"tokens": round_tokens or None},
                reason="upstream_error" if ended["failed"] else None,
            )
            # The round's calls are whole: from here on they carry the gateway's names (tool_names.py), and
            # each its own id (tool_stream.assign_ids), so no two share a verdict.
            req.tool_names.calls_back(calls.calls())
            req.assigned_call_ids |= calls.assign_ids()
            if ended["failed"]:
                yield sse(DONE)
                return

            if calls and iteration < settings.mcp_tool_loop_max_iterations:
                if req.faden_events and not any(
                    _tool_definition_name(c) in req.client_tools for c in calls.calls()
                ):
                    for call in calls.calls():
                        start = faden_events.tool_start(
                            call, _tool_definition_name(call), index=_call_index(req, calls.calls(), call),
                        )
                        yield faden_events.sse_event(start)
                screened: dict[str, tuple[str, gov.Verdict]] = {}
                answered: dict[str, bool] = {}
                changed: frozenset[str] = frozenset()
                if not any(_tool_name(c) in req.client_tools for c in calls.calls()):
                    await self._read_tool_policy(req, auth)
                    screened = await self._screen_calls(req, calls.calls(), auth=auth, request_id=request_id)
                    aside = False
                    async for asking in self._ask_approvals(
                        req, calls.calls(), screened, answered, auth=auth, request_id=request_id,
                    ):
                        if not aside:
                            # A person decides now, for up to governance_approval_timeout_s a question: the
                            # model is not in use meanwhile, so its slot goes to other requests (lease.py).
                            aside = await self._set_slot_aside(req)
                        yield asking
                    if aside:
                        person = person_of(auth.tenant_id, auth.user_id)
                        async for waiting in self._take_slot_back(req, person):
                            yield waiting
                    if answered:
                        changed = await self._recheck_after_wait(
                            req, calls.calls(), screened, answered, auth=auth, request_id=request_id,
                        )
                answers = await self._run_tool_calls(
                    req, calls.calls(), iteration=iteration, auth=auth, request_id=request_id,
                    screened=screened, answered=answered, changed=changed,
                )
                # The tool router reads the session's policy; the next round is
                # another model call.
                await self._release_request_connection()
                if answers is not None:
                    req.tool_iterations = iteration + 1
                    turn = _assistant_turn("".join(said) or None, calls.calls())
                    req.tool_exchange.extend([turn, *answers])
                    for event in self._take_faden_events(req, [turn, *answers]):
                        yield faden_events.sse_event(event)
                    payload = {**payload, "messages": [*payload["messages"], turn, *answers]}
                    payload = await self._offering_found(req, payload)
                    continue
            if calls:
                # Tools the client defined: its to run, as in any streamed answer -- after what it must hear
                # about them (a refusal, or the user's approval first), on the policy as it is now.
                async for out in self._hand_round(
                    req, calls.calls(), head, ended, iteration=iteration, auth=auth, request_id=request_id,
                ):
                    yield out
            req.finish_reason = ended["finish"] or ("tool_calls" if calls else "stop")
            last: dict[str, Any] = {
                **head, "choices": [{"index": 0, "delta": {}, "finish_reason": req.finish_reason}],
            }
            if usage:
                last["usage"] = usage
            yield sse(last)
            yield sse(DONE)
            return

    async def _hand_round(
        self, req: _Prepared, handed: list[dict[str, Any]], head: dict[str, Any], ended: dict[str, Any], *,
        iteration: int, auth: AuthContext, request_id: str,
    ) -> AsyncIterator[bytes]:
        """A streamed round's calls of the client's own tools, after what the client must hear about them.

        A client that reads no events gets only the calls it may run unasked (:meth:`_withheld_calls`); a
        round left with no call ends as ``stop``.
        """
        if iteration:
            await self._read_tool_policy(req, auth)
        for notice in await self._client_call_events(req, handed, auth=auth, request_id=request_id):
            yield faden_events.sse_event(notice)
        kept = await self._kept_calls(req, handed, auth=auth, request_id=request_id)
        if not kept:
            if ended["finish"] in {None, "tool_calls"}:
                ended["finish"] = "stop"  # "length" stays
            return
        deltas = [
            {"index": i, "id": c["id"], "type": "function", "function": c["function"]}
            for i, c in enumerate(kept)
        ]
        yield sse({**head, "choices": [{
            "index": 0,
            "delta": {"tool_calls": restore_tool_calls(deltas, req.token_mapping, req.client_tools)},
            "finish_reason": None,
        }]})

    def _take_faden_events(
        self, req: _Prepared, round_messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """The events of a finished gateway round: tool ends, citations, the round itself."""
        if not req.faden_events:
            return []
        events, req.faden_pending = req.faden_pending, []
        events.append(faden_events.gateway_round(_replayable(round_messages, req.token_mapping)))
        return events

    async def _whole_chat(self, req: _Prepared) -> Any:
        """A whole chat answer: as sent, or ``n`` answers asked for one by one and joined (answer_variety).

        A split request's answers are asked for at once, so they take as long as one; the first that fails
        is the answer. With pictures they are asked for in turn: each call sends them all, and the model server
        would open every copy at the same time (picture_check.py).
        """
        assert req.decision is not None and req.egress_payload is not None  # noqa: S101
        candidate = req.decision.candidate
        if req.split_choices is None or req.unvaried_payload is None:
            return await self.adapter.completion(
                **_candidate_adapter_kwargs(candidate), payload=req.tool_names.out(req.egress_payload),
                stream=False, cache_salt=req.cache_salt,
            )
        from faden_gateway.services.gateway.llm_adapter import CompletionResult  # noqa: PLC0415

        unvaried = req.unvaried_payload

        async def answer(index: int) -> Any:
            # Each call its own kwargs: the adapter takes the headers out of the extra parameters it is given.
            return await self.adapter.completion(
                **_candidate_adapter_kwargs(candidate),
                payload=req.tool_names.out(answer_variety.one_of(unvaried, candidate, index)), stream=False,
                cache_salt=req.cache_salt,
            )

        def failed(result: Any) -> bool:
            return result.status_code >= 400 or not isinstance(result.payload, dict)

        if picture_check.has_pictures(unvaried):
            results = []
            for index in range(req.split_choices):
                results.append(await answer(index))
                if failed(results[-1]):
                    return results[-1]
        else:
            results = await asyncio.gather(*(answer(index) for index in range(req.split_choices)))
        failure = next((r for r in results if failed(r)), None)
        if failure is not None:
            return failure
        return CompletionResult(status_code=200, payload=answer_variety.merged([r.payload for r in results]))

    async def _complete(self, req: _Prepared, payload: dict[str, Any]) -> UpstreamResult:
        """One whole model call; an error from upstream is raised, not answered."""
        from faden_gateway.services.gateway.llm_adapter import CompletionResult  # noqa: PLC0415

        assert req.decision is not None  # noqa: S101
        # A later round: under the tool loop, after the tools of the round before.
        call = req.steps.start(
            "model.call", parent=req.tools_step or STEP_ROOT, attrs={"round": req.tool_iterations + 1},
        )
        req.later_rounds.append((payload, None))
        adapter_result = await self.adapter.completion(
            **_candidate_adapter_kwargs(req.decision.candidate), payload=req.tool_names.out(payload),
            stream=False, cache_salt=req.cache_salt,
        )
        assert isinstance(adapter_result, CompletionResult)  # noqa: S101
        req.later_rounds[-1] = (payload, adapter_result.payload)
        req.tool_names.answer_back(adapter_result.payload)
        req.steps.end(
            call, "error" if adapter_result.status_code >= 400 else "ok",
            attrs={"status_code": adapter_result.status_code,
                   "tokens": usage_from_payload(adapter_result.payload).total_tokens},
            reason="upstream_error" if adapter_result.status_code >= 400 else None,
        )
        if adapter_result.status_code >= 400:
            error = (adapter_result.payload or {}).get("error", {})
            raise GatewayError(
                status_code=adapter_result.status_code,
                message=error.get("message") or f"Upstream error {adapter_result.status_code}",
                error_type=error.get("type", "upstream_error"),
                code=error.get("code"),
            )
        return UpstreamResult(
            status_code=adapter_result.status_code, payload=adapter_result.payload, headers={},
        )

    async def _run_tool_calls(
        self,
        req: _Prepared,
        calls: list[dict[str, Any]],
        *,
        iteration: int,
        auth: AuthContext,
        request_id: str,
        screened: dict[str, tuple[str, gov.Verdict]] | None = None,
        answered: dict[str, bool] | None = None,
        changed: frozenset[str] = frozenset(),
    ) -> list[dict[str, Any]] | None:
        """Run *calls*; the tool messages that answer them, PII-scanned.

        A call a check refuses is not run: the model is told why (*screened*,
        from :meth:`_screen_calls`; *answered*, what the user said about calls
        that needed approval; *changed*, the calls the policy turned against
        while the user was asked).

        ``None`` when any of them is not the gateway's to run (a tool the
        client defined): the model's message then goes to the client as it
        is, rather than half-answered.
        """
        router_session = self._router_session(req.session_id)

        # The client runs the tools it defined. The gateway answers any other
        # call, one to a tool nobody offered too: a small model invents names
        # ("add_numbers"), and the call went to a chat page that runs no
        # tools, which showed an empty reply (dev stack, 2026-09-26).
        names = [_tool_name(call) for call in calls]
        if any(name in req.client_tools for name in names):
            return None
        names = [_mcp_name(req, name) for name in names]
        if req.tools_step is None:
            # The gateway's first round of tools: the loop's step, ended with its counts (_close_tools).
            req.tools_step = req.steps.start("tools.loop")
        if screened is None:
            screened = await self._screen_calls(req, calls, auth=auth, request_id=request_id)
        answered = answered or {}

        async def run(call: dict[str, Any], name: str) -> tuple[dict[str, Any], dict[str, Any]]:
            arguments = _mcp_arguments(req, name, _tool_arguments(call))
            started = time.perf_counter()
            # The tool's name only, as llm_tool_call_log keeps it: never its arguments or its answer.
            step = req.steps.start(
                "tool.call", parent=req.tools_step or STEP_ROOT, label=name, attrs={"round": iteration + 1},
            )
            row: dict[str, Any] = {"iteration": iteration, "tool_name": name, "mcp_server": None}
            objection = screened.get(call.get("id", ""))
            answer = answered.get(call.get("id", ""))
            moved = call.get("id", "") in changed
            if objection is not None and (objection[1].blocked or answer is not True or moved):
                content = await self._refused(
                    req, call, name, objection[1], answer, changed=moved, auth=auth, request_id=request_id,
                    index=_call_index(req, calls, call),
                )
                is_error = True
                row["denied"] = True
            elif (own := self._run_system_tool(req, name, arguments, routed=router_session is not None)) is not None:
                content, is_error = own
            elif name in knowledge.NAMES:
                # Searched inside Fadenstack, like the session store: with the
                # values tokenize mode took out, or it would look for
                # "[PERSON_1]". A tool elsewhere (MCP) gets the tokens.
                if req.token_mapping:
                    arguments = _restored(arguments, req.token_mapping)
                assert self.rag_lite_client is not None  # noqa: S101
                tools = knowledge.KnowledgeTools(self.rag_lite_client, token=knowledge.reader_token(auth))
                ran = await tools.run(name, arguments)
                content, is_error = ran.content, ran.is_error
            elif name == attachment_search.NAME:
                # The session's own files, searched in memory, with the values
                # tokenize mode took out -- as the knowledge tools are.
                if req.token_mapping:
                    arguments = _restored(arguments, req.token_mapping)
                content, is_error = attachment_search.AttachmentSearch(req.attachments).run(arguments)
            elif name == chat_search.NAME:
                # The chat's own messages left out of its context, as the attachments are searched.
                if req.token_mapping:
                    arguments = _restored(arguments, req.token_mapping)
                content, is_error = await self._search_chat(req, arguments)
            elif name == skill_files.NAME:
                # A file of a skill resolved for this request, and no other.
                assert self.skills_client is not None  # noqa: S101
                reader = skill_files.SkillFiles(self.skills_client, req.skills, tenant_id=auth.tenant_id)
                content, is_error = await reader.run(arguments)
            elif router_session is not None:
                assert self.tool_router is not None  # noqa: S101
                await self._keep_found(req)  # the router reads the chat's switches
                routed = await self.tool_router.route(
                    tool_id=name, arguments=arguments, call_id=call.get("id", ""),
                    session_id=router_session, tenant_id=auth.tenant_id, request_id=request_id,
                    user_id=auth.user_id,
                    # The user approved it here: the device does not ask again.
                    approved=answer is True,
                )
                content, is_error = routed.content, routed.is_error
                row.update(mcp_server=_mcp_server(name), realm=routed.realm, executor=routed.executor)
            else:
                assert self.mcp_client is not None  # noqa: S101
                try:
                    called = await self.mcp_client.call_tool(
                        qualified_name=name, arguments=arguments, tenant_id=auth.tenant_id,
                        request_id=request_id,
                        pii_mode_override=self._mcp_pii_mode_override(req.pii_policy, req.decision),
                    )
                    content, is_error = called.content, called.is_error
                except Exception as exc:  # noqa: BLE001 - the model is told
                    content, is_error = f"Tool call failed: {exc}", True
                row["mcp_server"] = _mcp_server(name)
            # Half a character in a tool's text could be neither logged, stored with the chat nor sent on.
            content = whole_characters(content)
            row.update(
                latency_ms=int((time.perf_counter() - started) * 1000),
                is_error=is_error,
                error_kind=tool_error_kind(content) if is_error else None,
                error_message=content[:500] if is_error else None,
            )
            req.steps.end(
                step, "error" if is_error else "ok", attrs={"server": row.get("mcp_server")},
                reason=("denied" if row.get("denied") else row["error_kind"]) if is_error else None,
            )
            if req.faden_events:
                req.faden_pending.append(faden_events.tool_end(call, row))
                cited = None if is_error else faden_events.citations(name, content)
                if cited is not None:
                    req.faden_pending.append(cited)
            content = _or_no_result(content)
            return row, {"role": "tool", "tool_call_id": call.get("id", ""), "content": content}

        # Calls the model makes together are independent -- it asked for them
        # before seeing any result -- so they run together: two searches take
        # as long as the slower one, not both. The tool router's run one at a
        # time, as they always have: some of them run on the user's machine.
        pairs = list(zip(calls, names, strict=True))
        if router_session is None:
            done = await _together(*(run(call, name) for call, name in pairs))
        else:
            done = [await run(call, name) for call, name in pairs]
        answers: list[dict[str, Any]] = []
        for row, answer in done:
            req.tool_calls.append(row)
            answers.append(answer)
        scanned = await self._scan_tool_results(req, answers)
        await self._note_results(req, done, scanned)
        return scanned

    async def _note_results(
        self, req: _Prepared, done: list[tuple[dict[str, Any], dict[str, Any]]], scanned: list[dict[str, Any]],
    ) -> None:
        """The outcome and the start of each result whose grant records results (L-60), as the model gets it.

        After the PII scan, so what is kept is what left the gateway; a failed call keeps its error.
        """
        if not req.grant_results:
            return
        # How much of a result is kept is the installation's setting (``approvals.result_summary_chars``).
        chars = (await approval_settings.current(self.dao.session.bind)).result_summary_chars
        for (row, _), answer in zip(done, scanned, strict=True):
            record_id = req.grant_results.get(str(answer.get("tool_call_id") or ""))
            if record_id is not None:
                await grants.note_result(
                    self.dao.session.bind, record_id, error=bool(row.get("is_error")), text=answer.get("content"),
                    chars=chars,
                )

    async def _scan_tool_results(self, req: _Prepared, answers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Tool results pass through PII like the rest of what leaves.

        In tokenize mode they continue the request's mapping, so a name in a
        search result is the token the question already used for it.
        """
        if (
            req.decision is None
            or req.pii_policy is None
            or not _needs_scan(req.pii_policy, req.decision.candidate)
        ):
            return answers
        if self.pii_client is None:
            if not req.pii_policy_saved:
                _note_default_policy_unenforced()
                return answers
            # A saved policy and no PII module: the same as a service that fails.
            if req.pii_policy.egress.fail_action == "allow":
                logger.warning("PII module is off; fail_action=allow, sending tool results as they are")
                return answers
            raise GatewayError(
                status_code=502,
                message=_PII_MODULE_OFF_MESSAGE,
                error_type="server_error",
                code="pii_service_unavailable",
            )
        # Each text of each answer is scanned apart -- every passage of a
        # search, its query, its sources -- so the PII service's cache, which
        # keeps one analysis per text, knows a passage the next search returns
        # again. Scanned as one JSON blob per answer, every search was analysed
        # afresh: 400-900 ms a round for five passages.
        units: list[str] = []
        rebuilds: list[tuple[int, int, Callable[[list[str]], str]]] = []
        for answer in answers:
            parts, rebuild = _scan_units(str(answer.get("content") or ""))
            rebuilds.append((len(units), len(parts), rebuild))
            units.extend(parts)
        try:
            scanned = await self.pii_client.sanitize(
                payload={"messages": [{"role": "tool", "content": unit} for unit in units]},
                policy=req.pii_policy,
                mode=req.pii_policy.egress.mode,
                token_mapping=req.token_mapping,
                request_id=getattr(req, "request_id", None),
                cache_scope=getattr(req, "pii_scope", ""),
            )
        except Exception as exc:
            if req.pii_policy.egress.fail_action == "allow":
                logger.warning("PII scan of tool results failed; fail_action=allow, sending them as they are")
                return answers
            raise _pii_blocked(
                exc, "PII service unavailable: tool results were not sent to the model.",
            ) from None
        if scanned.token_mapping:
            req.token_mapping = scanned.token_mapping
        texts = [str(m.get("content") or "") for m in scanned.sanitized_payload.get("messages") or []]
        if len(texts) != len(units):
            raise GatewayError(
                status_code=502,
                message="PII scan of tool results came back incomplete: they were not sent to the model.",
                error_type="server_error",
                code="pii_scan_incomplete",
            )
        return [
            {**answer, "content": rebuild(texts[start:start + count])}
            for answer, (start, count, rebuild) in zip(answers, rebuilds, strict=True)
        ]

    async def _persist_assistant_response(
        self,
        *,
        session_id_str: str | None,
        response_payload: dict[str, Any],
        model_alias: str | None = None,
        provider_instance_id: str | None = None,
        trace_id: str | None = None,
        tool_exchange: list[dict[str, Any]] | None = None,
        blocked: tuple[uuid.UUID | None, str | None] | None = None,
        receipt_id: str | None = None,
    ) -> None:
        """Store the assistant's response message in the session, with its text's receipt when it has one.

        A refused answer is stored as a notice: no text, its decision and HMAC.
        """
        if not session_id_str or not self.session_dao:
            return
        if blocked is not None:
            await self.session_dao.append_message(
                session_id=uuid.UUID(session_id_str), role="assistant", content="",
                model_alias=model_alias, status=TurnStatus.BLOCKED_OUTPUT.value,
                decision_id=blocked[0], content_hmac=blocked[1],
            )
            return

        import uuid as _uuid  # noqa: PLC0415

        try:
            sid = _uuid.UUID(session_id_str)
        except ValueError:
            return

        choices = response_payload.get("choices", [])
        if not choices:
            return

        msg_data = choices[0].get("message", {})
        content = msg_data.get("content", "")
        if not content:
            return

        # Handle multimodal assistant responses
        content_parts_json = None
        if isinstance(content, list):
            content_parts_json = content
            content = _parts_text(content)

        usage = response_payload.get("usage", {})
        tokens = usage.get("completion_tokens")

        await self.session_dao.append_message(
            session_id=sid,
            role="assistant",
            content=content,
            content_parts_json=content_parts_json,
            model_alias=model_alias,
            provider_instance_id=(
                _uuid.UUID(provider_instance_id) if provider_instance_id else None
            ),
            token_estimate=tokens,
            trace_id=trace_id,
            tool_call_json=_exchange_record(tool_exchange),
            receipt_id=receipt_id,
        )

    async def _finish_stream(
        self,
        req: _Prepared,
        *,
        auth: AuthContext,
        request_id: str,
        endpoint: str,
        model_alias: str,
        session_id: str | None,
        started: float,
        stats: Any,
        content: str,
        status_code: int,
        error_code: str | None,
        closing: bool,
        stream_buffer: Any,
        buffer_session_id: str | None,
        saved: asyncio.Event,
        interrupted: bool = False,
        tool_calls: list[dict[str, Any]] | None = None,
    ) -> None:
        """What a streamed answer owes once it ends: the slot, the receipt, the reply, the log, the trace.

        *tool_calls* are the calls the client was handed: the receipt covers them with the text.

        *saved* is set once the reply is stored, whether or not that worked,
        and -- for a client that reads the gateway's events -- once the
        answer's receipt is in ``req.provenance_event``, to go before ``[DONE]``.
        Each step stands alone: one failing does not skip the ones after it.
        """
        # The model is done: its slot first, then what is saved. It was given
        # back last, after the session write, the skills calls and the audit row.
        try:
            await self._release(req)
        except Exception:
            logger.warning("Failed to release the model slot", exc_info=True)
        # Asked for while the reply is stored; a client that does not read events does not wait for it.
        signing = self._stream_receipt(
            req, content=content, status_code=status_code, closing=closing, interrupted=interrupted,
            stats=stats, model_alias=model_alias, request_id=request_id, tool_calls=tool_calls,
        )
        if req.session_id:
            if req.blocked_output:
                turn_status, turn_error = TurnStatus.BLOCKED_OUTPUT.value, None
            else:
                turn_status, turn_error = _turn_outcome(
                    content=content,
                    error=stats.error if stats is not None else None,
                    status_code=status_code,
                    closing=closing,
                    finish_reason=req.finish_reason,
                    interrupted=interrupted,
                )
            try:
                stored = await self._persist_stream_assistant_response(
                    session_id_str=req.session_id,
                    # A refused answer is not stored, not even the part already sent.
                    content="" if req.blocked_output else content,
                    model_alias=model_alias,
                    provider_instance_id=req.instance_id,
                    trace_id=req.trace_id,
                    token_estimate=stats.usage.completion_tokens if stats is not None else None,
                    tool_exchange=None if req.blocked_output else req.tool_exchange,
                    status=turn_status,
                    error=turn_error,
                    blocked=req.blocked_output,
                    turn=req,
                )
                if stored is not None and signing is not None:
                    # Kept with the message once signed; nothing waits for it.
                    _in_background(self._keep_receipt_id(stored, signing))
            except Exception:
                logger.warning("Failed to persist streamed assistant response", exc_info=True)
        await self._receipt_event(req, signing)
        saved.set()
        # Whoever reads the reply from the buffer -- the chat page, or one that
        # came back -- is done once it is saved, as the live stream is.
        if stream_buffer and buffer_session_id:
            _close_buffer(stream_buffer, buffer_session_id, closing=closing, receipt=req.provenance_event)
        # Best effort, and nothing need wait for it.
        _in_background(self._record_skills_usage(req.skills, auth, session_id=req.session_id))
        final_error_code = error_code or req.fallback_error_code
        latency_ms = int((time.perf_counter() - started) * 1000)
        # The answer is whole, or as far as it went: what it used replaces what it reserved on the caps,
        # once its row is written.
        metered, source = _metered(
            stats.usage if stats is not None else NO_USAGE, reached=req.decision is not None,
            status_code=status_code, input_obj=_input_of(req.egress_payload or req.payload), answer=content,
        )
        await self._book_team(req, auth)
        _end_stream_steps(req, stats, status_code=status_code, interrupted=interrupted)
        try:
            await self._audit_on_own_session(
                request_id=request_id,
                trace_id=req.trace_id,
                tenant_id=auth.tenant_id,
                user_id=auth.user_id,
                model_alias=model_alias,
                provider_instance_id=req.instance_id,
                endpoint=endpoint,
                status_code=status_code,
                latency_ms=latency_ms,
                ttft_ms=stats.ttft_ms if stats is not None else None,
                **_usage_fields(metered, source),
                estimated_tokens=req.estimated_tokens if req.admitted else 0,
                reservation_id=req.reservation_id,
                admitted=req.admitted,
                refused=req.refused,
                error_code=final_error_code,
                stream=True,
                provider_name=(
                    req.decision.candidate.litellm_provider
                    if req.decision is not None else None
                ),
                session_id=req.session_id or session_id,
                group_id=req.group_id,
                group_path=req.group_path,
                project_id=req.project_id,
                finish_reason=req.finish_reason,
                retry_count=0,
                skills_used=_skills_used(req.skills),
                rag_context=req.rag_context,
                mcp_tool_call_count=len(req.tool_calls),
                mcp_tool_loop_iterations=req.tool_iterations,
                pii_pictures_unchecked=req.pii_pictures_unchecked or None,
                tool_calls=req.tool_calls,
                steps=req.steps.finish(
                    status_code=status_code, finish_reason=req.finish_reason, interrupted=interrupted,
                ),
                **_agent_log_fields(req),
            )
        except Exception:
            logger.warning("Failed to write the request log", exc_info=True)
        await self._settle(req, metered)
        if req.trace_context is not None:
            try:
                self.observability.finalize_stream(
                    req.trace_context,
                    status_code=status_code,
                    latency_ms=latency_ms,
                    ttft_ms=stats.ttft_ms if stats is not None else None,
                    prompt_tokens=stats.usage.prompt_tokens if stats is not None else None,
                    completion_tokens=stats.usage.completion_tokens if stats is not None else None,
                    total_tokens=stats.usage.total_tokens if stats is not None else None,
                    provider_instance_id=req.instance_id,
                    error_code=final_error_code,
                )
            except Exception:
                logger.warning("Failed to finalize the stream's trace", exc_info=True)

    async def _audit_on_own_session(self, **fields: Any) -> None:
        """Write the request log row on a session of its own, and commit it.

        The request's session is committed and closed by its dependency once
        the response is over; a stream's end can come after that, and a client
        leaving cancelled the flush it was in, which failed that final commit
        too (``PendingRollbackError``) and lost the row.
        """
        from sqlalchemy.ext.asyncio import AsyncSession  # noqa: PLC0415

        async with AsyncSession(self.dao.session.bind, expire_on_commit=False) as own:
            audit = AuditService(GatewayDAO(own), pricing_service=self.audit.pricing_service)
            await audit.log(**fields)
            await own.commit()

    async def _check_turn_limits(self, auth: AuthContext, session_id: str) -> None:
        """One reply at a time in a chat, and a few at once per user (``chat_turns_per_user``).

        Replies whose heartbeat stopped (a gateway that went away) do not count.
        """
        assert self.session_dao is not None  # noqa: S101
        alive_since = datetime.now(timezone.utc) - timedelta(seconds=settings.chat_turn_stale_sec)
        running = await self.session_dao.running_turn_sessions(
            tenant_id=auth.tenant_id, user_id=auth.user_id, alive_since=alive_since,
        )
        if any(str(sid) == session_id for sid in running):
            raise GatewayError(
                status_code=409,
                message="A reply is still being written in this chat. Wait for it, or stop it.",
                code="turn_running",
            )
        if len(running) >= settings.chat_turns_per_user:
            raise GatewayError(
                status_code=429,
                message=f"Replies are being written in {len(running)} of your chats. Wait for one to finish.",
                code="too_many_turns",
            )

    async def _run_turn(
        self,
        req: _Prepared,
        stream: AsyncIterator[bytes],
        stats: StreamStats,
        *,
        buffer: StreamBuffer,
        finish: Callable[..., Awaitable[None]],
    ) -> None:
        """A chat page's reply, written to its end whoever reads it.

        Its events go to the buffer, which the page -- and a page that comes
        back -- reads. Leaving does not stop it. A stop (``request_stop``)
        cancels the reading, which closes the call to the model; what was
        written is kept. The reply's own session (``_own_session``) is
        committed and closed at the end.
        """
        sid = req.session_id
        assert sid is not None  # noqa: S101
        written: list[str] = []
        handed = ToolCalls()
        closing = False

        async def read() -> None:
            nonlocal closing
            async for chunk in stream:
                piece, seen = _split_done(chunk)
                closing = closing or seen
                if piece:
                    _accumulate_stream_content(piece, written, handed)
                    buffer.push(sid, piece)

        reading = asyncio.ensure_future(read())
        buffer.reading(sid, reading)
        beating = asyncio.ensure_future(self._keep_turn_alive(req, written))
        status_code, error_code, interrupted = 200, None, False
        try:
            await reading
        except asyncio.CancelledError:
            # A stop cancels the reading; a gateway going away cancels this.
            interrupted = not buffer.stop_requested(sid)
        except Exception:
            logger.warning("A chat reply's stream failed", exc_info=True)
            status_code, error_code, closing = 502, "upstream_stream_failed", True
        finally:
            beating.cancel()
            await asyncio.gather(beating, return_exceptions=True)
            status_code, error_code = _stream_outcome(stats, status_code, error_code)
            session = self.dao.session
            try:
                await finish(
                    "".join(written), status_code, error_code, closing, asyncio.Event(), interrupted=interrupted,
                    tool_calls=handed.calls(),
                )
            finally:
                try:
                    await session.commit()
                finally:
                    await session.close()
        if interrupted:
            raise asyncio.CancelledError

    def _own_session(self) -> None:
        """Give the rest of this reply a database session of its own.

        The reply goes on after its request, whose session is committed and
        closed when the request ends (``get_db_session``): a tool round after
        the page left would have used a session being closed under it. The
        data-access objects -- which the router, the tool router and the audit
        hold -- are pointed at the new one.
        """
        from sqlalchemy.ext.asyncio import AsyncSession  # noqa: PLC0415

        own = AsyncSession(self.dao.session.bind, expire_on_commit=False)
        self.dao.session = own
        if self.session_dao is not None:
            self.session_dao.session = own

    async def _keep_turn_alive(self, req: _Prepared, written: list[str]) -> None:
        """Save a running reply's text every few seconds: its heartbeat, and what a reload shows."""
        if req.turn_written is not None:
            # Shielded: a short reply cancels this while its row is still
            # being written, and cancelling the write lost the row.
            await asyncio.shield(req.turn_written)
        while True:
            await asyncio.sleep(settings.chat_turn_checkpoint_sec)
            try:
                await self._checkpoint_turn(req, "".join(written))
            except Exception:
                logger.debug("A running reply was not checkpointed", exc_info=True)

    async def _checkpoint_turn(self, req: _Prepared, content: str) -> None:
        """Save a running reply's text so far; a reply that has ended is left alone."""
        if not req.turn_id or self.session_dao is None:
            return
        from sqlalchemy import update  # noqa: PLC0415
        from sqlalchemy.ext.asyncio import AsyncSession  # noqa: PLC0415

        async with AsyncSession(self.session_dao.session.bind) as own:
            await own.execute(
                update(ChatMessage)
                .where(
                    ChatMessage.id == uuid.UUID(req.turn_id),
                    ChatMessage.status == TurnStatus.RUNNING.value,
                )
                .values(content=content, updated_at=datetime.now(timezone.utc)),
            )
            await own.commit()

    def _start_turn(self, req: _Prepared, *, model_alias: str) -> None:
        """Write the reply's row (``running``) as the reply starts, beside the model call.

        Its id goes to the client with the stream (``x-faden-turn-id``); the
        end of the stream fills the row in (``_persist_stream_assistant_response``).
        """
        if not req.session_id or not self.session_dao:
            return
        try:
            sid = uuid.UUID(req.session_id)
        except ValueError:
            return
        turn_id = uuid.uuid4()
        req.turn_id = str(turn_id)
        engine = self.session_dao.session.bind

        async def write() -> None:
            from sqlalchemy.ext.asyncio import AsyncSession  # noqa: PLC0415

            async with AsyncSession(engine, expire_on_commit=False) as own:
                own.add(ChatMessage(
                    id=turn_id,
                    session_id=sid,
                    role="assistant",
                    content="",
                    model_alias=model_alias,
                    trace_id=req.trace_id,
                    status=TurnStatus.RUNNING.value,
                    updated_at=datetime.now(timezone.utc),
                ))
                await own.commit()

        req.turn_written = _kept(write())

    async def _persist_stream_assistant_response(
        self,
        *,
        session_id_str: str,
        content: str,
        model_alias: str | None = None,
        provider_instance_id: str | None = None,
        trace_id: str | None = None,
        token_estimate: int | None = None,
        tool_exchange: list[dict[str, Any]] | None = None,
        status: str = TurnStatus.COMPLETE.value,
        error: str | None = None,
        blocked: tuple[uuid.UUID | None, str | None] | None = None,
        turn: _Prepared | None = None,
    ) -> uuid.UUID | None:
        """Store how a streamed reply ended in the session: on its row, or as a new one; the row's id.

        The row written as the reply started (*turn*) is filled in; without
        one, the reply is added. A complete reply with no text (tool calls for
        the client to run) is not kept, as before (``None``).

        Uses a fresh, independent DB session so the commit is not tied
        to the request-scoped session (which may already be closed or
        rolled back if the client disconnected mid-stream).
        """
        if not self.session_dao:
            return None
        try:
            sid = uuid.UUID(session_id_str)
        except ValueError:
            return None
        row_id = uuid.UUID(turn.turn_id) if turn is not None and turn.turn_id else None
        written = False
        if turn is not None and turn.turn_written is not None:
            try:
                await asyncio.shield(turn.turn_written)
                written = True
            except Exception:
                logger.warning("The reply's row was not written as it started", exc_info=True)
        keep = bool(content) or status != TurnStatus.COMPLETE.value

        # Obtain a fresh DB session from the factory stored on session_dao.
        # The request-scoped session may be unusable at this point (client
        # disconnect can close/rollback it), so we create an independent one.
        engine = self.session_dao.session.bind  # AsyncEngine
        from sqlalchemy.ext.asyncio import AsyncSession  # noqa: PLC0415

        async with AsyncSession(engine, expire_on_commit=False) as fresh_session:
            row = await fresh_session.get(ChatMessage, row_id) if written and row_id else None
            if not keep:
                if row is not None:
                    await fresh_session.delete(row)
                    await fresh_session.commit()
                return None
            if row is None:
                row = ChatMessage(id=row_id or uuid.uuid4(), session_id=sid, role="assistant")
                fresh_session.add(row)
            row.content = content
            row.model_alias = model_alias
            row.provider_instance_id = uuid.UUID(provider_instance_id) if provider_instance_id else None
            row.token_estimate = token_estimate
            row.trace_id = trace_id
            row.tool_call_json = _exchange_record(tool_exchange)
            row.status = status
            row.error = error
            row.decision_id = blocked[0] if blocked else None
            row.content_hmac = blocked[1] if blocked else None
            row.updated_at = datetime.now(timezone.utc)
            await fresh_session.commit()
            return row.id

    async def _keep_receipt_id(self, message_id: uuid.UUID, signing: asyncio.Future[Any]) -> None:
        """Once a streamed reply's receipt is signed, keep its id with the message (none: nothing to keep)."""
        signed = await signing
        if signed is None or not self.session_dao:
            return
        engine = self.session_dao.session.bind
        from sqlalchemy.ext.asyncio import AsyncSession  # noqa: PLC0415

        async with AsyncSession(engine, expire_on_commit=False) as fresh_session:
            row = await fresh_session.get(ChatMessage, message_id)
            if row is not None:
                row.receipt_id = signed.receipt_id
                await fresh_session.commit()


def _accumulate_stream_content(chunk: bytes, acc: list[str], calls: ToolCalls | None = None) -> None:
    """Extract assistant content deltas from an SSE chunk and append to acc; tool-call pieces to *calls*."""
    text = chunk.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            parsed = json.loads(payload)
        except (json.JSONDecodeError, ValueError):
            continue
        choice = parsed.get("choices", [{}])[0] if parsed.get("choices") else None
        if choice:
            delta_content = choice.get("delta", {}).get("content")
            if isinstance(delta_content, list):
                # Parts, as a model that streams pictures sends them: their text is the answer's.
                texts = (p for p in delta_content if isinstance(p, dict) and p.get("type") == "text")
                acc.extend(str(p.get("text") or "") for p in texts)
            elif delta_content:
                acc.append(delta_content)
            pieces = choice.get("delta", {}).get("tool_calls")
            if calls is not None and isinstance(pieces, list):
                calls.add(pieces)


def _resolve_pii_policy(
    policy: Any | None,
    session_override: Any | None = None,
    *,
    agent_allow_mode_override: bool | None = None,
) -> PIIPolicy | None:
    """The PII policy a request gets: tenant-specific → system default → None.

    With *session_override* (a ``SessionPIIOverrideRow``, or the
    ``SessionPIIOverride`` an agent's conversation asks for) it is merged on
    top by ``resolve_session_pii``, the same helper the chat's Privacy panel
    uses, so what the panel says is what the request gets: the mode switches
    when the agent's setting, the tenant's, or the override's stored weaken
    right allows it.
    """
    return resolve_session_pii(
        policy, session_override, agent_allow_mode_override=agent_allow_mode_override,
    ).effective


def _require_model(payload: dict[str, Any]) -> str:
    model = str(payload.get("model", "")).strip()
    if not model:
        raise GatewayError(
            status_code=400,
            message="Request must include a non-empty model.",
            code="missing_model",
            param="model",
        )
    return model


def _input_of(payload: dict[str, Any]) -> Any:
    """What a request sends the model: its ``input`` or its ``messages``."""
    return payload.get("input") or payload.get("messages")


def _answer_text(payload: Any) -> str:
    """A whole answer's text and tool calls, for an estimate of its tokens when the model reported none."""
    choices = (payload or {}).get("choices") if isinstance(payload, dict) else None
    texts: list[str] = []
    for choice in choices or []:
        message = (choice.get("message") or {}) if isinstance(choice, dict) else {}
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts.extend(str(p.get("text", "")) for p in content if isinstance(p, dict))
        for call in message.get("tool_calls") or []:
            function = (call.get("function") or {}) if isinstance(call, dict) else {}
            texts.extend(str(function.get(part) or "") for part in ("name", "arguments"))
    return "".join(texts)


def _metered(
    usage: Usage, *, reached: bool, status_code: int, input_obj: Any, answer: str | None,
) -> tuple[Usage, str | None]:
    """The usage the log keeps for a request, and where it comes from (``usage_source``).

    What the provider reported; for an answer the model gave without counts, the gateway's estimate
    (four characters to a token); nothing for a request that was refused or did not reach a model. A
    request whose client left (``CLIENT_CLOSED``) is booked too: what the model was sent, and a stream's
    answer as far as it went (a whole answer's rounds: ``_left_usage``).
    """
    if usage.reported:
        return usage, "provider"
    if reached and (status_code < 400 or status_code == CLIENT_CLOSED):
        return estimated_usage(input_obj, answer), "estimated"
    return usage, None


def _whole_metered(
    req: _Prepared, usage: Usage, *, status_code: int, input_obj: Any, answer: dict[str, Any] | None,
    picture: bool,
) -> tuple[Usage, str | None]:
    """The usage a whole answer's row keeps (:func:`_metered`); for a client that left, every round's."""
    if status_code == CLIENT_CLOSED and not usage.reported and req.decision is not None and not picture:
        return _left_usage(input_obj, answer, req.later_rounds)
    return _metered(
        usage, reached=req.decision is not None, status_code=status_code, input_obj=input_obj,
        answer=_answer_text(answer) if answer is not None and not picture else None,
    )


def _left_usage(
    first_input: Any, first_answer: dict[str, Any] | None,
    later: list[tuple[dict[str, Any], dict[str, Any] | None]],
) -> tuple[Usage, str]:
    """What a whole answer whose client left is booked on: each round the model was sent, its tool loop's too.

    A round's own counts where it reported them; else the gateway's estimate of what it was sent, and of its
    answer once back, tool calls included. Only the rounds' own counts are ``provider``. Each round was
    processed, so each counts, as when the answer is whole (ASVS 5.0 V2.4.1).
    """
    total: dict[str, Any] = {}
    estimated = False
    rounds = [(first_input, first_answer), *((_input_of(sent), back) for sent, back in later)]
    for input_obj, answer in rounds:
        counted = usage_from_payload(answer) if answer is not None else NO_USAGE
        if counted.reported:
            _add_usage(total, answer["usage"])  # type: ignore[index]
            continue
        guess = estimated_usage(input_obj, _answer_text(answer) if answer is not None else None)
        _add_usage(total, {
            "prompt_tokens": guess.prompt_tokens, "completion_tokens": guess.completion_tokens,
            "total_tokens": guess.total_tokens,
        })
        estimated = True
    return usage_from_payload({"usage": total}), "estimated" if estimated else "provider"


def _usage_fields(usage: Usage, source: str | None) -> dict[str, Any]:
    """The request log's token columns for *usage*."""
    return {
        "prompt_tokens": usage.prompt_tokens,
        "completion_tokens": usage.completion_tokens,
        "total_tokens": usage.total_tokens,
        "cached_tokens": usage.cached_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
        "usage_source": source,
    }
