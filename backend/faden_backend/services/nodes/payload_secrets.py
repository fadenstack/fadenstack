"""Secrets in a command's payload: sealed where the command is stored, opened only for its machine.

A model's engine settings travel to the machine in its command (``RUN_SERVE_APP``): with the provenance module
on, they hold the installation's text watermark key (``engine_kwargs.watermark_config.key``,
``services/provenance/watermark.py``). Stored as it came, it sat in plain text in the command's row, and the
console's command pages -- readable by the viewer and operator roles, which see no secret anywhere else --
returned it. Now:

- :func:`seal` replaces the key with ``key_sealed`` (the settings key's encryption, as a takeover's cluster
  token is sealed) before the command is stored;
- :func:`for_machine` opens it again only for the payload sent to the machine (the dispatch, signed there);
- :func:`for_people` shows ``key_sealed`` (and a key stored in plain text before this) as ``"sealed"``.

A machine's answers can hold the key too: a cluster's description (``DESCRIBE_RAY_CLUSTER``,
``agent/faden_agent/ray/inspect.py``) lists each app's engine settings as Serve runs them, and its check
of a candidate lists where the two differ, values included. Nothing in an answer goes back to a machine,
so :func:`without_keys` takes the key out of it -- the result, its events and every view of them -- rather
than sealing it. Text can carry it too (an error that quotes the machine's output). Any of the
installation's keys reads :data:`HIDDEN` wherever it stands. In free text (:data:`_TEXT_FIELDS`), so
do a run of twelve or more digits and the digits that open a quoted end of output, which may be the
rest of a key cut off before them. These two rules do not look at the keys: what they hide says
nothing about a key. The check itself compares the full settings on the machine before it answers,
so a different key still reads as a difference. ASVS 5.0 V8.2.2, V14.2.6.
"""

from __future__ import annotations

import re
from typing import Any

#: The engine setting that holds a key.
WATERMARK = "watermark_config"
SEALED = "key_sealed"
SHOWN = "sealed"
#: What a key taken out of a check's difference reads as: that it differs, never its value.
HIDDEN = "hidden"
_KEYS = ("key", SEALED)
#: In free text, a run of digits as long as most of a key (a key has up to 20), whichever key it is.
_LONG = re.compile(r"\d{12,}")
#: The agent quotes the end of a command's output after ``(exit <code>): ``
#: (``agent/faden_agent/ray/manager.py``); digits that open it may be the rest of a cut-off key.
_CUT = re.compile(r"(\(exit -?\d+\): )\d+")
#: Where a machine's answer carries free text, such as an error that quotes the end of a command's
#: output. Only there do the two rules above apply: elsewhere a run of digits is a time, a size or
#: part of a digest, which the server reads back.
_TEXT_FIELDS = frozenset({
    "detail", "error", "error_message", "errors", "last_error", "line", "lines", "logs", "message",
    "output", "reason", "stderr", "stdout", "token_error",
})


def _walk(value: Any, change: Any) -> Any:
    if isinstance(value, dict):
        out = {k: _walk(v, change) for k, v in value.items()}
        config = out.get(WATERMARK)
        if isinstance(config, dict):
            out[WATERMARK] = change(dict(config))
        return out
    if isinstance(value, list):
        return [_walk(v, change) for v in value]
    return value


def seal(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """*payload* with every watermark key sealed; unchanged when it holds none."""
    from faden_backend.services.inference.drivers.ray.secrets import seal_token  # noqa: PLC0415

    def sealed(config: dict[str, Any]) -> dict[str, Any]:
        if "key" in config:
            config[SEALED] = seal_token(str(config.pop("key")))
        return config

    return _walk(payload, sealed) if payload else payload


def for_machine(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """*payload* as the machine needs it: every sealed watermark key opened (the integer vLLM takes)."""
    from faden_backend.services.inference.drivers.ray.secrets import unseal_token  # noqa: PLC0415

    def opened(config: dict[str, Any]) -> dict[str, Any]:
        if SEALED in config:
            plain = unseal_token(str(config.pop(SEALED)))
            if plain is not None and plain.isdigit():
                config["key"] = int(plain)
        return config

    return _walk(payload, opened) if payload else payload


def for_people(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """*payload* as the console and the API show it: no watermark key, sealed or plain."""

    def shown(config: dict[str, Any]) -> dict[str, Any]:
        for name in ("key", SEALED):
            if name in config:
                config[name] = SHOWN
        return config

    return _walk(payload, shown) if payload else payload


def without_watermark_keys(value: Any, *, watermark_config: bool = False) -> Any:
    """*value* with ``key`` and ``key_sealed`` left out of every ``watermark_config``, the rest as it was."""
    if isinstance(value, dict):
        return {
            name: without_watermark_keys(item, watermark_config=name == WATERMARK)
            for name, item in value.items()
            if not watermark_config or name not in _KEYS
        }
    if isinstance(value, (list, tuple)):
        return [without_watermark_keys(item) for item in value]
    return value


def _hidden(rest: list[str], value: Any) -> Any:
    """A value of a check's difference at ``watermark_config`` + *rest*, without the key."""
    if value is None or isinstance(value, bool):
        return value  # absent, or switched off: no key in it
    if rest:
        return HIDDEN if rest[0] in _KEYS else value
    if isinstance(value, dict):
        return {name: item for name, item in value.items() if name not in _KEYS}
    return HIDDEN  # the setting written as text, which may hold the key


def _hide_in_differences(value: Any) -> Any:
    if isinstance(value, dict):
        out = {name: _hide_in_differences(item) for name, item in value.items()}
        path = out.get("path")
        if isinstance(path, str) and ("running" in out or "candidate" in out):
            # One difference of a check (``inspect.py``): {"path", "running", "candidate"}.
            segments = path.split(".")
            if WATERMARK in segments:
                rest = segments[segments.index(WATERMARK) + 1:]
                for side in ("running", "candidate"):
                    if side in out:
                        out[side] = _hidden(rest, out[side])
        return out
    if isinstance(value, (list, tuple)):
        return [_hide_in_differences(item) for item in value]
    return value


def secret_digits() -> tuple[str, ...]:
    """The installation's text watermark keys, as digits, as configured.

    With the provenance module off too: a model started before keeps its key until it restarts.
    A part that is not ``<version>:<whole number>`` is left out.
    """
    from faden_backend.settings import settings  # noqa: PLC0415

    found = []
    for part in (settings.provenance_watermark_keys or "").split(","):
        _version, _, key = part.partition(":")
        if key.strip().isdigit():
            found.append(str(int(key.strip())))
    return tuple(found)


def _hidden_in_text(text: str, digits: tuple[str, ...], *, free: bool) -> str:
    for key in digits:
        text = text.replace(key, HIDDEN)
    if free:
        text = _LONG.sub(HIDDEN, _CUT.sub(rf"\g<1>{HIDDEN}", text))
    return text


def _hidden_values(value: Any, digits: tuple[str, ...], *, text: bool) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return HIDDEN if str(value) in digits else value
    if isinstance(value, str):
        return _hidden_in_text(value, digits, free=text)
    if isinstance(value, dict):
        return {name: _hidden_values(item, digits, text=name in _TEXT_FIELDS) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_hidden_values(item, digits, text=text) for item in value]
    return value


def without_keys(value: Any, digits: tuple[str, ...] | None = None) -> Any:
    """A machine's answer, an event that carries one, or a text, with no watermark key in it.

    Engine settings keep everything but the key; where a check found the keys differ, its
    difference says so with :data:`HIDDEN` on each side that had one. Any of the installation's
    keys (*digits*, else :func:`secret_digits`) left anywhere else, as a number or in a text,
    reads :data:`HIDDEN` too. In free text (*value* itself when it is a text, or a field named in
    :data:`_TEXT_FIELDS`) so do a run of twelve or more digits and the digits that open a quoted
    end of output.
    """
    if not value:
        return value
    stripped = without_watermark_keys(_hide_in_differences(value))
    digits = secret_digits() if digits is None else digits
    return _hidden_values(stripped, digits, text=True)
