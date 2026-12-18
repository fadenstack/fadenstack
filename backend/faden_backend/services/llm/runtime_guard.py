"""What a container runtime's settings may hold, and who may set it.

A runtime on Local Docker or on a machine runs a container: the image its
settings name, with a vLLM command line built from ``engine_args`` and
``extra_args``, or (on a machine) the command in ``command``
(``adapters/vllm.py`` here, ``runtime_manager.py`` in the machine's agent).
The permission to create and change runtimes (``llm.runtimes``) is not the
administrator right, so the rule for a deployment's engine settings applies
here too (``inference/engine_guard.py``): what runs code, imports a class,
reads files outside the model store or sends data elsewhere is for a
superuser only, and so are an image other than the configured runtime images
and a command of one's own (ASVS 5.0 V8.2.1).

vLLM reads its command line generously, so the settings are read as vLLM
0.31 reads them (``vllm/utils/argparse_utils.py``): a shortened flag counts as
the flag it stands for, ``--no-<flag>`` as the flag switched off,
``--<flag>.<key>`` as the setting it names, and the short aliases (``-sc``,
``-cc`` ...) as their settings. What may stand for more than one setting, an
unknown short option, ``--`` and ``@file`` count as superuser-only.
``--config`` makes vLLM read more flags from a file, which nobody checks here,
so nobody may set it, superusers included.

A superuser's save stamps what only a superuser may set (``APPROVAL``: a
digest of it, by whom, when). Every start checks the stamp, so such settings
saved before this rule do not run until a superuser saves the runtime again
(ASVS 5.0 V8.3.1). A save by anyone else keeps the stamp only while what it
covers stays the same. Every save goes through :func:`approve`, which drops a
stamp the request carries: only the server writes one.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from faden_backend.services.inference import engine_guard
from faden_backend.settings import settings

#: Where the stamp of a superuser's save is kept in ``provider_config``.
APPROVAL = "superuser_approval"

#: vLLM's short aliases (``engine/arg_utils.py`` in vLLM 0.31), with the setting each stands for.
ALIASES: dict[str, str] = {
    "sc": "speculative_config",
    "dc": "diffusion_config",
    "cc": "compilation_config",
    "ac": "attention_config",
    "q": "quantization",
    "n": "nnodes",
    "r": "node_rank",
    "tp": "tensor_parallel_size",
    "pp": "pipeline_parallel_size",
    "dp": "data_parallel_size",
    "ep": "enable_expert_parallel",
    "dcp": "decode_context_parallel_size",
    "pcp": "prefill_context_parallel_size",
    "dpn": "data_parallel_rank",
    "dpr": "data_parallel_start_rank",
    "dpl": "data_parallel_size_local",
    "dpa": "data_parallel_address",
    "dpp": "data_parallel_rpc_port",
    "dpb": "data_parallel_backend",
    "dph": "data_parallel_hybrid_lb",
    "dpe": "data_parallel_external_lb",
    "dpm": "data_parallel_multi_port_external_lb",
}

#: The flag that makes vLLM read more flags from a file. Nobody may set it.
CONFIG_FILE = "config"

#: Settings of vLLM's API server (``entrypoints/launchers/cli_args.py`` in vLLM 0.31): a
#: container runtime runs that server, a deployment does not. Superuser only, whatever the value.
SERVER_SETTINGS: dict[str, str] = {
    "middleware": "imports and runs named Python callables in the API server",
    "tool_server": "connects the server to tool servers at the addresses it names",
    "uds": "makes the server listen on a socket file instead of its port",
    "trust_request_chat_template": "lets every request bring a chat template of its own",
    "lora_modules": "loads adapter files from the paths it names",
}

#: What a word stands for that is no flag and no flag's value: vLLM reads it as the model to serve.
POSITIONAL = "model_tag"

#: Keys of a runtime's settings that are not one word of the command line each.
_NOT_A_WORD = frozenset({"engine_args", "extra_args", "command"})

#: Full flag names that are the start of a longer guarded one: they name
#: themselves (``--quantization`` is not ``--quantization-config``).
_OWN_NAMES = frozenset({"quantization", "reasoning_parser", "watermark"})

#: The images a machine's agent runs when none is named (``runtime_manager._DEFAULT_IMAGES``).
_AGENT_DEFAULT_IMAGES = frozenset({
    "vllm/vllm-openai:latest",
    "ghcr.io/ggerganov/llama.cpp:server",
    "ghcr.io/huggingface/text-generation-inference:latest",
    "ollama/ollama:latest",
})

_GUARDED = (
    frozenset(engine_guard.CODE_SETTINGS)
    | frozenset(engine_guard.PATH_SETTINGS)
    | engine_guard._NESTED  # noqa: SLF001 -- the same rule as a deployment's, so the same list
)
_NAMED = (
    _GUARDED | {CONFIG_FILE} | frozenset(engine_guard.REFUSED_VALUES) | frozenset(SERVER_SETTINGS)
    | frozenset(engine_guard.VALUE_SETTINGS) | frozenset(engine_guard.INVERTED_SWITCHES)
)
_NUMBER = re.compile(r"^-\d+(\.\d+)?$")
_SWITCHES = engine_guard.SWITCHES  # switches: they take no value, and off is fine


class RuntimeSettingsRefused(Exception):  # noqa: N818 - a refusal, not an error of the program
    """A save sets what only a superuser may; the message says what."""

    def __init__(self, reasons: list[str]) -> None:
        self.reasons = reasons
        super().__init__("Only an administrator (superuser) may set this: " + "; ".join(reasons) + ".")


class RuntimeStartRefused(Exception):  # noqa: N818 - a refusal, not an error of the program
    """A start would run what no superuser approved; the message says what."""

    def __init__(self, reasons: list[str], *, nobody: bool = False) -> None:
        self.reasons = reasons
        if nobody:
            message = (
                "This runtime has settings nobody may use: " + "; ".join(reasons)
                + ". Remove them and save the runtime before it starts."
            )
        else:
            message = (
                "This runtime has settings only an administrator (superuser) may approve, and none has: "
                + "; ".join(reasons) + ". An administrator must save the runtime again before it starts."
            )
        super().__init__(message)


# ── Images ────────────────────────────────────────────────────────────


def configured_images() -> frozenset[str]:
    """The runtime images this server offers: its defaults, ``vllm_image_presets``, the agent's defaults."""
    images = {
        settings.default_vllm_image,
        settings.default_vllm_rocm_image,
        settings.default_vllm_nvidia_arm_image,
        settings.default_vllm_legacy_image,
        *_AGENT_DEFAULT_IMAGES,
    }
    try:
        presets = json.loads(settings.vllm_image_presets or "[]")
    except ValueError:
        presets = []
    if isinstance(presets, list):
        images |= {str(p["image"]) for p in presets if isinstance(p, dict) and p.get("image")}
    return frozenset(image.strip() for image in images if image and image.strip())


# ── Reading flags as vLLM does ────────────────────────────────────────


def _setting(flag: str) -> tuple[str | None, bool]:
    """The setting a long flag (no dashes, value or ``.keys``) stands for, and whether it is switched off.

    ``None`` when it is the start of more than one guarded name, so which one is not certain.
    """
    name = flag.strip().lstrip("-").replace("-", "_")
    off = False
    if name.startswith("no_") and len(name) > 3:
        name, off = name[3:], True
    if name in _NAMED or name in _OWN_NAMES:
        return name, off
    longer = [g for g in _NAMED if g.startswith(name)] if name else []
    if len(longer) == 1:
        return longer[0], off
    if longer:
        return None, off
    return name, off


def _value(raw: Any) -> Any:
    """A flag's value as vLLM reads it: JSON when it is JSON, else the text."""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def _nested(keys: list[str], value: Any) -> Any:
    for key in reversed(keys):
        value = {key: value}
    return value


def _is_flag(word: str) -> bool:
    return word.startswith("-") and not _NUMBER.match(word)


def read_arguments(argv: Iterable[Any]) -> list[tuple[str | None, Any, int, int]]:
    """``extra_args`` read as vLLM reads them: (setting, value, first word, number of words).

    The setting is ``None`` for words vLLM would read as a flag that names no
    setting for certain: an unknown short option, a short form of several
    guarded flags, ``--`` (the end of the flags) or ``@file``. A word that is
    neither a flag nor a flag's value is :data:`POSITIONAL`: vLLM reads it as
    the model, or as more of a flag that takes several values.
    """
    words = [str(item) for item in argv]
    found: list[tuple[str | None, Any, int, int]] = []
    i = 0
    while i < len(words):
        word = words[i]
        if word == "--" or word.startswith("@"):
            found.append((None, word, i, 1))
            i += 1
            continue
        if not _is_flag(word):
            found.append((POSITIONAL, word, i, 1))
            i += 1
            continue
        body, equals, raw = word.lstrip("-").partition("=")
        if word.startswith("-O") and not word.startswith("--"):
            found.append(("optimization_level", body[1:] or raw, i, 1))
            i += 1
            continue
        name, *keys = body.removesuffix("+").split(".")
        if word.startswith("--"):
            setting, off = _setting(name)
        else:
            setting, off = ALIASES.get(name), False
        width = 1
        if setting in _SWITCHES and not keys:
            value: Any = not off
        else:
            following = words[i + 1] if i + 1 < len(words) else None
            takes_next = following is not None and not _is_flag(following) and not following.startswith("@")
            if not equals and takes_next:
                raw, width = following, 2
            given = _value(raw) if (equals or width == 2) else True
            value = False if off else (_nested(keys, given) if keys else given)
        found.append((setting, value, i, width))
        i += width
    return found


def _engine_args(provider_config: Mapping[str, Any]) -> list[tuple[str, str | None, Any]]:
    """``engine_args`` as (key, setting, value); a ``no-`` key is its setting switched off."""
    raw = provider_config.get("engine_args")
    out: list[tuple[str, str | None, Any]] = []
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            setting, off = _setting(str(key))
            given = value
            if setting in _SWITCHES and not off and not isinstance(value, bool):
                given = True  # written as ``--trust-remote-code <value>``: on, whatever the value
            out.append((str(key), setting, False if off else given))
    return out


def _flags(provider_config: Mapping[str, Any]) -> list[tuple[str, str | None, Any, list[str]]]:
    """Every setting the runtime's flags give vLLM: (where, setting, value, the words)."""
    out = [("engine_args", setting, value, [key]) for key, setting, value in _engine_args(provider_config)]
    extra = provider_config.get("extra_args")
    if isinstance(extra, list):
        words = [str(item) for item in extra]
        out += [
            ("extra_args", setting, value, words[start:start + width])
            for setting, value, start, width in read_arguments(words)
        ]
    return out


# ── What nobody may set ───────────────────────────────────────────────


def _nobody(setting: str | None, value: Any) -> str | None:
    if setting == CONFIG_FILE:
        return "--config reads more flags from a file, which is not checked"
    if setting and isinstance(value, str):
        return engine_guard.refused_value(setting, value)
    return None


def _reads_as_flag(value: Any) -> bool:
    """Whether vLLM would read *value*, written as a word of its own, as a flag or a file of flags."""
    if isinstance(value, bool) or value is None:
        return False
    text = str(value).strip()
    return text.startswith("@") or (text.startswith("-") and not _NUMBER.match(text))


def _flag_values(
    provider_config: Mapping[str, Any], generic_config: Mapping[str, Any],
) -> list[tuple[str, str]]:
    """Values written as one word each that vLLM would read as a flag: (where, key)."""
    found = [
        ("engine_args", key) for key, _setting_name, value in _engine_args(provider_config)
        if _reads_as_flag(value)
    ]
    for where, source in (("provider_config", provider_config), ("generic_config", generic_config)):
        for key, value in source.items():
            if key in _NOT_A_WORD or key == APPROVAL:
                continue
            items = value if isinstance(value, list) else [value]
            if any(not isinstance(item, Mapping | list) and _reads_as_flag(item) for item in items):
                found.append((where, str(key)))
    return found


def refused(
    provider_config: Mapping[str, Any] | None, generic_config: Mapping[str, Any] | None = None,
) -> list[str]:
    """Why each setting nobody may choose is refused.

    ``--config``, ``engine_guard.REFUSED_VALUES``, and a value that the command
    line would turn into a flag of its own (``-`` or ``@`` at its start).
    """
    out = [
        f"{where} {' '.join(words)}: {why}"
        for where, setting, value, words in _flags(provider_config or {})
        if (why := _nobody(setting, value))
    ]
    out += [
        f"{where} {key}: a value starting with - or @ would be read as a flag"
        for where, key in _flag_values(provider_config or {}, generic_config or {})
    ]
    return out


def for_machine(provider_config: Mapping[str, Any] | None) -> dict[str, Any]:
    """The settings as the container gets them: without the stamp and without what nobody may set.

    What was saved before a value was refused starts without it, on vLLM's default.
    """
    config = {key: value for key, value in (provider_config or {}).items() if key != APPROVAL}
    raw = config.get("engine_args")
    if isinstance(raw, Mapping):
        kept = {
            key for key, setting, value in _engine_args(config)
            if not _nobody(setting, value) and not _reads_as_flag(value)
        }
        config["engine_args"] = {key: value for key, value in raw.items() if str(key) in kept}
    extra = config.get("extra_args")
    if isinstance(extra, list):
        words = [str(item) for item in extra]
        drop = {
            index
            for setting, value, start, width in read_arguments(words)
            if _nobody(setting, value)
            for index in range(start, start + width)
        }
        config["extra_args"] = [word for index, word in enumerate(words) if index not in drop]
    return config


# ── What only a superuser may set ─────────────────────────────────────


def _why(setting: str | None, value: Any, words: list[str]) -> list[str]:
    """Why a flag is for a superuser only; empty when it is not (or when nobody may set it)."""
    if setting is None:
        return [f"{' '.join(words)} may stand for a setting only a superuser may set"]
    if setting == CONFIG_FILE:
        return []  # refused for everyone (``refused``)
    if setting == POSITIONAL:
        return [f"{value!r} is no flag's value: vLLM reads it as the model, or as one more value of a flag"]
    if setting in SERVER_SETTINGS:
        return [f"{setting} {SERVER_SETTINGS[setting]}"] if value not in (False, None) else []
    return engine_guard.problems(setting, value)


def guarded(
    provider_config: Mapping[str, Any] | None, generic_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """What only a superuser may set, as it stands; empty when nothing.

    Keys: ``image`` (one not configured), ``command``, ``model`` (paths outside
    the model store) and ``settings`` (each flag, with why).
    """
    config = provider_config or {}
    part: dict[str, Any] = {}
    image = config.get("image")
    if isinstance(image, str) and image.strip() and image.strip() not in configured_images():
        part["image"] = image.strip()
    command = config.get("command")
    if (isinstance(command, str) and command.strip()) or (isinstance(command, list) and command):
        part["command"] = command
    models = [
        source.get("model") for source in (config, generic_config or {})
        if engine_guard.problems("model", source.get("model"))
    ]
    if models:
        part["model"] = models
    found = [
        {"where": where, "words": words, "value": value, "why": why}
        for where, setting, value, words in _flags(config)
        if (why := _why(setting, value, words))
    ]
    if found:
        part["settings"] = found
    return part


def reasons(part: Mapping[str, Any]) -> list[str]:
    """*part* (``guarded``) as sentences."""
    out: list[str] = []
    if "image" in part:
        out.append(f"the image {part['image']!r} is not one of the configured runtime images")
    if "command" in part:
        out.append("command replaces the engine's command line")
    out += [f"model {model!r} is outside the model store" for model in part.get("model", [])]
    for item in part.get("settings", []):
        out += [f"{item['where']}: {why}" for why in item["why"]]
    return out


def digest(part: Mapping[str, Any]) -> str:
    """A digest of what *part* sets (not of the reasons, whose wording may change), in any key order."""
    stable = {key: value for key, value in part.items() if key != "settings"}
    stable["settings"] = sorted(
        json.dumps([item["where"], item["words"], item["value"]], sort_keys=True, default=str)
        for item in part.get("settings", [])
    )
    text = json.dumps(stable, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _stamped(config: Mapping[str, Any] | None, part: Mapping[str, Any]) -> bool:
    stamp = (config or {}).get(APPROVAL)
    return isinstance(stamp, Mapping) and stamp.get("digest") == digest(part)


def approve(
    provider_config: Mapping[str, Any] | None,
    generic_config: Mapping[str, Any] | None,
    *,
    previous: Mapping[str, Any] | None,
    previous_generic: Mapping[str, Any] | None = None,
    superuser: bool,
    by: str,
) -> dict[str, Any] | None:
    """The settings to save, with the stamp they need; or refuse them.

    Raises ``ValueError`` for what nobody may set; :class:`RuntimeSettingsRefused`
    when someone other than a superuser sets what only a superuser may; and
    :class:`RuntimeStartRefused` when such a save changes none of it but no
    superuser approved what is there (the runtime could not start).
    """
    config = {key: value for key, value in (provider_config or {}).items() if key != APPROVAL}
    nobody = refused(config, generic_config)
    if nobody:
        raise ValueError("Refused engine setting: " + "; ".join(nobody))
    if provider_config is None and not guarded(None, generic_config):
        return None
    part = guarded(config, generic_config)
    if not part:
        return config
    if superuser:
        now = datetime.now(UTC).isoformat(timespec="seconds")
        config[APPROVAL] = {"digest": digest(part), "by": by, "at": now}
        return config
    if _stamped(previous, part):
        config[APPROVAL] = dict((previous or {})[APPROVAL])  # what a superuser approved, unchanged
        return config
    before = guarded(previous, previous_generic) if previous is not None else {}
    changed = {key: part[key] for key in ("image", "command", "model")
               if key in part and before.get(key) != part[key]}
    added = [item for item in part.get("settings", []) if item not in before.get("settings", [])]
    if added:
        changed["settings"] = added
    if not changed:
        raise RuntimeStartRefused(reasons(part))
    raise RuntimeSettingsRefused(reasons(changed))


def check_start(
    provider_config: Mapping[str, Any] | None, generic_config: Mapping[str, Any] | None = None,
) -> None:
    """Refuse to start a runtime with what nobody may set, or with what no superuser stamped as it stands.

    Starting a container that exists runs the command it was made with, so a
    value saved before it was refused would run again: such a runtime is
    saved without it first, which builds a new container.
    """
    nobody = refused(provider_config, generic_config)
    if nobody:
        raise RuntimeStartRefused(nobody, nobody=True)
    part = guarded(provider_config, generic_config)
    if part and not _stamped(provider_config, part):
        raise RuntimeStartRefused(reasons(part))
