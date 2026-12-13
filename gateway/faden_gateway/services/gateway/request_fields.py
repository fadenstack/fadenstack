"""Limits on a chat request's fields, checked before they go on to a model server.

The gateway passes OpenAI's chat parameters on as they came. This module first holds them to fixed limits,
so one request cannot make a model server do work out of proportion to its size. ASVS 5.0 V2.2.1 (validate
input to logical limits), V15.2.2 (defend availability against time-consuming functionality).

What it holds to a limit:

* each field beside the messages, and the names in the messages (a role, a tool's name, a call's id, the
  type of a part);
* a message whose form is not a chat message's;
* fields that do not go together (``tool_choice`` without ``tools``).

A chat's own text is not limited: a question, a document or a tool's answer may be as long as it likes.
``logit_bias`` also has a limit on its number of entries, for the gateway's own engines.

Runs where a request leaves (``LLMAdapter.completion``), over the messages, tools and schemas the gateway
added as well as the client's own: a chat's history, a tool round's answers, the tools of an MCP server.
What is refused gets a 400 that names the field and never quotes its content.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from faden_gateway.services.gateway.errors import GatewayError

#: How much of a field may be written as long paths: for each path, its parts times its characters, added
#: up. The paths of a list of 3,000 source files come to about 370,000.
PATHS_MAX = 500_000
#: How much of a field may be written as runs of blanks: for each run, its length squared, added up. One run
#: may then be about 3,100 characters long.
BLANKS_MAX = 10_000_000
#: The most tokens ``logit_bias`` may name.
LOGIT_BIAS_MAX = 1024

#: A path of two parts or more. Possessive, so a long text without one is read once, not from every position.
_PATH = re.compile(r"(?:/[\w\-\u0080-\U0010ffff]++){2,}+")
#: A run of blanks.
_BLANKS = re.compile(r"\s+")
_ROLES = frozenset({"system", "developer", "user", "assistant", "tool"})
_CHOICES = frozenset({"auto", "required"})
_FORMATS = frozenset({"text", "json_object", "json_schema"})


def paths(text: str) -> int:
    """What the paths in *text* come to (:data:`PATHS_MAX`); reads the text once."""
    if text.count("/") < 2:  # a path has two parts
        return 0
    return sum(found.group().count("/") * len(found.group()) for found in _PATH.finditer(text))


def blanks(text: str) -> int:
    """What the runs of blanks in *text* come to (:data:`BLANKS_MAX`): each run's length squared, added up."""
    return sum((found.end() - found.start()) ** 2 for found in _BLANKS.finditer(text))


def _texts(value: Any) -> Iterator[str]:
    """Every text in *value*, the keys too. Without recursion: a schema may be nested deeply."""
    left = [value]
    while left:
        item = left.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            left.extend(item.keys())
            left.extend(item.values())
        elif isinstance(item, list | tuple):
            left.extend(item)


def _too_much(value: Any) -> bool:
    """Whether the texts in *value* hold more long paths or more runs of blanks than a field may."""
    path_total = blank_total = 0
    for text in _texts(value):
        path_total += paths(text)
        blank_total += blanks(text)
        if path_total > PATHS_MAX or blank_total > BLANKS_MAX:
            return True
    return False


def _names(messages: Any) -> Iterator[Any]:
    """What a fitting message holds besides its text: names and ids."""
    for message in messages if isinstance(messages, list) else ():
        if not isinstance(message, dict):
            continue
        yield from (message.get(key) for key in ("role", "name", "tool_call_id"))
        content = message.get("content")
        if isinstance(content, list):
            yield from (part.get("type") for part in content if isinstance(part, dict))
        calls = message.get("tool_calls")
        for call in calls if isinstance(calls, list) else ():
            if isinstance(call, dict):
                function = call.get("function")
                yield from (call.get("id"), call.get("type"))
                yield function.get("name") if isinstance(function, dict) else None


def _call_fits(call: Any) -> bool:
    """A tool call as an assistant's message holds it: an id, a name, the arguments as text."""
    if not isinstance(call, dict) or call.get("type") != "function" or not isinstance(call.get("id"), str):
        return False
    function = call.get("function")
    return (
        isinstance(function, dict)
        and isinstance(function.get("name"), str)
        and isinstance(function.get("arguments"), str)
    )


def _content_fits(message: dict[str, Any]) -> bool:
    content, role = message.get("content"), message["role"]
    if content is None:
        # Only an assistant's message may be without text; null calls beside it are one fault too many.
        return role == "assistant" and message.get("tool_calls", ()) is not None
    if isinstance(content, str):
        return True
    if not isinstance(content, list) or not all(isinstance(part, dict) for part in content):
        return False
    return role in _ROLES or all(
        part.get("type") == "text" and isinstance(part.get("text"), str) for part in content
    )


def _message_fits(message: Any) -> bool:
    """Whether vLLM takes *message* as a chat message; at least as strict as its own types are.

    A form this does not know counts as one that does not fit. That refuses nothing by itself.
    """
    if not isinstance(message, dict) or not isinstance(message.get("role"), str):
        return False
    if not isinstance(message.get("name", ""), str):
        return False
    text_or_none = ("tool_call_id", "reasoning", "reasoning_content", "refusal", "task")
    optional = (message.get(key) for key in text_or_none)
    if not all(value is None or isinstance(value, str) for value in optional):
        return False
    if any(message.get(key) is not None for key in ("audio", "function_call", "tools")):
        return False
    calls = message.get("tool_calls")
    if calls is not None and not (isinstance(calls, list) and all(map(_call_fits, calls))):
        return False
    return _content_fits(message)


def _tools_misfit(tools: Any, choice: Any) -> str | None:
    """The field that is wrong with a request's tools and its choice of them, or None."""
    if tools == []:
        return "tools"
    if choice is None or choice == "none":
        return None
    if not isinstance(tools, list):
        return "tool_choice"
    functions = [tool.get("function") if isinstance(tool, dict) else None for tool in tools]
    names = [function.get("name") if isinstance(function, dict) else None for function in functions]
    if not all(isinstance(name, str) for name in names):
        return "tools"
    if isinstance(choice, str):
        return None if choice in _CHOICES else "tool_choice"
    function = choice.get("function") if isinstance(choice, dict) else None
    named = function.get("name") if isinstance(function, dict) else None
    return None if isinstance(named, str) and named in names else "tool_choice"


def _misfit(request: dict[str, Any]) -> str | None:
    """The first field that does not go with the others."""
    if (wrong := _tools_misfit(request.get("tools"), request.get("tool_choice"))) is not None:
        return wrong
    wanted = request.get("response_format")
    if wanted is None:
        return None
    kind = wanted.get("type") if isinstance(wanted, dict) else None
    # A structural tag fits or not by rules of vLLM's grammar library, which are not repeated here.
    if not isinstance(kind, str) or kind not in _FORMATS:
        return "response_format"
    return "response_format" if kind == "json_schema" and wanted.get("json_schema") is None else None


def _refused(field: str, message: str) -> GatewayError:
    return GatewayError(
        status_code=400, message=f"{field}: {message}", error_type="invalid_request_error",
        code="field_not_accepted", param=field,
    )


_TOO_MANY = (
    "too much of it is written as long paths (like /a/b/c) or long runs of blanks. Shorten it and send the "
    "request again."
)
_FAULTY = (
    "it does not have the form of a chat request, and the text that comes with it holds too many long paths "
    "(like /a/b/c) or long runs of blanks. Correct it and send the request again."
)
_FAULTY_MESSAGE = (
    "one of them does not have the form of a chat message, and its text holds too many long paths "
    "(like /a/b/c) or long runs of blanks. Correct it and send the request again."
)


def check(request: dict[str, Any], *, logit_bias_max: int | None = None) -> None:
    """Raise a 400 for a *request* whose fields are past what this module allows; see the module.

    *request* is what leaves: ``messages`` and the parameters beside them, by name.
    """
    bias = request.get("logit_bias")
    if logit_bias_max is not None and isinstance(bias, dict | list) and len(bias) > logit_bias_max:
        raise _refused("logit_bias", f"it may name at most {logit_bias_max} tokens.")
    for field, value in request.items():
        if field != "messages" and _too_much(value):
            raise _refused(field, _TOO_MANY)
    messages = request.get("messages")
    if _too_much(list(_names(messages))):
        raise _refused("messages", _TOO_MANY)
    # Which message is not said: the gateway added some of its own, so the client would count differently.
    unfit = [m for m in messages if not _message_fits(m)] if isinstance(messages, list) else messages
    if _too_much(unfit):
        raise _refused("messages", _FAULTY_MESSAGE)
    if (field := _misfit(request)) is not None and _too_much(list(request.values())):
        raise _refused(field, _FAULTY)
