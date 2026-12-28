"""One ``vllm serve`` worker: checking what the backend asks for, its argv, env and log."""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from faden_agent.native.common import NativeError, NativePaths, check_id

#: Prints the worker's effective open-file limit into its log, then becomes
#: the worker (exec keeps the pid). A constant: the arguments travel as "$@".
SHIM = 'echo "faden: NOFILE soft=$(ulimit -n) hard=$(ulimit -Hn)"; exec "$@"'

MAX_UTILIZATION = 0.95
#: The engine takes no media from a web address: its list holds one name that no address has
#: (an empty list would mean any name). Pictures reach it inside the request.
MEDIA_DOMAINS = "faden.invalid"
#: An optional backend-sent readiness deadline is clamped into this range.
START_TIMEOUT_RANGE = (60, 3600)
LOG_MAX_BYTES = 20 << 20

#: extra_args the backend may pass, with the value each takes (None: a switch).
_EXTRA: dict[str, re.Pattern[str] | None] = {
    "--dtype": re.compile(r"^(auto|float16|bfloat16|float32|half)$"),
    "--max-num-seqs": re.compile(r"^[1-9][0-9]{0,4}$"),
    "--max-num-batched-tokens": re.compile(r"^[1-9][0-9]{0,7}$"),
    "--seed": re.compile(r"^[0-9]{1,10}$"),
    "--tool-call-parser": re.compile(r"^[a-z0-9_]{1,64}$"),
    "--reasoning-parser": re.compile(r"^[a-z0-9_]{1,64}$"),
    "--generation-config": re.compile(r"^(auto|vllm)$"),
    "--enable-prefix-caching": None,
    "--no-enable-prefix-caching": None,
    "--enable-auto-tool-choice": None,
}
#: Tuning knobs only: no key that names a path, a plugin, a cache or a peer.
ENV_ALLOWED = frozenset({
    "VLLM_LOGGING_LEVEL", "VLLM_LOG_STATS_INTERVAL", "VLLM_ENGINE_ITERATION_TIMEOUT_S",
    "VLLM_HTTP_TIMEOUT_KEEP_ALIVE", "VLLM_ALLOW_LONG_MAX_MODEL_LEN",
    "MLX_MAX_MB_PER_BUFFER", "MLX_MAX_OPS_PER_BUFFER",
    "VLLM_METAL_BACKEND", "VLLM_METAL_COMPILED_MLP", "VLLM_METAL_DECODE_PIPELINE",
    "VLLM_METAL_DISABLE_GQA_DECODE", "VLLM_METAL_DISABLE_NAX", "VLLM_METAL_GDN_LAZY_KERNELS",
    "VLLM_METAL_MLA_KERNEL", "VLLM_METAL_MULTIMODAL_MODE", "VLLM_METAL_NATIVE_SAMPLING",
    "VLLM_METAL_NAX_GQA_PREFILL", "VLLM_METAL_PARTITION_SIZE", "VLLM_METAL_PA_WINDOW_MAX_HEAD",
    "VLLM_METAL_PA_WINDOW_ROWS", "VLLM_METAL_TQ_PREFILL", "VLLM_METAL_TQ_PREFILL_MAX_MIB",
})
_ENV_VALUE = re.compile(r"^[A-Za-z0-9._,:+-]{0,64}$")
_SERVED = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}$")


@dataclass
class WorkerSpec:
    deployment_id: str
    generation: int | str
    bundle_id: str
    layer_digest: str | None
    model_name: str
    snapshot: Path
    served_model_name: str
    #: The server's number for this engine (``engine_socket.py``). Nothing listens on it.
    port: int
    gpu_memory_utilization: float
    max_model_len: int | None
    extra_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    #: The backend's model id, Hub repo and revision, kept in the record for the operator.
    model_info: dict[str, str | None] = field(default_factory=dict)
    #: The backend's readiness deadline, already clamped; None: :func:`ready_timeout`.
    start_timeout_s: int | None = None
    watermark_config: dict[str, Any] | None = field(default=None, repr=False)
    #: SHA-256 of the token that opens the engine's metrics (``native_metrics.py``); None: the server sends none.
    metrics_token_sha256: str | None = None


def supports_watermark(engines: Any) -> bool:
    version = engines.get("vllm") if isinstance(engines, dict) else None
    if not isinstance(version, str):
        return False
    release = re.fullmatch(r"([0-9]{1,6})\.([0-9]{1,6})(?:\.[0-9]+)?(?:\.post[0-9]+)?(?:\+[0-9A-Za-z.]+)?", version)
    return release is not None and (int(release[1]), int(release[2])) >= (0, 35)


def _watermark_config(value: Any) -> dict[str, Any]:
    # ASVS 5.0 V2.2.1: validate the payload before using it to configure the engine.
    if not isinstance(value, dict):
        raise NativeError("watermark_config must be an object")
    if value.keys() - {
        "key", "key_version", "algorithm", "context_width", "enforce",
        "deduplicate_contexts", "deduplicate_contexts_max_history",
    }:
        raise NativeError("watermark_config has an unexpected field")
    key = value.get("key")
    if type(key) is not int or not 0 < key < 2**64:
        raise NativeError("watermark_config.key must be a positive unsigned 64-bit integer")
    version = value.get("key_version")
    if type(version) is not int or version < 1:
        raise NativeError("watermark_config.key_version must be a positive integer")
    if value.get("algorithm") != "gumbel":
        raise NativeError("watermark_config.algorithm must be gumbel")
    width = value.get("context_width")
    if type(width) is not int or not 1 <= width <= 64:
        raise NativeError("watermark_config.context_width must be an integer from 1 to 64")
    if not isinstance(value.get("enforce"), bool):
        raise NativeError("watermark_config.enforce must be a boolean")
    if "deduplicate_contexts" in value and value["deduplicate_contexts"] not in ("none", "single_turn", "all"):
        raise NativeError("watermark_config.deduplicate_contexts must be none, single_turn or all")
    history = value.get("deduplicate_contexts_max_history")
    if history is not None and (type(history) is not int or history < 1):
        raise NativeError("watermark_config.deduplicate_contexts_max_history must be a positive integer or null")
    return value.copy()


def _int(value: Any, what: str, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        raise NativeError(f"{what} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise NativeError(f"{what} must be an integer") from exc
    if not lo <= number <= hi or (isinstance(value, float) and value != number):
        raise NativeError(f"{what} must be between {lo} and {hi}, got {value!r}")
    return number


def check_extra_args(args: Any) -> list[str]:
    if args is None:
        return []
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise NativeError("extra_args must be a list of strings")
    out: list[str] = []
    i = 0
    while i < len(args):
        flag, eq, value = args[i].partition("=")
        if flag not in _EXTRA:
            raise NativeError(f"extra_args: {flag!r} is not allowed (allowed: {', '.join(sorted(_EXTRA))})")
        pattern = _EXTRA[flag]
        if pattern is None:
            if eq:
                raise NativeError(f"extra_args: {flag} takes no value")
            out.append(flag)
            i += 1
            continue
        if not eq:
            if i + 1 >= len(args):
                raise NativeError(f"extra_args: {flag} needs a value")
            value = args[i + 1]
            i += 1
        if not pattern.fullmatch(value):
            raise NativeError(f"extra_args: {flag} {value!r} is not allowed")
        out += [flag, value]
        i += 1
    return out


def check_env(env: Any) -> dict[str, str]:
    if env is None:
        return {}
    if not isinstance(env, dict):
        raise NativeError("env must be an object")
    out: dict[str, str] = {}
    for key, value in env.items():
        if not isinstance(key, str) or key not in ENV_ALLOWED:
            raise NativeError(f"env: {str(key)[:64]!r} is not allowed (allowed: {', '.join(sorted(ENV_ALLOWED))})")
        text = str(value)
        if not _ENV_VALUE.fullmatch(text):
            raise NativeError(f"env: the value of {key} is not allowed (no paths, 64 plain characters at most)")
        out[key] = text
    return out


def check_snapshot(path: Any, model_root: Path) -> Path:
    """An absolute path that resolves, every symlink followed, inside the model store."""
    text = str(path or "")
    if not text.startswith("/") or "\x00" in text:
        raise NativeError("model.snapshot_path must be an absolute path")
    try:
        real = Path(text).resolve(strict=True)
        root = model_root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise NativeError(f"model.snapshot_path {text} does not exist", code="model_missing") from exc
    if real != root and root not in real.parents:
        raise NativeError(f"model.snapshot_path {text} is outside the model store {model_root}")
    if not real.is_dir() or not (real / "config.json").is_file():
        raise NativeError(f"model.snapshot_path {text} is not a model snapshot (no config.json)", code="model_missing")
    refuse_model_code(real, root)
    return real


#: A ``*config.json`` file larger than this is refused by ``refuse_model_code`` (a model's config files are a few
#: hundred kilobytes at most), because it cannot be checked.
MODEL_CODE_JSON_MAX_BYTES = 4 << 20
_MODEL_CODE_REASON = "running a repository's own code is not offered on a Mac"


#: Keys whose value the model libraries (mlx_lm, mlx_vlm) put into a module name and import, wherever the key sits in
#: a ``*config.json`` file. Each must be a plain name: letters, digits, ``_`` and ``-``, so no dot or slash can reach
#: another module.
_TYPE_NAME_KEYS = frozenset({"model_type", "speculators_model_type", "chat_template_type", "tool_parser_type"})
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_-]+")


def _bad_type_name_key(document: Any) -> str | None:
    """The first ``_TYPE_NAME_KEYS`` key anywhere in a parsed JSON value whose value is not a plain name (no recursion)."""
    todo = [document]
    while todo:
        node = todo.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _TYPE_NAME_KEYS:
                    if not isinstance(value, str) or _PLAIN_NAME.fullmatch(value) is None:
                        return key
                elif isinstance(value, (dict, list)):
                    todo.append(value)
        elif isinstance(node, list):
            todo.extend(node)
    return None


def _has_auto_map(document: Any) -> bool:
    """True when the key ``auto_map`` is anywhere in a parsed JSON value (no recursion)."""
    todo = [document]
    while todo:
        node = todo.pop()
        if isinstance(node, dict):
            if "auto_map" in node:
                return True
            todo.extend(node.values())
        elif isinstance(node, list):
            todo.extend(node)
    return False


def _unchecked(rel: Path, why: str) -> NativeError:
    return NativeError(f"model files cannot be checked for code ({rel} {why}): {_MODEL_CODE_REASON}", code="model_code")


def _config_json_code_key(path: Path, rel: Path, *, top_level: bool) -> str | None:
    """The key that makes a config JSON bring code: ``auto_map`` anywhere, a type name that is not a plain name, or
    (``top_level``) ``model_file`` at the top. A file that cannot be checked is refused: too large, unreadable, or not JSON."""
    try:
        size = path.stat().st_size
        if size > MODEL_CODE_JSON_MAX_BYTES:
            raise _unchecked(rel, f"is larger than {MODEL_CODE_JSON_MAX_BYTES} bytes")
        document = json.loads(path.read_bytes())
    except OSError as exc:
        raise _unchecked(rel, f"cannot be read: {exc.strerror}") from exc
    except (ValueError, RecursionError) as exc:
        raise _unchecked(rel, "is not valid JSON") from exc
    if _has_auto_map(document):
        return "auto_map"
    if top_level and isinstance(document, dict) and "model_file" in document:
        return "model_file"
    bad = _bad_type_name_key(document)
    if bad is not None:
        return f"{bad} is not a plain name"
    return None


def refuse_model_code(snapshot: Path, model_root: Path) -> None:
    """Refuse a snapshot folder that brings code (ASVS 5.0 V2.2.1: the payload is validated before it is acted on).

    The Mac does not offer ``trust_remote_code`` (metal_policy.py), so a folder is refused when
    - any file or link below it has a name ending in ``.py`` or ``.pyc`` (links are judged by their names, not followed), or
    - a JSON file whose name ends in ``config.json`` holds the key ``auto_map`` anywhere in its object tree
      (only the standard library parses them), or
    - the snapshot's top-level ``config.json`` has the top-level key ``model_file`` (a custom architecture module
      that the engine's model loader imports from the folder when remote code is trusted), or
    - a JSON file whose name ends in ``config.json`` has, anywhere in its object tree, one of the keys
      ``model_type``, ``speculators_model_type``, ``chat_template_type`` or ``tool_parser_type`` with a value that is
      not a string of letters, digits, ``_`` and ``-`` (the model libraries import a module named from it), or
    - a JSON file whose name ends in ``config.json``, at any depth, cannot be checked: it is larger than
      ``MODEL_CODE_JSON_MAX_BYTES``, cannot be read, or is not valid JSON (including invalid UTF-8).
    Before those checks, any link (any name, any depth) is refused when it
    - resolves, every link followed, outside the model store (the store root is resolved the same way; containment is
      by path parts), or
    - cannot be resolved (target missing, a loop, no permission), or
    - resolves to a folder (also checked after the outside test, so a folder link out of the store says "out of the store").
    The first offending file in sorted order is named, relative to the snapshot.
    """
    try:
        root = model_root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise NativeError(f"model store {model_root} cannot be resolved", code="model_missing") from exc
    stack = [snapshot]
    while stack:
        folder = stack.pop()
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError as exc:
            raise NativeError(f"model snapshot cannot be read: {exc.strerror}", code="model_missing") from exc
        subfolders = []
        for entry in entries:
            rel = Path(entry.path).relative_to(snapshot)
            name = entry.name.lower()
            link = entry.is_symlink()
            if not entry.is_dir(follow_symlinks=False) or link:
                if link:
                    try:
                        target = Path(entry.path).resolve(strict=True)
                    except (OSError, RuntimeError):
                        raise _unchecked(rel, "is a link whose target cannot be found") from None
                    if not target.is_relative_to(root):
                        raise NativeError(
                            f"model files bring code ({rel}): a link out of the model store; {_MODEL_CODE_REASON}",
                            code="model_code",
                        )
                    if target.is_dir():
                        raise _unchecked(rel, "is a link to a folder")
                if name.endswith((".py", ".pyc")):
                    raise NativeError(f"model files bring code ({rel}): {_MODEL_CODE_REASON}", code="model_code")
                if name.endswith("config.json"):
                    top = name == "config.json" and folder == snapshot
                    key = _config_json_code_key(Path(entry.path), rel, top_level=top)
                    if key is not None:
                        raise NativeError(f"model files bring code ({rel}: {key}): {_MODEL_CODE_REASON}", code="model_code")
            else:
                subfolders.append(Path(entry.path))
        # Depth first in name order, so "the first offending file" is the same on every run.
        stack.extend(reversed(subfolders))


def parse_spec(payload: dict[str, Any], *, model_root: Path) -> WorkerSpec:
    generation = payload.get("generation")
    if isinstance(generation, bool) or generation is None:
        raise NativeError("generation is required")
    if not isinstance(generation, int):
        generation = check_id(generation, "generation")
    host = str(payload.get("host") or "127.0.0.1")
    if host != "127.0.0.1":
        raise NativeError("host must be 127.0.0.1: the model proxy publishes the worker")
    model = payload.get("model")
    if not isinstance(model, dict):
        raise NativeError("model must be an object with name and snapshot_path")
    served = str(payload.get("served_model_name") or model.get("name") or "")
    if not _SERVED.fullmatch(served):
        raise NativeError(f"served_model_name {served[:80]!r} is not allowed")
    try:
        util = float(payload.get("gpu_memory_utilization"))
    except (TypeError, ValueError) as exc:
        raise NativeError("gpu_memory_utilization must be a number") from exc
    if not 0.0 < util <= MAX_UTILIZATION:
        raise NativeError(f"gpu_memory_utilization must be in (0, {MAX_UTILIZATION}], got {util}")
    max_len = payload.get("max_model_len")
    layer = payload.get("layer_digest")
    if layer is not None:
        from faden_agent.native.common import check_digest  # noqa: PLC0415

        layer = check_digest(layer, "layer_digest")
    return WorkerSpec(
        deployment_id=check_id(payload.get("deployment_id"), "deployment_id"),
        generation=generation,
        bundle_id=check_id(payload.get("bundle_id"), "bundle_id"),
        layer_digest=layer,
        model_name=str(model.get("name") or served),
        snapshot=check_snapshot(model.get("snapshot_path"), model_root),
        served_model_name=served,
        port=_int(payload.get("port"), "port", 1024, 65535),
        gpu_memory_utilization=util,
        max_model_len=None if max_len in (None, "") else _int(max_len, "max_model_len", 16, 10_000_000),
        extra_args=check_extra_args(payload.get("extra_args")),
        env=check_env(payload.get("env")),
        model_info={k: (str(model[k])[:256] if model.get(k) is not None else None)
                    for k in ("id", "hf_repo_id", "revision")},
        start_timeout_s=_start_timeout(payload.get("start_timeout_s")),
        watermark_config=_watermark_config(payload["watermark_config"]) if "watermark_config" in payload else None,
        metrics_token_sha256=_token_digest(payload.get("metrics_token_sha256")),
    )


def _token_digest(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise NativeError("metrics_token_sha256 must be 64 lower-case hexadecimal digits")
    return value


def _start_timeout(value: Any) -> int | None:
    """Optional (C3); absent or null keeps the size-based default, out of range is clamped."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise NativeError("start_timeout_s must be a number of seconds")
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise NativeError("start_timeout_s must be a number of seconds") from exc
    if seconds != seconds:  # NaN
        raise NativeError("start_timeout_s must be a number of seconds")
    lo, hi = START_TIMEOUT_RANGE
    return int(min(max(seconds, lo), hi))


def vllm_args(spec: WorkerSpec, venv: Path, socket_path: Path, key_path: Path | None = None) -> list[str]:
    args = [
        str(venv / "bin" / "vllm"), "serve", str(spec.snapshot),
        "--uds", str(socket_path),
        "--served-model-name", spec.served_model_name,
        "--allowed-media-domains", MEDIA_DOMAINS,
        "--gpu-memory-utilization", f"{spec.gpu_memory_utilization:g}",
    ]
    if spec.max_model_len:
        args += ["--max-model-len", str(spec.max_model_len)]
    if spec.watermark_config is not None and key_path is not None:
        config = {name: value for name, value in spec.watermark_config.items() if name not in ("key", "key_version")}
        config["key_file"] = str(key_path)
        args += ["--watermark-config", json.dumps(config, sort_keys=True, separators=(",", ":"))]
    return args + spec.extra_args


def argv(spec: WorkerSpec, venv: Path, socket_path: Path, key_path: Path) -> list[str]:
    return ["/bin/sh", "-c", SHIM, "faden-vllm", *vllm_args(spec, venv, socket_path, key_path)]


def environment(spec: WorkerSpec, paths: NativePaths, venv: Path) -> dict[str, str]:
    """Built from nothing: the agent's own environment (credentials, env file) never reaches the worker."""
    home = paths.home(spec.deployment_id)
    env = {
        "PATH": f"{venv / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "TMPDIR": str(paths.tmp(spec.deployment_id)) + "/",
        # vLLM's ZMQ sockets: <VLLM_RPC_BASE_PATH>/<uuid4>, which must fit in sun_path.
        "VLLM_RPC_BASE_PATH": str(paths.tmp(spec.deployment_id)),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "HF_HOME": str(home / "hf"),
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "VLLM_MEDIA_URL_ALLOW_REDIRECTS": "0",
        "VLLM_NO_USAGE_STATS": "1",
        "DO_NOT_TRACK": "1",
        "PYTHONUNBUFFERED": "1",
        "PYTHONNOUSERSITE": "1",
        # Inherited by every descendant, detached or not: how a stop finds them.
        MARKER_ENV: marker(spec.deployment_id, spec.generation),
    }
    env.update(spec.env)
    env["GLOO_SOCKET_IFNAME"] = "lo0"
    return env


MARKER_ENV = "FADEN_NATIVE_WORKER"


def marker(deployment_id: str, generation: int | str) -> str:
    return f"{deployment_id}:{generation}"


def probe_env(home: str, venv: Path) -> dict[str, str]:
    """For the agent's own short run of the runtime's Python, in a folder made for it."""
    return {
        "PATH": f"{venv / 'bin'}:/usr/bin:/bin",
        "HOME": home,
        "TMPDIR": home + "/",
        "LANG": "en_US.UTF-8",
        "PYTHONNOUSERSITE": "1",
    }


def snapshot_bytes(path: Path) -> int:
    total = 0
    for current, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += (Path(current) / name).stat().st_size  # follows the HF blob symlinks
            except OSError:
                pass
    return total


def ready_timeout(snapshot_size: int) -> int:
    """Gate 0b/0d: ~100 s for a 0.6B model; bigger models load longer."""
    gib = snapshot_size / (1 << 30)
    return int(min(3600, max(300, 180 + 120 * gib)))


# ── logs ──────────────────────────────────────────────────────────


def rotate_if_big(path: Path, limit: int = LOG_MAX_BYTES) -> bool:
    """Copy-truncate: the worker holds the file open in append mode."""
    try:
        if path.stat().st_size <= limit:
            return False
        shutil.copyfile(path, path.with_suffix(".log.1"))
        os.truncate(path, 0)
        return True
    except OSError:
        return False


_ERRORISH = re.compile(r"(error|exception|traceback|raise |failed|killed|out of memory)", re.IGNORECASE)


def tail_lines(path: Path, count: int, *, max_bytes: int = 1 << 20) -> list[str]:
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            data = handle.read()
    except OSError:
        return []
    lines = data.decode("utf-8", "replace").splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]  # the first may be cut
    return lines[-count:] if count > 0 else []


def last_error(path: Path) -> str | None:
    lines = tail_lines(path, 200, max_bytes=64 << 10)
    picked = [line for line in lines if _ERRORISH.search(line)][-20:] or lines[-5:]
    refusal = _refusal_line(path)
    if refusal is None:
        text = "\n".join(picked).strip()
        return text[-4000:] or None
    # The engine's refusal sentence is kept whole and last: other lines make way for it.
    refusal = refusal.strip()[-_LAST_ERROR_MAX:]
    rest = "\n".join(line for line in picked if line.strip() != refusal).strip()
    room = _LAST_ERROR_MAX - len(refusal) - 1
    rest = rest[-room:] if room > 0 else ""
    return (rest + "\n" + refusal).strip()


_LAST_ERROR_MAX = 4000
_REFUSAL_MARK = "RepositoryCodeRefused:"


def _refusal_line(path: Path) -> str | None:
    """The last log line naming the engine's refusal to run a model repository's own code."""
    lines = tail_lines(path, 1 << 30, max_bytes=64 << 10)
    return next((line for line in reversed(lines) if _REFUSAL_MARK in line), None)


def refused_repository_code(path: Path) -> bool:
    """Whether this start's log has the engine's refusal line (the one test last_error() also uses)."""
    return _refusal_line(path) is not None


# Mirror of `_PROBE_ACCESS` in backend/faden_backend/services/inference/drivers/standalone/driver.py:
# successful uvicorn access lines for the Prometheus scrape and health probes. Keep the two in sync.
_PROBE_ACCESS = re.compile(r'"GET /(?:metrics|health)(?:\?\S*)? HTTP/\d(?:\.\d)?" [23]\d\d\b')

_TAIL_CHUNK = 64 << 10
_TAIL_BUDGET = 8 << 20


def tail_real_lines(path: Path, count: int, *, budget: int = _TAIL_BUDGET) -> list[str]:
    """The last *count* non-probe lines, reading backward in chunks within *budget* bytes."""
    kept: list[str] = []
    try:
        with path.open("rb") as handle:
            pos = handle.seek(0, os.SEEK_END)
            floor = max(0, pos - budget)
            carry = b""  # start of the line cut by the chunk boundary
            while pos > floor and len(kept) < count:
                start = max(floor, pos - _TAIL_CHUNK)
                handle.seek(start)
                data = handle.read(pos - start) + carry
                pos = start
                parts = data.split(b"\n")
                if pos > 0:
                    carry, parts = parts[0], parts[1:]  # first part may be partial
                else:
                    carry = b""
                for raw in reversed(parts):
                    line = raw.decode("utf-8", "replace").rstrip("\r")
                    if raw and not _PROBE_ACCESS.search(line):
                        kept.append(line)
                        if len(kept) >= count:
                            break
    except OSError:
        return []
    kept.reverse()
    return kept


def read_logs(path: Path, *, tail: int, cursor: str | None) -> tuple[list[str], str]:
    """From the byte offset *cursor* (new lines only), else the last *tail* lines."""
    tail = max(1, min(int(tail or 200), 2000))
    try:
        size = path.stat().st_size
    except OSError:
        return [], "0"
    if cursor is not None and str(cursor).isdigit():
        offset = int(cursor)
        if offset > size:  # rotated
            offset = 0
        with path.open("rb") as handle:
            handle.seek(offset)
            data = handle.read(4 << 20)
        end = data.rfind(b"\n") + 1  # whole lines only; the rest comes next time
        lines = data[:end].decode("utf-8", "replace").splitlines()
        lines = [line for line in lines if not _PROBE_ACCESS.search(line)]
        return lines[-tail:], str(offset + end)
    return tail_real_lines(path, tail), str(size)
