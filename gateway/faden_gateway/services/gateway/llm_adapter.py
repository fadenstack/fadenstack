"""LiteLLM adapter — unified LLM completion / embedding interface.

Wraps ``litellm.acompletion`` and ``litellm.aembedding`` to provide a
provider-agnostic calling layer.  The gateway service delegates all
upstream calls through this adapter instead of the raw HTTP proxy.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import ssl
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import httpx
import litellm
import openai

from faden_gateway.db.crypto import decrypt_provider_key
from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.gateway import request_fields, request_schemas, upstream_tls
from faden_gateway.services.gateway.ssl_helpers import build_ssl_kwargs
from faden_gateway.settings import settings

logger = logging.getLogger(__name__)

#: The OpenAI chat parameters a request may carry on to the model.
_OPENAI_PARAMS = (
    "temperature",
    "top_p",
    "max_tokens",
    "stop",
    "presence_penalty",
    "frequency_penalty",
    "logit_bias",
    "user",
    "tools",
    "tool_choice",
    "response_format",
    "seed",
    "n",
)
#: vLLM's field for a chat template's own switches (Qwen's ``enable_thinking``, ...).
_TEMPLATE_KWARGS = "chat_template_kwargs"
#: The template switches a client may set. Anything in ``chat_template_kwargs`` is a variable of the model's
#: Jinja template, so an unlisted key could change what the template renders -- the system prompt, the tool list
#: or the turn it ends on. These only turn reasoning on, off or down: Qwen's ``enable_thinking`` (what Fadenstack
#: itself sets for ``reasoning_effort`` "none", and what the .NET SDK's LiveCheck sample sends), DeepSeek and
#: GLM's ``thinking`` and ``clear_thinking``, Qwen's ``preserve_thinking`` and ``thinking_budget``, gpt-oss's
#: ``reasoning_effort``.
_TEMPLATE_SWITCHES = frozenset(
    {"enable_thinking", "thinking", "thinking_budget", "preserve_thinking", "clear_thinking", "reasoning_effort"},
)
#: How long a switch's text value may be ("low", "high", "enabled"): a switch is a word, not a prompt.
_SWITCH_TEXT_MAX = 32
#: The ``reasoning_effort`` values vLLM accepts: it validates the field.
_VLLM_EFFORTS = frozenset({"low", "medium", "high"})
#: vLLM's field for the prompt cache a request may share (cache_salt.py). Only the gateway sets it.
_CACHE_SALT = "cache_salt"
#: vLLM 0.9 and 0.10 refusing the salt on their V0 engine (``check_cache_salt_support``), word for word.
_SALT_REFUSAL = re.compile(
    r"cache_salt\W{0,3} is not supported with this instance of vLLM, which uses engine V0",
)
#: Models that refused the salt, each said once in the log (see _salt_refused).
_UNSALTED: set[str] = set()
#: What the body of a direct streamed chat is made of.
_DIRECT_BODY_KEYS = frozenset(
    {
        "messages", "stream", "stream_options", "reasoning_effort", _TEMPLATE_KWARGS, _CACHE_SALT,
        *_OPENAI_PARAMS,
    },
)
_DONE = b"data: [DONE]\n\n"
#: The providers that may be a vLLM server, whose requests are checked first (``request_fields``): the
#: gateway's own engines, and a remote server that speaks OpenAI's API.
_MAY_BE_VLLM = frozenset({ProviderType.VLLM, ProviderType.REMOTE_OPENAI, ProviderType.REMOTE_CUSTOM})


def _add_salt(kwargs: dict[str, Any], provider_type: ProviderType, cache_salt: str | None) -> None:
    """One prompt cache per person or team (cache_salt.py); another server would refuse an unknown field."""
    if provider_type == ProviderType.VLLM and cache_salt:
        kwargs[_CACHE_SALT] = cache_salt


def _check_schema_budget(
    provider_type: ProviderType,
    kwargs: dict[str, Any],
    *,
    schema_max_cost: int,
) -> None:
    """Hold a request's guided-output schemas to the gateway's size budget (vLLM path only)."""
    if provider_type != ProviderType.VLLM:
        return
    request_schemas.check(
        {key: kwargs[key] for key in _DIRECT_BODY_KEYS if key in kwargs and key != "stream"},
        schema_max_cost=schema_max_cost,
    )


# Models whose chat template refused the gateway's system messages: theirs go
# as one, first, from then on (see _late_system_refused).
_SYSTEM_FIRST: set[str] = set()
_TEMPLATE_REFUSAL = re.compile(r"template|roles? must alternate|system (role|message)", re.IGNORECASE)

#: How much a model may reason, least first: the order a refused level steps along.
_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
#: Where a refused level goes when the refusal names none the model takes.
_EFFORT_STEP = {"none": "low", "minimal": "low", "xhigh": "high", "max": "high"}
_EFFORT_REFUSAL = re.compile(r"reasoning|thinking|effort", re.IGNORECASE)
#: A quoted word, as refusals list the levels a model takes: 'low', "low", or \"low\" inside JSON.
_QUOTED_WORD = re.compile(r"""['"`]([a-z]+)\\?['"`]""")
# Levels a model refused, per model, and what it is asked for instead ("": no
# level at all, its default), from then on (see _effort_refused).
_EFFORT_INSTEAD: dict[tuple[str, str], str] = {}
#: How many times a refused request goes again, at most: with its system
#: messages up front, at a nearer level of reasoning, without one.
_RETRIES = 3


def _template_switches(given: Any) -> dict[str, Any]:
    """The part of a client's ``chat_template_kwargs`` that is a known, harmless switch.

    The rest is dropped (and logged at debug level) rather than refused: a client
    written for another server may send more than this one takes, and the request
    is still a good one without it.
    """
    if not isinstance(given, dict):
        return {}
    kept = {
        key: value for key, value in given.items()
        if key in _TEMPLATE_SWITCHES and _is_switch_value(value)
    }
    if len(kept) != len(given):
        logger.debug(
            "Dropped chat_template_kwargs the gateway does not pass on: %s",
            sorted(str(key)[:64] for key in given if key not in kept),
        )
    return kept


def _is_switch_value(value: Any) -> bool:
    """Whether *value* is a switch's: a flag, a number or a short word, never a structure or a prompt."""
    if isinstance(value, bool | int | float):
        return True
    return isinstance(value, str) and len(value) <= _SWITCH_TEXT_MAX


def _reasoning(payload: dict[str, Any], provider_type: ProviderType) -> dict[str, Any]:
    """How much the model reasons, in the form its server understands.

    ``reasoning_effort`` is OpenAI's: LiteLLM maps it per provider and drops it
    for a model without one (``drop_params``). vLLM validates it (low, medium,
    high), and a template with an on/off switch (Qwen's ``enable_thinking``)
    ignores it; so for vLLM "none" and "minimal" turn the switch off instead,
    "xhigh" asks for "high", and the client's own ``chat_template_kwargs`` go
    along. Until 2026-10-03 neither field reached any model: a client's "no
    thinking" was dropped here. A level the model refuses goes again at the
    nearest one it takes, or not at all (see _effort_refused).
    """
    effort = payload.get("reasoning_effort")
    effort = effort.lower() if isinstance(effort, str) and effort else None
    if provider_type != ProviderType.VLLM:
        return {"reasoning_effort": effort} if effort else {}
    template = _template_switches(payload.get(_TEMPLATE_KWARGS))
    out: dict[str, Any] = {}
    if effort in ("none", "minimal"):
        template.setdefault("enable_thinking", False)
    elif effort == "xhigh":
        out["reasoning_effort"] = "high"
    elif effort in _VLLM_EFFORTS:
        out["reasoning_effort"] = effort
    if template:
        out[_TEMPLATE_KWARGS] = template
    return out


def _for_litellm(kwargs: dict[str, Any], provider_type: ProviderType) -> dict[str, Any]:
    """The fields of vLLM's own go to LiteLLM as ``extra_body``: it would drop them as unknown parameters."""
    if provider_type != ProviderType.VLLM:
        return kwargs
    fields = ("reasoning_effort", _TEMPLATE_KWARGS, _CACHE_SALT)
    own = {key: kwargs.pop(key) for key in fields if key in kwargs}
    if own:
        kwargs["extra_body"] = {**(kwargs.get("extra_body") or {}), **own}
    return kwargs


def _text_of(content: Any) -> str:
    """A message's text, whether it is a string or OpenAI's list of parts."""
    if isinstance(content, list):
        parts = (part for part in content if isinstance(part, dict) and part.get("type") == "text")
        return "\n".join(str(part.get("text") or "") for part in parts)
    return "" if content is None else str(content)


def _system_first(messages: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """*messages* with all their system messages as one, first.

    That is the one form every chat template takes: Qwen 3.5 and later
    refuse any system message but the first -- two in a row as well as one
    after the history -- and others refuse one after the conversation has
    begun. The system texts keep their order, a blank line apart, and so do
    the other messages. None when *messages* already have that form.
    """
    system = [m for m in messages if m.get("role") == "system"]
    if not system or (len(system) == 1 and messages[0] is system[0]):
        return None
    texts = (_text_of(m.get("content")).strip() for m in system)
    merged = {"role": "system", "content": "\n\n".join(text for text in texts if text)}
    return [merged, *(m for m in messages if m.get("role") != "system")]


def _plain_text(message: dict[str, Any]) -> bool:
    """Whether *message* is nothing but its role and text: merged, it loses nothing."""
    if set(message) - {"role", "content"}:
        return False
    content = message.get("content")
    if isinstance(content, list):
        return all(isinstance(part, dict) and set(part) == {"type", "text"} and part["type"] == "text"
                   for part in content)
    return content is None or isinstance(content, str)


def _leading_systems_as_one(messages: Any) -> Any:
    """*messages* with the run of system messages they open with as one.

    The gateway opens most chats with two or more -- the date, the PII
    note, a project's, memory -- and Qwen 3.8's template refuses a second
    one even before the history ("System message must be at the
    beginning.", 2026-09-30). Every template takes one system message
    first, so the run goes as one from the start, its texts in their order
    a blank line apart, and such a model needs no second attempt. A system
    message after the history stays where it is: with
    ``session_skills_position`` ``tail`` it keeps the start of the prompt
    the same from turn to turn, and a template that refuses it goes again
    with :func:`_system_first`. A run with more than role and text (a
    name, a provider's cache mark) is left as it is.
    """
    if not isinstance(messages, list):
        return messages
    count = 0
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "system":
            break
        count += 1
    if count < 2 or not all(_plain_text(m) for m in messages[:count]):
        return messages
    texts = (_text_of(m.get("content")).strip() for m in messages[:count])
    return [{"role": "system", "content": "\n\n".join(text for text in texts if text)}, *messages[count:]]


def _internal_error_result(exc: Exception) -> CompletionResult:
    """A whole answer's 500 from LiteLLM: a template's refusal behind Ray Serve goes again (_whole_answer).

    Any other is the model's side failing; the caller is told so, the cause goes to the log.
    """
    if (said := engine_overflow(str(exc))) is not None:
        # vLLM behind Ray Serve: an overflow answered as a 500, its sentence after the traceback.
        logger.warning("The model's server refused a prompt longer than its window: %s", said)
        return CompletionResult(status_code=400, payload=_overflow(said))
    if not _TEMPLATE_REFUSAL.search(str(exc)):
        logger.error("LiteLLM completion failed: %s", type(exc).__name__, exc_info=exc)
        return CompletionResult(status_code=502, payload=_error_payload("server_error", _UPSTREAM_FAILED))
    logger.warning("The model's chat template refused the request: %s", str(exc)[:300])
    return CompletionResult(status_code=500, payload=_error_payload("server_error", _TEMPLATE_REFUSED))


def _late_system_refused(
    status: int, detail: str, messages: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """The messages to try again with, when a template refused the system messages.

    The gateway sends several: the date, the PII note, memory (as one, up
    front: :func:`_leading_systems_as_one`), and with
    ``session_skills_position`` ``tail`` a turn's skills after the history.
    Llama 3's template takes them anywhere;
    one that does not answers 400 with the template's error -- or 500
    behind Ray Serve with vLLM 0.31, which turns the template's exception
    into an internal error (the release server, 2026-10-19: every agent
    turn of the 27B failed). That request then goes again with its system
    messages as one, first.
    """
    if status not in (400, 500) or not _TEMPLATE_REFUSAL.search(detail):
        return None
    return _system_first(messages)


def _remember_system_first(model: str) -> None:
    """Send *model*'s system messages as one, first, from now on; say so once."""
    if model not in _SYSTEM_FIRST:
        _SYSTEM_FIRST.add(model)
        logger.warning(
            "%s's chat template refuses more than one system message, or one after the start; "
            "its system messages go as one, before the history, from now on",
            model,
        )


def _effort_of(request: dict[str, Any]) -> str | None:
    """The level of reasoning *request* asks for: its own field, or vLLM's in ``extra_body``."""
    extra = request.get("extra_body")
    value = extra.get("reasoning_effort") if isinstance(extra, dict) else None
    if value is None:
        value = request.get("reasoning_effort")
    return value if isinstance(value, str) and value else None


def _with_effort(request: dict[str, Any], effort: str | None) -> dict[str, Any]:
    """*request* asking for *effort* instead, or for no level at all (None): the model's default."""
    extra = request.get("extra_body")
    if isinstance(extra, dict) and "reasoning_effort" in extra:
        # vLLM's through LiteLLM: the field sits in extra_body, as at the top of a direct body.
        return {**request, "extra_body": _with_effort(extra, effort)}
    changed = {key: value for key, value in request.items() if key != "reasoning_effort"}
    if effort:
        changed["reasoning_effort"] = effort
    return changed


def _effort_instead(model: str, refused: str, detail: str) -> str | None:
    """The level to ask *model* for after it refused *refused*; None for no level at all.

    The nearest of the levels the refusal names ("Supported values are:
    'low', 'medium', and 'high'"), on a tie the one nearer "medium"; else
    one step toward the middle: "none" and "minimal" to "low", "xhigh" and
    "max" to "high". A level the model refused before is not asked for
    again. A "low", "medium" or "high" refused without a list has nowhere
    to go: the model has no levels, or not these.
    """
    tried = {level for name, level in _EFFORT_INSTEAD if name == model} | {refused}
    if refused in _EFFORTS:
        named = {word for word in _QUOTED_WORD.findall(detail.lower()) if word in _EFFORTS} - tried
        if named:
            at, middle = _EFFORTS.index(refused), _EFFORTS.index("medium")

            def distance(level: str) -> tuple[int, int]:
                return abs(_EFFORTS.index(level) - at), abs(_EFFORTS.index(level) - middle)

            return min(named, key=distance)
    step = _EFFORT_STEP.get(refused)
    return step if step not in tried else None


def _remember_effort(model: str, refused: str, instead: str | None) -> None:
    """Ask *model* for *instead* rather than *refused* from now on; say so once."""
    if _EFFORT_INSTEAD.get((model, refused)) != (instead or ""):
        _EFFORT_INSTEAD[(model, refused)] = instead or ""
        logger.warning(
            "%s refuses reasoning_effort %r: it is asked for %s from now on",
            model, refused, repr(instead) if instead else "no level, its own default,",
        )


def _remembered_effort(request: dict[str, Any], model: str) -> dict[str, Any]:
    """*request* at the level *model* takes, for one it refused before."""
    asked = effort = _effort_of(request)
    seen: set[str] = set()
    while effort is not None and (model, effort) in _EFFORT_INSTEAD and effort not in seen:
        seen.add(effort)
        effort = _EFFORT_INSTEAD[(model, effort)] or None
    return request if effort == asked else _with_effort(request, effort)


def _effort_refused(status: int, detail: str, request: dict[str, Any], model: str) -> dict[str, Any] | None:
    """The request to try again with, when the model refused the level of reasoning it was asked for.

    ``reasoning_effort`` is the client's preference, not a condition, so the
    client never sees such a refusal. A model with levels of its own refuses
    one it lacks -- OpenAI's reasoning models list the ones they take, a
    model that always thinks refuses "none", LiteLLM refuses "xhigh" for a
    Claude without it -- and a model without levels may refuse the field.
    The request goes again at the nearest level the model takes (see
    _effort_instead), or without one, and the model gets that from then on.
    """
    refused = _effort_of(request)
    if refused is None or status not in (400, 422) or not _EFFORT_REFUSAL.search(detail):
        return None
    instead = _effort_instead(model, refused, detail)
    _remember_effort(model, refused, instead)
    return _with_effort(request, instead)


def _refuses_salt(status: int, detail: str, request: dict[str, Any]) -> bool:
    """Whether a refusal is the engine's of ``cache_salt`` as a field it does not support.

    A refusal can repeat what the request said, so a request whose own text names ``cache_salt`` -- the
    client's words, a document put into it -- is never taken for one: it cannot talk the gateway into
    sending it without its salt (ASVS 5.0 V8.2.2).
    """
    if status not in (400, 422) or _SALT_REFUSAL.search(detail) is None:
        return False
    skip = {_CACHE_SALT, "extra_body", "client"}
    unsalted = {key: value for key, value in request.items() if key not in skip}
    extra = request.get("extra_body")
    if isinstance(extra, dict):
        unsalted["extra_body"] = {key: value for key, value in extra.items() if key != _CACHE_SALT}
    return _CACHE_SALT not in json.dumps(unsalted, default=repr).lower()


def _say_unsalted(model: str) -> None:
    """Say once that *model*'s engine refuses the salt."""
    if model not in _UNSALTED:
        _UNSALTED.add(model)
        logger.warning(
            "%s refuses cache_salt (vLLM's V0 engine): its requests go without one, so they share the "
            "engine's prefix cache if that is switched on",
            model,
        )


def _without_salt(request: dict[str, Any]) -> dict[str, Any] | None:
    """*request* without its cache salt, at the top or in ``extra_body``; None when it has none."""
    extra = request.get("extra_body")
    if isinstance(extra, dict) and _CACHE_SALT in extra:
        return {**request, "extra_body": {k: v for k, v in extra.items() if k != _CACHE_SALT}}
    if _CACHE_SALT in request:
        return {k: v for k, v in request.items() if k != _CACHE_SALT}
    return None


def _salt_refused(status: int, detail: str, request: dict[str, Any], model: str) -> dict[str, Any] | None:
    """The request without its cache salt, when the engine refused the field as one it does not support.

    vLLM 0.9 and 0.10 refuse ``cache_salt`` on their older V0 engine, which they run on a GPU below
    compute capability 8.0. That engine cannot keep caches apart, so the request goes again without the
    salt instead of failing. Only vLLM's own sentence counts, and only for a request that does not name
    the field itself (see _refuses_salt).
    """
    if not _refuses_salt(status, detail, request):
        return None
    unsalted = _without_salt(request)
    if unsalted is not None:
        _say_unsalted(model)
    return unsalted


def _try_again(status: int, detail: str, request: dict[str, Any], model: str) -> dict[str, Any] | None:
    """The request to send again after a refusal one change may cure; None after any other."""
    unsalted = _salt_refused(status, detail, request, model)
    if unsalted is not None:
        return unsalted
    moved = _late_system_refused(status, detail, request.get("messages") or [])
    if moved is not None:
        _remember_system_first(model)
        return {**request, "messages": moved}
    return _effort_refused(status, detail, request, model)


async def _whole_events(response: httpx.Response) -> AsyncIterator[str]:
    """The engine's server-sent events, each whole, however the network cut them.

    A read can split one event or carry several; the steps after the stream
    -- PII restore, usage, the saved reply -- read whole events.
    """
    lines: list[str] = []
    async for line in response.aiter_lines():
        if line:
            if not line.startswith(":"):  # a comment keeps the connection alive
                lines.append(line)
            continue
        if lines:
            yield "\n".join(lines)
            lines = []
    if lines:
        yield "\n".join(lines)


def _sse(data: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(data)}\n\n".encode()


#: What a streamed delta carries: the OpenAI format's keys, and a reasoning model's thinking.
_DELTA_KEYS = frozenset({"role", "content", "tool_calls", "function_call", "refusal"})


def reasoning_of(delta: dict[str, Any]) -> str | None:
    """A delta's reasoning text, under either name providers give it."""
    text = delta.get("reasoning_content") or delta.get("reasoning")
    return text if isinstance(text, str) and text else None


def openai_chunk(data: dict[str, Any]) -> dict[str, Any]:
    """A LiteLLM stream chunk as the OpenAI format has it, with the model's thinking kept.

    LiteLLM puts its own fields in every delta -- ``audio``, ``function_call``,
    ``provider_specific_fields``, mostly null -- and a reasoning model's thinking
    twice: ``reasoning`` (OpenRouter's name) and ``reasoning_content`` (LiteLLM's
    and DeepSeek's). The client gets it once, as ``reasoning_content``, which is
    what vLLM, DeepSeek and the chat clients that show thinking read.
    """
    for choice in data.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if not isinstance(delta, dict):
            continue
        reasoning = reasoning_of(delta)
        clean = {k: v for k, v in delta.items() if k in _DELTA_KEYS and v is not None}
        if reasoning:
            clean["reasoning_content"] = reasoning
        choice["delta"] = clean
    return data


def _is_done(event: str) -> bool:
    return event.replace(" ", "") == "data:[DONE]"

# ── Provider type → LiteLLM provider prefix mapping ──────────────────
_PROVIDER_PREFIX: dict[str, str] = {
    ProviderType.REMOTE_OPENAI: "openai",
    ProviderType.REMOTE_ANTHROPIC: "anthropic",
    ProviderType.REMOTE_GOOGLE: "gemini",
    ProviderType.REMOTE_BEDROCK: "bedrock",
    ProviderType.REMOTE_AZURE: "azure",
    ProviderType.REMOTE_MISTRAL: "mistral",
    ProviderType.REMOTE_GROQ: "groq",
    ProviderType.REMOTE_DEEPSEEK: "deepseek",
    ProviderType.REMOTE_COHERE: "cohere",
    ProviderType.REMOTE_CUSTOM: "openai",
    # Local inference engines — all speak OpenAI protocol
    ProviderType.VLLM: "openai",
    ProviderType.LLAMACPP: "openai",
    ProviderType.TGI: "openai",
    ProviderType.OLLAMA: "ollama",
}

#: Engines Fadenstack (or the operator) runs, reached through LiteLLM's ``openai`` provider.
_LOCAL_ENGINES = frozenset({ProviderType.VLLM, ProviderType.LLAMACPP, ProviderType.TGI})


@dataclass(slots=True, frozen=True)
class CompletionResult:
    """Unified non-streaming completion result."""

    status_code: int
    payload: dict[str, Any]


def _build_litellm_model_name(
    *,
    provider_type: ProviderType,
    litellm_provider: str | None,
    litellm_model: str | None,
    requested_model: str,
) -> str:
    """Build the ``model`` string that LiteLLM expects.

    LiteLLM uses a ``provider/model`` naming convention.  If the user
    has configured an explicit ``litellm_provider`` and ``litellm_model``
    we use those.  Otherwise we derive them from the ``ProviderType``
    and the model alias sent in the request.
    """
    prefix = litellm_provider or _PROVIDER_PREFIX.get(provider_type, "openai")
    model = litellm_model or requested_model

    # Google's API returns model names with a "models/" prefix
    # (e.g. "models/gemini-2.0-flash-lite") — strip it for LiteLLM.
    if model.startswith("models/"):
        model = model[len("models/") :]

    # For local OpenAI-compatible engines (vLLM, TGI, llama.cpp) we
    # always route through LiteLLM's "openai" provider so it uses the
    # custom api_base.  The model name after the prefix is passed
    # verbatim to the engine.
    if provider_type in (
        ProviderType.VLLM,
        ProviderType.LLAMACPP,
        ProviderType.TGI,
    ):
        return f"openai/{model}"

    if provider_type == ProviderType.OLLAMA:
        return f"ollama/{model}"

    # Remote providers — use explicit prefix/model
    return f"{prefix}/{model}"


def _resolve_api_key(encrypted_key: str | None) -> str | None:
    """Decrypt the API key stored in the DB (sealed by the backend, see ``decrypt_provider_key``)."""
    if not encrypted_key:
        return None
    try:
        return decrypt_provider_key(encrypted_key)
    except Exception:
        logger.warning("Failed to decrypt provider API key; sending without auth")
        return None


def _upstream_kwargs(
    *,
    base_url: str | None,
    api_key: str | None,
    provider_type: ProviderType,
) -> dict[str, Any]:
    """Build the LiteLLM kwargs that select the upstream endpoint.

    Two concerns live here so every calling method (chat completion,
    streaming completion, embeddings) stays consistent:

    * **``api_base``** — the engine and proxied OpenAI-compatible
      servers whose Chat Completions / Embeddings API lives under a
      ``/v1`` prefix.  The DB stores a normalised base URL with any
      trailing ``/v1`` stripped (see the backend ``gateway_sync``
      normaliser, which assumed the legacy HTTP proxy would re-add it),
      so we restore it here for every type whose upstream expects the
      ``/v1`` path segment.  LiteLLM (via the OpenAI SDK) appends the
      endpoint path directly to ``api_base``, so we must not add a second
      ``/v1`` for cloud providers reached at their default base URL.
    * **``api_key``** — any endpoint the operator pointed us at
      explicitly (self-hosted OpenAI-compatible server, local inference
      engine, proxy, …) with no key configured for the provider.  The
      OpenAI SDK refuses to initialise without an api_key value even
      though the endpoint needs none, so we send the conventional
      ``"EMPTY"`` placeholder.  Cloud providers reached at their default
      base URL (no ``api_base`` set) never take this branch: they require
      a real key and will fail with a clear refusal instead
      (``upstream_authentication_failed``, see ``_PROVIDER_REFUSED``).
    """
    kwargs: dict[str, Any] = {}
    if base_url and not base_url.startswith("litellm://"):
        effective_base = base_url.rstrip("/")
        # Local engines (vLLM/TGI) and proxied OpenAI-compatible servers
        # serve the Chat Completions / Embeddings API under a /v1 prefix;
        # restore the segment the backend normaliser stripped on save.
        # (Full rationale: see the docstring above.)
        # Groq and Mistral are OpenAI-compatible under /v1 as well
        # (api.groq.com/openai/v1, api.mistral.ai/v1): their address, as the
        # console fills it in, lost the segment on save like any other.
        v1_prefixed = (
            ProviderType.VLLM,
            ProviderType.TGI,
            ProviderType.REMOTE_OPENAI,
            ProviderType.REMOTE_GROQ,
            ProviderType.REMOTE_MISTRAL,
        )
        if provider_type in v1_prefixed and not effective_base.endswith("/v1"):
            effective_base += "/v1"
        kwargs["api_base"] = effective_base
    if api_key:
        kwargs["api_key"] = api_key
    elif kwargs.get("api_base"):
        kwargs["api_key"] = "EMPTY"
    return kwargs


#: Provider types LiteLLM reaches through the OpenAI SDK ("openai/..."): a
#: TLS setting of their own goes in as a ready-made ``AsyncOpenAI``.
_OPENAI_SDK_TYPES = frozenset({
    ProviderType.VLLM,
    ProviderType.LLAMACPP,
    ProviderType.TGI,
    ProviderType.REMOTE_OPENAI,
    ProviderType.REMOTE_CUSTOM,
})
_OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"
#: What a whole answer is sent again after: the connection failed (``_not_reached``), or the server was
#: busy (429) or not there (502, 503). Never after a timeout: each try waits non_stream_timeout_sec for an
#: answer the model may still be writing, so three tries kept the engine busy three times as long, then
#: failed anyway. Not after the engine's own 500 either (a template's refusal, Ray Serve's traceback):
#: ``_try_again`` cures what it can, and a stream is not sent again after one.
_WHOLE_TRY_AGAIN = (
    litellm.exceptions.APIConnectionError,
    litellm.exceptions.RateLimitError,
    litellm.exceptions.ServiceUnavailableError,
    litellm.exceptions.BadGatewayError,
)
_WHOLE_RETRIES = 2


def _whole_for_litellm(kwargs: dict[str, Any], provider_type: ProviderType) -> dict[str, Any]:
    """A whole answer's call: one try a call in the OpenAI SDK, which tries a timeout again too."""
    whole = _for_litellm(kwargs, provider_type)
    if provider_type in _OPENAI_SDK_TYPES:
        whole["max_retries"] = 0  # _whole_tries tries again, after anything but a timeout
    return whole


def _not_reached(exc: BaseException) -> bool:
    """Whether *exc* is a connection that failed, which LiteLLM reports as a 500 of its own.

    The OpenAI SDK's error is a few links down the chain; a timeout is not one of these.
    """
    seen: BaseException | None = exc
    for _ in range(6):
        seen = seen.__cause__ or seen.__context__
        if seen is None or isinstance(seen, openai.APITimeoutError | openai.APIStatusError):
            return False
        if isinstance(seen, openai.APIConnectionError):
            return True
    return False


async def _whole_tries(kwargs: dict[str, Any]) -> Any:
    """LiteLLM's answer to *kwargs*; tried again here when the SDK tries once (``max_retries`` 0)."""
    retries = _WHOLE_RETRIES if kwargs.get("max_retries") == 0 else 0
    for tried in range(retries + 1):
        try:
            return await litellm.acompletion(**kwargs)
        except litellm.exceptions.Timeout:
            raise
        except (*_WHOLE_TRY_AGAIN, litellm.exceptions.InternalServerError) as exc:
            if tried == retries or (
                isinstance(exc, litellm.exceptions.InternalServerError) and not _not_reached(exc)
            ):
                raise
            await asyncio.sleep(0.5 * 2**tried)
    raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises
_WARNED_NO_CLIENT_CERT: set[str] = set()


class _TlsRefusedError(Exception):
    """A model this gateway cannot reach securely yet (``upstream_tls.MACHINE_TLS_NOT_LOADED`` says why)."""


#: How much of an engine's refusal is read to see whether one change may cure it (``_try_again``).
_REFUSAL_READ = 64 * 1024
#: Refusals before a stream starts that one change may cure (``_try_again``): a 400, or a template's 500.
_MAY_GO_AGAIN = (litellm.exceptions.BadRequestError, litellm.exceptions.InternalServerError)
#: What a caller is told when the model's chat template refused the request, and going again did not help.
_TEMPLATE_REFUSED = "The model's chat template refused the request's system messages."
#: What a caller is told when the model's side failed: a 5xx, no connection, a TLS error, an
#: exception in LiteLLM. The cause names machines, ports and certificates, and LiteLLM's
#: connection error carries a traceback: it goes to the gateway's log, not into the answer.
_UPSTREAM_FAILED = "The model failed to answer; the gateway's log says why."
#: The upstream refusals a caller reads as the upstream said them: the request as it stands was
#: refused (too long for the model's context, a parameter it does not take), or the provider's
#: limit refused it.
_SAID_AS_IS = (
    litellm.exceptions.BadRequestError,
    litellm.exceptions.RateLimitError,
)
#: The model's provider refused the gateway's own credentials (401, 403). Not the caller's: their
#: sign-in is fine, and the SDKs read a 401 as "sign in again" -- they drop the user's token -- so
#: a wrong provider key in the console signed out everyone using the model. A 502 instead, which
#: an administrator can act on; the provider's words, which can quote part of the key, are logged.
_PROVIDER_REFUSED = (
    litellm.exceptions.AuthenticationError,
    litellm.exceptions.PermissionDeniedError,
)
_PROVIDER_REFUSED_STATUSES = (401, 403)
_PROVIDER_REFUSED_MESSAGE = (
    "The model's provider refused the gateway's credentials; "
    "ask your administrator to check the provider's key."
)


#: The one code for a request longer than the model's context window, whoever said it (0.7.2 K): an SDK and
#: the chat page retry on it with a smaller context, so it must not depend on an engine's own words.
CONTEXT_OVERFLOW = "context_length_exceeded"
_OVERFLOW_MESSAGE = (
    "The conversation is longer than the model's context window. "
    "Try again with less of it, or start a new chat."
)
#: How engines and providers say it: vLLM ("maximum context length", "longer than the maximum model length"),
#: Ollama ("the input length exceeds the context length"), OpenAI-style providers' own code and wording.
_OVERFLOW_WORDS = re.compile(
    r"context[ _]length|context window|maximum model length|maximum context"
    r"|prompt is too long|too many tokens|input (?:length|tokens?) .{0,40}exceed",
    re.IGNORECASE,
)


#: vLLM's own sentence for a prompt longer than the model's window. Behind Ray Serve it comes as a 500, the last line
#: of a traceback (the release server's DGX cluster, 21 Nov: ``VLLMValidationError: This model's maximum context
#: length is 32768 tokens. However, ...``), so a 5xx counts as an overflow only on exactly this sentence, and only the
#: sentence is passed on: the traceback stays in the log.
_ENGINE_OVERFLOW = re.compile(
    r"This model's maximum context length is \d+ tokens\.[^\n]{0,400}"
    r"|[^\n]{0,200}is longer than the maximum model length of \d+[^\n]{0,200}",
)


def engine_overflow(text: str) -> str | None:
    """vLLM's overflow sentence in a model server's failure (*text*), stripped; None when it does not say it."""
    found = _ENGINE_OVERFLOW.search(text)
    return found.group(0).strip()[:500] if found else None


def is_context_overflow(exc_or_text: BaseException | str) -> bool:
    """Whether an upstream refusal says the request is longer than the model's context window."""
    if isinstance(exc_or_text, litellm.exceptions.ContextWindowExceededError):
        return True
    return bool(_OVERFLOW_WORDS.search(str(exc_or_text)))


def _overflow(said: object = "") -> dict[str, Any]:
    """The error for a request longer than the model's context window: 400 ``context_length_exceeded``.

    The model's server's own words follow, as for any refusal of the request: they give the numbers.
    """
    words = str(said).strip()[:500]
    message = f"{_OVERFLOW_MESSAGE} The model's server said: {words}" if words else _OVERFLOW_MESSAGE
    return _error_payload("invalid_request_error", message, code=CONTEXT_OVERFLOW)


def _provider_refused() -> dict[str, Any]:
    """The error for a provider that refused the gateway's credentials."""
    return _error_payload("server_error", _PROVIDER_REFUSED_MESSAGE, code="upstream_authentication_failed")


def _provider_refused_result(exc: BaseException) -> CompletionResult:
    """A whole answer's 502 for a provider that refused the gateway's credentials; its words are logged."""
    logger.warning("The model's provider refused the gateway's credentials: %s", exc)
    return CompletionResult(status_code=502, payload=_provider_refused())


def _failure(exc: BaseException) -> dict[str, Any]:
    """The error a stream's caller is told of *exc*: an upstream 4xx in its own words, anything else not."""
    if isinstance(exc, _PROVIDER_REFUSED):
        return _provider_refused()
    if isinstance(exc, litellm.exceptions.BadRequestError) and is_context_overflow(exc):
        return _overflow(exc)
    if (said := engine_overflow(str(exc))) is not None:
        return _overflow(said)
    return _error_payload("server_error", str(exc) if isinstance(exc, _SAID_AS_IS) else _UPSTREAM_FAILED)


def _engine_refusal(status: int, detail: str, body: str | None = None) -> dict[str, Any]:
    """The error event for an engine that refused a streamed chat with *status* and *detail*.

    *body*: the whole refusal as read, where a 5xx's overflow sentence comes after the traceback (Ray Serve).
    """
    if status in _PROVIDER_REFUSED_STATUSES:
        return _provider_refused()
    if 400 <= status < 500 and is_context_overflow(detail):
        return _overflow(detail)
    if status >= 500 and (said := engine_overflow(body or detail)) is not None:
        return _overflow(said)
    # A 4xx is about the request (too long for the context, a parameter vLLM does not take),
    # which the caller reads; a 5xx's body is the engine's own, for the log.
    said = detail if status < 500 else _UPSTREAM_FAILED
    return _error_payload("server_error", f"upstream {status}: {said}")


def _provider_tls(
    *,
    instance_id: uuid.UUID | None,
    ssl_verify_mode: str | None,
    ssl_ca_bundle_pem: str | None,
    ssl_client_cert_pem: str | None,
    ssl_client_key_pem: str | None,
) -> upstream_tls.UpstreamTls | None:
    if instance_id is None:
        return None
    try:
        return upstream_tls.for_provider(
            ssl_verify_mode=ssl_verify_mode,
            ssl_ca_bundle_pem=ssl_ca_bundle_pem,
            ssl_client_cert_pem=ssl_client_cert_pem,
            ssl_client_key_pem=ssl_client_key_pem,
        )
    except upstream_tls.MachineTlsUnavailableError as exc:
        raise _TlsRefusedError from exc


def _native_kwargs(
    tls: upstream_tls.UpstreamTls | None,
    *,
    provider_type: ProviderType,
    instance_id: uuid.UUID | None,
    ssl_verify_mode: str | None,
    ssl_ca_bundle_pem: str | None,
    ssl_client_cert_pem: str | None,
    ssl_client_key_pem: str | None,
) -> dict[str, Any]:
    """The per-call kwargs for a provider LiteLLM speaks natively, which honour a CA only."""
    if tls is None or provider_type in _OPENAI_SDK_TYPES or instance_id is None:
        return {}
    return build_ssl_kwargs(
        instance_id=instance_id,
        ssl_verify_mode=ssl_verify_mode,
        ssl_ca_bundle_pem=ssl_ca_bundle_pem,
        ssl_client_cert_pem=ssl_client_cert_pem,
        ssl_client_key_pem=ssl_client_key_pem,
    )


def _apply_tls(
    kwargs: dict[str, Any],
    tls: upstream_tls.UpstreamTls | None,
    *,
    provider_type: ProviderType,
    instance_id: uuid.UUID | None,
    native: dict[str, Any],
    whole: bool = False,
) -> None:
    """Give LiteLLM a client that carries *tls*, where it takes one (a *whole* answer's of its own).

    The OpenAI-compatible types get an ``AsyncOpenAI`` over a client made with
    the setting's own SSL context -- the only way the CA and the client
    certificate reach the connection (LiteLLM builds that path's client from
    its globals). The providers LiteLLM speaks natively keep the per-call
    ``ssl_verify`` they honour; a client certificate cannot be presented to
    them, and that is said once.
    """
    if tls is None:
        return
    if provider_type in _OPENAI_SDK_TYPES:
        kwargs["client"] = upstream_tls.clients.openai(
            tls, base_url=str(kwargs.get("api_base") or _OPENAI_DEFAULT_BASE), api_key=kwargs.get("api_key"),
            whole=whole,
        )
        return
    kwargs.update(native)
    if tls.cert_pem and str(provider_type) not in _WARNED_NO_CLIENT_CERT:
        _WARNED_NO_CLIENT_CERT.add(str(provider_type))
        logger.warning(
            "Provider %s (%s) has a client certificate, which LiteLLM cannot present for this "
            "provider type; its CA setting is applied, the certificate is not.",
            instance_id, provider_type,
        )


def _refusal(stream: bool, message: str) -> Any:
    payload = _error_payload("server_error", message)
    if not stream:
        return CompletionResult(status_code=503, payload=payload)

    async def _events() -> AsyncIterator[bytes]:
        yield _sse(payload)
        yield _DONE

    return _events()


class LLMAdapter:
    """Provider-agnostic adapter backed by LiteLLM.

    A streamed chat to a vLLM engine is the exception: given *http_client*, it
    goes straight to the engine (see :meth:`_stream_direct`).
    """

    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        self._http = http_client

    async def completion(
        self,
        *,
        provider_type: ProviderType,
        base_url: str | None,
        api_key_encrypted: str | None,
        litellm_provider: str | None,
        litellm_model: str | None,
        extra_params: dict[str, Any] | None,
        payload: dict[str, Any],
        stream: bool = False,
        instance_id: uuid.UUID | None = None,
        ssl_verify_mode: str | None = None,
        ssl_ca_bundle_pem: str | None = None,
        ssl_client_cert_pem: str | None = None,
        ssl_client_key_pem: str | None = None,
        first_token_timeout_sec: float | None = None,
        cache_salt: str | None = None,
    ) -> CompletionResult | AsyncIterator[Any]:
        """Run a chat completion (streaming or non-streaming).

        Returns ``CompletionResult`` for non-streaming, or an async
        iterator of ``ModelResponse`` chunks for streaming.
        *first_token_timeout_sec* is the model's own wait for a streamed
        reply to start (see :meth:`_stream_direct`).
        *cache_salt* keys the prompt cache of the gateway's own engines
        (``cache_salt.py``); it goes to ``ProviderType.VLLM`` only, and
        replaces any value an instance's extra parameters gave.
        Raises ``GatewayError`` (400) for a request whose fields or
        guided-output schema must not go to a model server as they are
        (``request_fields``, ``request_schemas``).
        """
        model_name = _build_litellm_model_name(
            provider_type=provider_type,
            litellm_provider=litellm_provider,
            litellm_model=litellm_model,
            requested_model=payload.get("model", ""),
        )
        api_key = _resolve_api_key(api_key_encrypted)

        # Build kwargs for litellm.acompletion
        kwargs: dict[str, Any] = {
            "model": model_name,
            "messages": payload.get("messages", []),
            "stream": stream,
        }
        # Resolve the upstream endpoint (api_base + api_key) the same
        # way every other Litellm method does (see :func:`_upstream_kwargs`).
        kwargs.update(
            _upstream_kwargs(
                base_url=base_url,
                api_key=api_key,
                provider_type=provider_type,
            ),
        )

        # Pass through supported OpenAI params
        for key in _OPENAI_PARAMS:
            if key in payload:
                kwargs[key] = payload[key]
        kwargs.update(_reasoning(payload, provider_type))

        # Merge extra_params (custom headers, api_version, etc.)
        extra_headers: dict[str, Any] = {}
        litellm_only: dict[str, Any] = {}
        if extra_params:
            given_headers = extra_params.pop("extra_headers", None)
            if given_headers and isinstance(given_headers, dict):
                kwargs["extra_headers"] = given_headers
                extra_headers = given_headers
            # Remaining params go directly to litellm
            litellm_only = dict(extra_params)
            kwargs.update(extra_params)

        # A TLS setting of the provider's own -- a CA, a client certificate,
        # or the machines' mutual TLS -- goes in as a client made with it
        # (see _apply_tls). Nothing of its own: LiteLLM's global default.
        try:
            tls = _provider_tls(
                instance_id=instance_id,
                ssl_verify_mode=ssl_verify_mode,
                ssl_ca_bundle_pem=ssl_ca_bundle_pem,
                ssl_client_cert_pem=ssl_client_cert_pem,
                ssl_client_key_pem=ssl_client_key_pem,
            )
        except _TlsRefusedError:
            return _refusal(stream, upstream_tls.MACHINE_TLS_NOT_LOADED)  # type: ignore[no-any-return]
        native = _native_kwargs(
            tls, provider_type=provider_type, instance_id=instance_id,
            ssl_verify_mode=ssl_verify_mode,
            ssl_ca_bundle_pem=ssl_ca_bundle_pem,
            ssl_client_cert_pem=ssl_client_cert_pem,
            ssl_client_key_pem=ssl_client_key_pem,
        )

        kwargs["messages"] = _leading_systems_as_one(kwargs["messages"])
        if str(kwargs["model"]) in _SYSTEM_FIRST:
            kwargs["messages"] = _system_first(kwargs["messages"]) or kwargs["messages"]
        kwargs = _remembered_effort(kwargs, str(kwargs["model"]))
        if provider_type in _MAY_BE_VLLM:
            request_fields.check(
                {key: kwargs[key] for key in _DIRECT_BODY_KEYS if key in kwargs and key != "stream"},
                logit_bias_max=request_fields.LOGIT_BIAS_MAX if provider_type == ProviderType.VLLM else None,
            )
        _check_schema_budget(provider_type, kwargs, schema_max_cost=settings.schema_max_cost)
        _add_salt(kwargs, provider_type, cache_salt)

        if stream:
            # Request token usage in the final streaming chunk (OpenAI-compatible).
            kwargs["stream_options"] = {"include_usage": True}
            if self._goes_direct(provider_type, kwargs, tls=tls, litellm_only=litellm_only):
                http = upstream_tls.clients.http(tls) if tls is not None else self._http
                return self._stream_direct(
                    kwargs, extra_headers, http=http, first_token_timeout_sec=first_token_timeout_sec,
                )
            _apply_tls(kwargs, tls, provider_type=provider_type, instance_id=instance_id, native=native)
            return self._stream_completion(**_for_litellm(kwargs, provider_type))

        _apply_tls(
            kwargs, tls, provider_type=provider_type, instance_id=instance_id, native=native, whole=True,
        )
        return await self._whole_answer(_whole_for_litellm(kwargs, provider_type))

    def _goes_direct(
        self,
        provider_type: ProviderType,
        kwargs: dict[str, Any],
        *,
        tls: upstream_tls.UpstreamTls | None,
        litellm_only: dict[str, Any],
    ) -> bool:
        """Whether a streamed chat can skip LiteLLM: vLLM, as a plain OpenAI server.

        Everything LiteLLM would do differently keeps LiteLLM: the default
        outbound CA bundle is a LiteLLM setting, and extra params beyond
        headers are LiteLLM call arguments. Remote OpenAI APIs stay too:
        LiteLLM rewrites some of their parameters per model. A TLS setting of
        the model's own -- the machines' mutual TLS above all -- does not: the
        stream goes over a client made with it.
        """
        if self._http is None or not settings.vllm_direct_stream:
            return False
        if provider_type != ProviderType.VLLM or litellm_only:
            return False
        base = str(kwargs.get("api_base") or "")
        if not base:
            return False
        if tls is not None:
            return True
        return not (base.startswith("https://") and settings.tls_outbound_default_ca_bundle)

    async def _stream_direct(
        self, kwargs: dict[str, Any], extra_headers: dict[str, Any], *, http: httpx.AsyncClient | None = None,
        first_token_timeout_sec: float | None = None,
    ) -> AsyncIterator[bytes]:
        """Stream a chat from vLLM as the engine sends it, event by event.

        Through LiteLLM every token became pydantic objects and was dumped back
        to JSON, and LiteLLM's per-chunk ``async for`` over the OpenAI SDK's
        stream abandoned one async generator per token (each one a
        ``call_soon_threadsafe`` when collected): about 60 % of the gateway's
        CPU at 16 users (py-spy, 2026-09-25). vLLM already sends OpenAI's
        format, so its events go on untouched. They are only re-cut at event
        boundaries: a network read can split one event or carry several, and
        every step after this one -- PII restore, usage, the saved reply --
        reads whole events.

        Two waits: up to *first_token_timeout_sec* (else the gateway's
        default) for the reply to start, then up to ``litellm_request_timeout``
        between events. The engine sends nothing while a request waits in its
        queue, so the first wait is the one a busy model needs to be long.
        """
        client = http or self._http
        assert client is not None  # noqa: S101 - _goes_direct checked it
        url = f"{str(kwargs['api_base']).rstrip('/')}/chat/completions"
        body = {key: value for key, value in kwargs.items() if key in _DIRECT_BODY_KEYS}
        body["model"] = str(kwargs["model"]).removeprefix("openai/")
        headers = {"Authorization": f"Bearer {kwargs.get('api_key') or 'EMPTY'}", **extra_headers}
        first_wait = first_token_timeout_sec or settings.first_token_timeout_sec
        between = settings.litellm_request_timeout
        # The socket may stay silent for the longer of the two; the waits
        # themselves are kept below, around each step.
        timeout = httpx.Timeout(connect=10.0, read=max(first_wait, between), write=10.0, pool=10.0)
        loop = asyncio.get_running_loop()
        closed = False
        tries = 0
        started = False
        try:
            while True:
                starts_by = loop.time() + first_wait
                async with AsyncExitStack() as stack:
                    # Ray Serve sends the headers with the first event, so the
                    # first wait covers both.
                    async with asyncio.timeout_at(starts_by):
                        response = await stack.enter_async_context(
                            client.stream("POST", url, json=body, headers=headers, timeout=timeout),
                        )
                    if response.status_code >= 400:
                        # Read whole for the retry: Ray Serve's 500 puts a traceback first and the template's
                        # refusal after it, past what the log and the client are given.
                        refusal = (await response.aread())[:_REFUSAL_READ].decode("utf-8", errors="replace")
                        detail = refusal[:2000]
                        again = None if tries == _RETRIES else _try_again(
                            response.status_code, refusal, body, str(kwargs["model"]),
                        )
                        if again is not None:
                            # Refused before a byte went to the client: again,
                            # with what was refused changed.
                            body, tries = again, tries + 1
                            continue
                        logger.warning("vLLM refused a streamed chat: %s %s", response.status_code, detail)
                        yield _sse(_engine_refusal(response.status_code, detail, refusal))
                        yield _DONE
                        return
                    events = await stack.enter_async_context(aclosing(_whole_events(response)))
                    while True:
                        # Only the wait for the next event is timed, never the
                        # yield: the caller's time is its own.
                        try:
                            if started:
                                async with asyncio.timeout(between):
                                    event = await anext(events)
                            else:
                                async with asyncio.timeout_at(starts_by):
                                    event = await anext(events)
                        except StopAsyncIteration:
                            break
                        started = True
                        yield f"{event}\n\n".encode()
                        if _is_done(event):
                            closed = True
                            break
                break
        except (TimeoutError, httpx.ReadTimeout):
            # Said as what it is, so the person whose reply failed knows whether
            # to try again (a busy model) or to report it (one that went quiet).
            if started:
                message = f"The model stopped sending its reply for {between:g} s."
            else:
                message = f"The model did not start its reply within {first_wait:g} s; it may be busy."
            logger.warning("Direct vLLM stream timed out: %s", message)
            yield _sse(_error_payload("server_error", message))
            yield _DONE
            return
        except (httpx.HTTPError, ssl.SSLError):
            # A TLS alert after the handshake -- a proxy refusing this client's
            # certificate, under TLS 1.3 -- arrives on the first read, unmapped.
            logger.exception("Direct vLLM stream failed")
            yield _sse(_error_payload("server_error", _UPSTREAM_FAILED))
            yield _DONE
            return
        if not closed:
            yield _DONE

    async def _whole_answer(self, kwargs: dict[str, Any]) -> CompletionResult:
        """A chat that is not streamed, sent again after a refusal one change may cure (see _try_again)."""
        result = await self._non_stream_completion(**kwargs)
        for _ in range(_RETRIES):
            again = None if result.status_code < 400 else _try_again(
                result.status_code, json.dumps(result.payload), kwargs, str(kwargs["model"]),
            )
            if again is None:
                break
            kwargs = again
            result = await self._non_stream_completion(**kwargs)
        return result

    async def _non_stream_completion(self, **kwargs: Any) -> CompletionResult:  # noqa: PLR0911 - one per failure
        """Execute a non-streaming completion.

        The whole answer has to be written before a byte comes back, so the wait is the one for a whole
        answer, not LiteLLM's 60 s: a model that thinks first ran past it on drafting a skill, and LiteLLM
        gave up and asked again, three times.
        """
        kwargs.setdefault("timeout", settings.non_stream_timeout_sec)
        try:
            response = await _whole_tries(kwargs)
            # LiteLLM returns a ModelResponse — convert to dict
            payload = response.model_dump()  # type: ignore[union-attr]
            return CompletionResult(status_code=200, payload=payload)
        except _PROVIDER_REFUSED as exc:
            return _provider_refused_result(exc)
        except litellm.exceptions.RateLimitError as exc:
            return CompletionResult(
                status_code=429,
                payload=_error_payload("rate_limit_error", str(exc)),
            )
        except litellm.exceptions.BadRequestError as exc:
            return CompletionResult(
                status_code=400,
                payload=(
                    _overflow(exc) if is_context_overflow(exc)
                    else _error_payload("invalid_request_error", str(exc))
                ),
            )
        except litellm.exceptions.InternalServerError as exc:
            return _internal_error_result(exc)
        except litellm.exceptions.Timeout:
            waited = kwargs["timeout"]
            logger.warning("A whole answer was not done within %g s", waited)
            return CompletionResult(
                status_code=504,
                payload=_error_payload(
                    "server_error",
                    f"The model did not finish its answer within {waited:g} s. A long answer comes through "
                    "when it is streamed (stream: true).",
                    code="upstream_timeout",
                ),
            )
        except Exception:
            logger.exception("LiteLLM completion failed")
            return CompletionResult(
                status_code=502,
                payload=_error_payload("server_error", _UPSTREAM_FAILED),
            )

    async def _stream_completion(self, **kwargs: Any) -> AsyncIterator[bytes]:
        """Execute a streaming completion, yielding SSE-encoded bytes."""
        try:
            tries = 0
            while True:
                try:
                    response = await litellm.acompletion(**kwargs)
                    break
                except _MAY_GO_AGAIN as refused:
                    status = 400 if isinstance(refused, litellm.exceptions.BadRequestError) else 500
                    again = None if tries == _RETRIES else _try_again(
                        status, str(refused), kwargs, str(kwargs["model"]),
                    )
                    if again is None:
                        raise
                    kwargs, tries = again, tries + 1
        except Exception as exc:
            # Pre-stream failure — yield the error as an SSE event so the
            # client receives a structured error instead of a broken stream.
            # A refusal of the request (context length, ...) is said as it is.
            logger.exception("LiteLLM streaming failed (pre-stream)")
            error_data = _failure(exc)
            yield f"data: {json.dumps(error_data)}\n\n".encode()
            yield b"data: [DONE]\n\n"
            return

        try:
            async for chunk in response:  # type: ignore[union-attr]
                data = openai_chunk(chunk.model_dump())  # type: ignore[union-attr]
                yield f"data: {json.dumps(data)}\n\n".encode()
            yield b"data: [DONE]\n\n"
        except Exception:
            logger.exception("LiteLLM streaming failed (mid-stream)")
            error_data = _error_payload("server_error", _UPSTREAM_FAILED)
            yield f"data: {json.dumps(error_data)}\n\n".encode()
            yield b"data: [DONE]\n\n"

    async def embedding(
        self,
        *,
        provider_type: ProviderType,
        base_url: str | None,
        api_key_encrypted: str | None,
        litellm_provider: str | None,
        litellm_model: str | None,
        extra_params: dict[str, Any] | None,
        payload: dict[str, Any],
        instance_id: uuid.UUID | None = None,
        ssl_verify_mode: str | None = None,
        ssl_ca_bundle_pem: str | None = None,
        ssl_client_cert_pem: str | None = None,
        ssl_client_key_pem: str | None = None,
        cache_salt: str | None = None,
    ) -> CompletionResult:
        """Run an embedding request.

        *cache_salt* keys the prompt cache as for a chat (see :meth:`completion`): an embedding model on
        vLLM may cache the start of its input too.
        """
        model_name = _build_litellm_model_name(
            provider_type=provider_type,
            litellm_provider=litellm_provider,
            litellm_model=litellm_model,
            requested_model=payload.get("model", ""),
        )
        api_key = _resolve_api_key(api_key_encrypted)

        kwargs: dict[str, Any] = {
            "model": model_name,
            "input": payload.get("input", ""),
        }
        # Same upstream resolution as completion(): embeddings on a
        # proxied OpenAI-compatible server need the identical /v1 and
        # api_key handling as the chat path.
        kwargs.update(
            _upstream_kwargs(
                base_url=base_url,
                api_key=api_key,
                provider_type=provider_type,
            ),
        )
        if extra_params:
            kwargs.update(extra_params)
        if provider_type == ProviderType.VLLM and cache_salt:
            # As vLLM's own field through LiteLLM (see _for_litellm); the gateway's salt wins.
            kwargs.pop(_CACHE_SALT, None)
            given = kwargs.get("extra_body")
            kwargs["extra_body"] = {**(given if isinstance(given, dict) else {}), _CACHE_SALT: cache_salt}

        try:
            tls = _provider_tls(
                instance_id=instance_id,
                ssl_verify_mode=ssl_verify_mode,
                ssl_ca_bundle_pem=ssl_ca_bundle_pem,
                ssl_client_cert_pem=ssl_client_cert_pem,
                ssl_client_key_pem=ssl_client_key_pem,
            )
        except _TlsRefusedError:
            return CompletionResult(
                status_code=503, payload=_error_payload("server_error", upstream_tls.MACHINE_TLS_NOT_LOADED),
            )
        native = _native_kwargs(
            tls, provider_type=provider_type, instance_id=instance_id,
            ssl_verify_mode=ssl_verify_mode,
            ssl_ca_bundle_pem=ssl_ca_bundle_pem,
            ssl_client_cert_pem=ssl_client_cert_pem,
            ssl_client_key_pem=ssl_client_key_pem,
        )
        _apply_tls(kwargs, tls, provider_type=provider_type, instance_id=instance_id, native=native)

        # No vLLM refuses the salt on an embedding (cache_salt.py): a refusal that names it is passed on,
        # and the request is not sent without it (ASVS 5.0 V8.2.2).
        return await self._embed(kwargs)

    async def _embed(self, kwargs: dict[str, Any]) -> CompletionResult:
        """One embedding request through LiteLLM, its failures as results."""
        # The same mapping as a completion's: an embeddings request to a model
        # that cannot embed is the caller's mistake (400), not a gateway fault
        # (502), which is what it was reported as.
        try:
            response = await litellm.aembedding(**kwargs)
            return CompletionResult(
                status_code=200,
                payload=response.model_dump(),  # type: ignore[union-attr]
            )
        except _PROVIDER_REFUSED as exc:
            return _provider_refused_result(exc)
        except litellm.exceptions.RateLimitError as exc:
            return CompletionResult(status_code=429, payload=_error_payload("rate_limit_error", str(exc)))
        except litellm.exceptions.BadRequestError as exc:
            return CompletionResult(status_code=400, payload=_error_payload("invalid_request_error", str(exc)))
        except Exception:
            logger.exception("LiteLLM embedding failed")
            return CompletionResult(
                status_code=502,
                payload=_error_payload("server_error", _UPSTREAM_FAILED),
            )


    async def image_generation(
        self,
        *,
        provider_type: ProviderType,
        base_url: str | None,
        api_key_encrypted: str | None,
        litellm_provider: str | None,
        litellm_model: str | None,
        extra_params: dict[str, Any] | None,
        payload: dict[str, Any],
        instance_id: uuid.UUID | None = None,
        ssl_verify_mode: str | None = None,
        ssl_ca_bundle_pem: str | None = None,
        ssl_client_cert_pem: str | None = None,
        ssl_client_key_pem: str | None = None,
    ) -> CompletionResult:
        """Make pictures from a prompt: an OpenAI ``/v1/images/generations``, answered as ``b64_json``.

        A local image server (vLLM-Omni, Fadenstack's own image app) takes the OpenAI shape and the
        diffusion settings beside it (steps, guidance, seed, negative prompt), which go as the body's
        extra fields. Pictures come back in the answer, never as links to fetch.
        """
        model_name = _build_litellm_model_name(
            provider_type=provider_type,
            litellm_provider=litellm_provider,
            litellm_model=litellm_model,
            requested_model=payload.get("model", ""),
        )
        kwargs: dict[str, Any] = {
            "model": model_name,
            "prompt": payload.get("prompt", ""),
        }
        if provider_type not in _LOCAL_ENGINES:
            # A remote provider is asked for the pictures themselves, not links; the ones that
            # always answer that way (gpt-image) refuse the setting, so it is dropped for them.
            # A local image server answers b64_json anyway, and LiteLLM refuses the setting
            # for any model name OpenAI does not have -- every local one.
            kwargs["response_format"] = "b64_json"
            kwargs["drop_params"] = True
        for key in ("size", "n", "quality", "style"):
            if payload.get(key) is not None:
                kwargs[key] = payload[key]
        diffusion = {
            k: payload[k]
            for k in ("negative_prompt", "num_inference_steps", "guidance_scale", "seed")
            if payload.get(k) is not None
        }
        if diffusion:
            kwargs["extra_body"] = diffusion
        kwargs.update(
            _upstream_kwargs(
                base_url=base_url,
                api_key=_resolve_api_key(api_key_encrypted),
                provider_type=provider_type,
            ),
        )
        if extra_params:
            kwargs.update(extra_params)
        try:
            tls = _provider_tls(
                instance_id=instance_id,
                ssl_verify_mode=ssl_verify_mode,
                ssl_ca_bundle_pem=ssl_ca_bundle_pem,
                ssl_client_cert_pem=ssl_client_cert_pem,
                ssl_client_key_pem=ssl_client_key_pem,
            )
        except _TlsRefusedError:
            return CompletionResult(
                status_code=503, payload=_error_payload("server_error", upstream_tls.MACHINE_TLS_NOT_LOADED),
            )
        native = _native_kwargs(
            tls, provider_type=provider_type, instance_id=instance_id,
            ssl_verify_mode=ssl_verify_mode,
            ssl_ca_bundle_pem=ssl_ca_bundle_pem,
            ssl_client_cert_pem=ssl_client_cert_pem,
            ssl_client_key_pem=ssl_client_key_pem,
        )
        _apply_tls(kwargs, tls, provider_type=provider_type, instance_id=instance_id, native=native)
        try:
            response = await litellm.aimage_generation(**kwargs)
            return CompletionResult(status_code=200, payload=response.model_dump())  # type: ignore[union-attr]
        except _PROVIDER_REFUSED as exc:
            return _provider_refused_result(exc)
        except litellm.exceptions.RateLimitError as exc:
            return CompletionResult(status_code=429, payload=_error_payload("rate_limit_error", str(exc)))
        except litellm.exceptions.BadRequestError as exc:
            return CompletionResult(
                status_code=400, payload=_error_payload("invalid_request_error", str(exc)),
            )
        except Exception:
            logger.exception("LiteLLM image generation failed")
            return CompletionResult(status_code=502, payload=_error_payload("server_error", _UPSTREAM_FAILED))

    async def rerank(
        self,
        *,
        provider_type: ProviderType,
        base_url: str | None,
        api_key_encrypted: str | None,
        litellm_provider: str | None,
        litellm_model: str | None,
        extra_params: dict[str, Any] | None,
        requested_model: str,
        query: str,
        documents: list[str],
        top_n: int | None = None,
        instance_id: uuid.UUID | None = None,
        ssl_verify_mode: str | None = None,
        ssl_ca_bundle_pem: str | None = None,
        ssl_client_cert_pem: str | None = None,
        ssl_client_key_pem: str | None = None,
        cache_salt: str | None = None,
    ) -> CompletionResult:
        """Score *documents* against *query*: ``results`` of ``index`` and ``relevance_score``.

        *cache_salt* keys the prompt cache as for a chat (see :meth:`completion`), on vLLM only: a
        reranking model there may cache the start of what it scores.

        Local engines and OpenAI-compatible servers serve the Cohere / Jina
        shape at ``/v1/rerank`` (vLLM, llama.cpp, Infinity), which LiteLLM
        reaches as ``hosted_vllm``; its ``openai`` provider, which chat and
        embeddings use, has no rerank. A remote API goes by its own provider
        (``cohere``, ``jina_ai``, ...). The documents are not asked back: the
        gateway has them, as the client sent them.
        """
        model = litellm_model or requested_model
        if provider_type in _RERANK_AS_VLLM and not litellm_provider:
            model_name = f"hosted_vllm/{model}"
        else:
            model_name = _build_litellm_model_name(
                provider_type=provider_type,
                litellm_provider=litellm_provider,
                litellm_model=litellm_model,
                requested_model=requested_model,
            )
        kwargs: dict[str, Any] = {
            "model": model_name,
            "query": query,
            "documents": documents,
            "return_documents": False,
        }
        if top_n is not None:
            kwargs["top_n"] = top_n
        kwargs.update(
            _upstream_kwargs(
                base_url=base_url,
                api_key=_resolve_api_key(api_key_encrypted),
                provider_type=provider_type,
            ),
        )
        if extra_params:
            kwargs.update(extra_params)
        try:
            tls = _provider_tls(
                instance_id=instance_id,
                ssl_verify_mode=ssl_verify_mode,
                ssl_ca_bundle_pem=ssl_ca_bundle_pem,
                ssl_client_cert_pem=ssl_client_cert_pem,
                ssl_client_key_pem=ssl_client_key_pem,
            )
        except _TlsRefusedError:
            return CompletionResult(
                status_code=503, payload=_error_payload("server_error", upstream_tls.MACHINE_TLS_NOT_LOADED),
            )
        if tls is not None:
            # Rerank goes through LiteLLM's own HTTP handler for every
            # provider, and that takes a ready-made one.
            kwargs["client"] = upstream_tls.clients.handler(tls)
        if not (provider_type == ProviderType.VLLM and model_name.startswith("hosted_vllm/") and cache_salt):
            return await self._rerank(kwargs)
        from litellm.llms.custom_httpx import http_handler  # noqa: PLC0415 - as upstream_tls: on first use

        inner = kwargs.get("client") or http_handler.get_async_httpx_client(
            llm_provider=litellm.LlmProviders("hosted_vllm"),
        )
        # As an embedding's: a refusal is passed on, and the rerank is not sent without the salt.
        return await self._rerank({**kwargs, "client": _salted_rerank()(inner, cache_salt)})

    async def _rerank(self, kwargs: dict[str, Any]) -> CompletionResult:
        """One rerank request through LiteLLM, its failures as results."""
        try:
            response = await litellm.arerank(**kwargs)
            return CompletionResult(status_code=200, payload=response.model_dump())  # type: ignore[union-attr]
        except _PROVIDER_REFUSED as exc:
            return _provider_refused_result(exc)
        except litellm.exceptions.RateLimitError as exc:
            return CompletionResult(status_code=429, payload=_error_payload("rate_limit_error", str(exc)))
        except litellm.exceptions.BadRequestError as exc:
            return CompletionResult(status_code=400, payload=_error_payload("invalid_request_error", str(exc)))
        except Exception:
            logger.exception("LiteLLM rerank failed")
            return CompletionResult(status_code=502, payload=_error_payload("server_error", _UPSTREAM_FAILED))


@lru_cache(maxsize=1)
def _salted_rerank() -> type[Any]:
    """The class of LiteLLM's HTTP handler for a vLLM rerank, with the cache salt added to the body it posts.

    LiteLLM builds that body from fixed fields (``HostedVLLMRerankConfig``) and drops any other, so the salt
    cannot go in as a parameter. LiteLLM posts the body through the handler it is given, and this one adds
    the salt and hands the body on to *inner*. It has no connection of its own: *inner* is the TLS
    setting's handler or LiteLLM's shared one, and stays open. Made on first use, as LiteLLM's HTTP module
    is imported only then (``upstream_tls.handler`` does the same).
    """
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler  # noqa: PLC0415

    class SaltedRerank(AsyncHTTPHandler):
        # No super().__init__(): it would make a client of its own.
        def __init__(self, inner: AsyncHTTPHandler, salt: str) -> None:
            self._inner = inner
            self._salt = salt

        def __del__(self) -> None:
            """Nothing to close: the connection is *inner*'s."""

        async def post(self, url: str, data: Any = None, **kwargs: Any) -> httpx.Response:  # type: ignore[override]
            """*inner*'s post, with the salt in the JSON body; refused when the body cannot take it."""
            salted = False
            if isinstance(data, (str, bytes)):
                body = json.loads(data)
                if isinstance(body, dict):
                    data, salted = json.dumps({**body, _CACHE_SALT: self._salt}), True
            given = kwargs.get("json")
            if isinstance(given, dict):
                kwargs["json"], salted = {**given, _CACHE_SALT: self._salt}, True
            if not salted:
                # LiteLLM posts the body another way now: no rerank goes out without its salt.
                raise RuntimeError("the rerank body could not take the cache salt")
            return await self._inner.post(url, data=data, **kwargs)

    return SaltedRerank


#: Providers whose rerank API is the Cohere / Jina shape at ``/v1/rerank``.
_RERANK_AS_VLLM = (
    ProviderType.VLLM,
    ProviderType.LLAMACPP,
    ProviderType.REMOTE_OPENAI,
    ProviderType.REMOTE_CUSTOM,
)


#: An HTML page inside an error: a web server answered instead of the model.
_HTML_PAGE = re.compile(r"(?:<!doctype[^>]*>\s*)?<html\b.*?(?:</html>|\Z)", re.IGNORECASE | re.DOTALL)
_HTML_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HTML_TAG = re.compile(r"<[^>]+>")


def _readable(message: str) -> str:
    """*message* with any HTML page in it replaced by the page's title (or its text).

    A web server in front of a model -- the machines' model-TLS proxy, a
    remote provider's edge -- answers an error with a page, and the chat
    showed its markup: "upstream 400: <html> <head><title>400 The plain HTTP
    request was sent to HTTPS port</title>..." (11 October 2026).
    """
    def page_title(page: re.Match[str]) -> str:
        found = _HTML_TITLE.search(page.group(0))
        text = found.group(1) if found else _HTML_TAG.sub(" ", page.group(0))
        return " ".join(html.unescape(text).split())

    return _HTML_PAGE.sub(page_title, message).strip()


def _error_payload(error_type: str, message: str, *, code: str | None = None) -> dict[str, Any]:
    return {
        "error": {
            "type": error_type,
            "message": _readable(message),
            "param": None,
            "code": code or error_type,
        },
    }
