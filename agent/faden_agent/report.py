"""``sudo faden-agent report``: what to attach when a Mac has a problem, as text on the terminal.

It sends nothing and writes no file: the person reads it on the screen and copies it. It is made of a fixed set of
facts, never of whole files: no setting's value, no address, no model or deployment name, no line of a conversation.
What the agent logged passes ``Scrub``. The engine's own words are given only for a start that never became ready;
once people use the model, an engine error can quote what they sent, and only the names of known errors are given.
"""

from __future__ import annotations

import builtins
import os
import re
import socket
import stat
import time
import unicodedata
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from faden_agent import darwin_service
from faden_agent.native.common import NativePaths, read_json_nofollow

#: How much of the log is read from its end, and how much of it is told.
LOG_BYTES = 4 << 20
MAX_ENTRIES = 40
MAX_LINE = 300
#: The most of one line the patterns are run over: a longer one is cut first, so that no line takes them long.
MAX_SCRUBBED = 4000

_ENTRY = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ ([A-Z]+) \[([\w.]+)\] (.*)$")
_FRAME = re.compile(r'^\s+File ".*?([\w.\-]+/[\w.\-]+\.py)", line (\d+), in ([\w<>]+)')
_ERROR_NAME = re.compile(r"\b(?:[A-Za-z_]\w*\.)*[A-Z]\w*(?:Error|Exception|Refused|Timeout)\b")
#: The errors named after people used a model: Python's, the agent's and the engine's. A word somebody typed can look
#: like an error's name, so any other is only counted as one.
KNOWN_ERRORS = frozenset(name for name, value in vars(builtins).items()
                         if isinstance(value, type) and issubclass(value, BaseException)) | frozenset("""
AlreadyRunningError CallerError ContainerRuntimeError DarwinServiceError HelloAckTimeout HubAnswerRefusedError
HubGuardUnavailableError ImageLoaderError ModelPullerError ModelTlsError NativeError PolicyViolationError ProxyError
RuntimeManagerError SeedError SocketRefused
BadRequestError ClientConnectorError ClientError ConnectError ConnectTimeout DependencyError EngineDeadError
EngineGenerateError GatedRepoError GenerationError HTTPException HfHubHTTPError IncompleteReadError InvalidStateError
JSONDecodeError LocalEntryNotFoundError LocalProtocolError LoRAAdapterNotFoundError NotFoundError OutOfMemoryError
PoolTimeout ReadError ReadTimeout RemoteProtocolError RepositoryNotFoundError RequestValidationError
RevisionNotFoundError SSLCertVerificationError SSLError SafetensorError ServerDisconnectedError TemplateError
TemplateSyntaxError TimeoutException UndefinedError VLLMNotFoundError VLLMValidationError ValidationError
WriteError WriteTimeout
""".split())
OTHER_ERROR = "another error"
#: An IPv6 address, but not a time of day (10:15:20).
_IPV6 = re.compile(
    r"(?<![\w:])(?!\d\d:\d\d:\d\d(?![\w:]))(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?:%\w+)?(?![\w:])", re.IGNORECASE
)
#: ``password=...``, ``"token": "..."``, ``Bearer ...``: the value, however short.
_SECRET = re.compile(
    r"((?:pass(?:word|wd|phrase)?|token|secret|credential|api[_\-]?key|private[_\-]?key|authorization|cookie)[\w\-]*[\"']?"
    r"\s*[=:]\s*)(?:(?:bearer|basic)\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;)}\]]+)", re.IGNORECASE
)
_BEARER = re.compile(r"\b(bearer|basic)\s+[\w+/=.~\-]{6,}", re.IGNORECASE)
#: One part of a host's name, in any script: ``jörg-macbook``, ``müller``.
def _mark_ranges() -> str:
    """The combining marks of the Basic Multilingual Plane, as ranges for a character class."""
    ranges: list[tuple[int, int]] = []
    for code in range(0x300, 0x10000):
        if unicodedata.category(chr(code)).startswith("M"):
            if ranges and ranges[-1][1] == code - 1:
                ranges[-1] = (ranges[-1][0], code)
            else:
                ranges.append((code, code))
    return "".join(f"\\u{a:04x}-\\u{b:04x}" for a, b in ranges)


#: A character of a name: a letter or digit of any script, ``_``, ``-``, and a combining mark (a decomposed ``ü``,
#: Devanagari), so that a name is not cut at one. Punctuation, symbols and spaces of any script end it.
_MARKS = _mark_ranges()
_LCHAR = rf"[\w\-{_MARKS}]"
_LEDGE = rf"[\w{_MARKS}]"  # the same without "-": a name neither starts nor ends with one
_LABEL = rf"{_LEDGE}(?:{_LCHAR}*{_LEDGE})?"
#: A host's full name, by its ending; also as a part of a path (``/Volumes/nas.office.lan``).
_HOST = re.compile(
    rf"(?<!{_LCHAR})(?:-+|(?<![\w{_MARKS}]\.))(?:{_LABEL}\.)+(?:local|localdomain|lan|internal|intranet|corp|home|arpa|test|example|"
    rf"box|com|net|org|info|biz|edu|gov|cloud|dev|app|io|ai|co|eu|de|at|ch|fr|es|it|nl|be|pl|uk|us|ca|in|cn|jp|au)(?!{_LEDGE}|-+{_LEDGE}|\.[^\W\d]{_LCHAR}*{_LEDGE}|\.xn--)",
    re.IGNORECASE,
)
#: Any other name with dots whose last part starts with a letter (``gpu01.lab42``): a host too, unless it is a file,
#: a module of the code that runs here, or a name in the code (``self.config``, ``model.embed_tokens.weight``).
_DOTTED = re.compile(
    rf"(?<!{_LCHAR})(?:-+|(?<![\w{_MARKS})\]]\.))(?:{_LABEL}\.)+(?:[^\W\d]{_LCHAR}*{_LEDGE}|xn--[a-z0-9\-]+)(?!{_LEDGE}|-+{_LEDGE}|\.[^\W\d]{_LCHAR}*{_LEDGE}|\.xn--)",
    re.IGNORECASE,
)
#: A cloud machine's name made of its address: ``ip-10-0-0-5``, also in a longer name (``worker-ip-…``, ``node_ip-…``).
_IP_NAME = re.compile(r"(?<![^\W_])ip(?:-\d{1,3}){4}(?![^\W_])", re.IGNORECASE)
_FILES = frozenset("""bin bz2 cfg conf crt csv db dylib gguf gz ini jinja json jsonl key lock log metal metallib pem pid plist
part pyc safetensors sock sqlite tar tgz tmp toml txt whl yaml yml incomplete""".split())
#: Endings of files that are a country's too: a file only with nothing but its own name before them.
_FILES_OR_COUNTRIES = frozenset({"md", "py", "sh", "so"})
_MODULES = frozenset("""aiohttp asyncio builtins concurrent faden_agent fastapi httpcore httpx huggingface_hub json mlx mlx_lm
mlx_vlm multiprocessing numpy os pydantic pydantic_core ray safetensors socket ssl starlette subprocess tokenizers torch
transformers uvicorn vllm vllm_metal""".split())
#: Where a name in Python code starts: the object itself and its class.
_CODE_NAMES = frozenset({"self", "cls"})
#: Starts a model's code shares with host names: kept only when a later part has an underscore, which no
#: host name has (``model.embed_tokens.weight``).
_CODE_NAMES_UNDERSCORED = frozenset({"model", "config", "args", "kwargs"})
_PORT = re.compile(r":\d{1,5}(?!\d)")
#: A relative import around a name: ``from .engine.core import``.
_RELATIVE_FROM = re.compile(r"(?<![\w.])from[ \t]+\.+\Z")
_IMPORT_AFTER = re.compile(r"[ \t]+import\b")
#: An index after a name in code: ``model.layers.12``, ``x.shape.1``; kept only after a start of code.
_INDEX_AFTER = re.compile(r"\.\d")
_INDEXED_STARTS = frozenset({"x"}) | _CODE_NAMES | _CODE_NAMES_UNDERSCORED


def _app_folder(found: re.Match[str]) -> bool:
    """A Mac app's folder in an Applications folder (``/Applications/Docker.app/Contents``) is no host."""
    name = found.group(0).lstrip("-").lower()
    return name.endswith(".app") and name.count(".") == 1 and found.string.endswith("Applications/", 0, found.start())


def _host(found: re.Match[str]) -> str:
    return found.group(0) if _app_folder(found) else "<address>"


def _dotted(found: re.Match[str]) -> str:
    labels = found.group(0).lstrip("-").lower().split(".")
    a_file = labels[-1] in _FILES or (labels[-1] in _FILES_OR_COUNTRIES and len(labels) == 2)
    if a_file or _app_folder(found):
        return found.group(0)
    text, start, end = found.string, found.start(), found.end()
    if _PORT.match(text, end):
        return "<address>"  # a port after it: a host, whatever its first part
    identifiers = all(label.isidentifier() for label in labels)
    if _INDEX_AFTER.match(text, end):  # no host name ends with a number: an index in code, or a host's
        in_code = identifiers and labels[0] in _INDEXED_STARTS and not any(c.isdigit() for c in "".join(labels))
        return found.group(0) if in_code else "<address>"
    if identifiers and _RELATIVE_FROM.search(text, max(0, start - 64), start) and _IMPORT_AFTER.match(text, end):
        return found.group(0)  # from .engine.core import EngineCore
    # A "-" is in no name in Python code: ray.acme-lab.zz is a host.
    code = not any("-" in label for label in labels) and (labels[0] in _MODULES or labels[0] in _CODE_NAMES or (
        labels[0] in _CODE_NAMES_UNDERSCORED and any("_" in label for label in labels[1:])))
    return found.group(0) if code else "<address>"


#: Terminal sequences: OSC and its like up to their end, CSI, and the short ones.
_TERMINAL = re.compile(r"\x1b[\]PX^_][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]?")


def plain(text: str) -> str:
    """*text* without anything a terminal acts on or a reader cannot see (ASVS 5.0 V16.4.1).

    What the engine or a model's files wrote is shown on an administrator's terminal: no escape sequences, no control
    characters, no marks that turn the direction of the text. First of all, so that none can split a word to be replaced.
    """
    text = _TERMINAL.sub("", text).replace("\t", " ")
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"))
    return unicodedata.normalize("NFC", text)  # last: a removed character no longer stands between two to compose


class Scrub:
    """Replaces what names a person, a machine or a secret. Whatever looks like a code goes, needed or not."""

    def __init__(self, names: Iterable[str] = (), models: Iterable[str] = ()) -> None:
        def words(values: Iterable[str]) -> re.Pattern[str] | None:
            found = sorted({plain(v) for v in values if len(plain(v)) >= 3}, key=len, reverse=True)  # as the text
            return re.compile(rf"(?<![\w-])(?:{'|'.join(map(re.escape, found))})(?![\w-])", re.IGNORECASE) if found else None

        folders = set(models)
        repos = {f.removeprefix("models--").replace("--", "/") for f in folders}
        self._models = words(folders | repos)
        self._names = words(names)

    def __call__(self, text: str) -> str:
        text = plain(text)
        if len(text) > MAX_SCRUBBED:
            # Cut between words: half a code would no longer be known as one.
            text = (text[:MAX_SCRUBBED].rsplit(None, 1) or [""])[0] if " " in text[:MAX_SCRUBBED] else "<code>"
        # Each pattern starts only where a word starts: tried at every letter of a long word, it took seconds.
        text = re.sub(r"(?<![a-z0-9+.\-])[a-z0-9+.\-]+://[^\s'\"<>)\]]+", "<address>", text, flags=re.IGNORECASE)
        text = _BEARER.sub(r"\1 <secret>", _SECRET.sub(r"\1<secret>", text))
        text = re.sub(r"(?<![\w.+\-])[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+", "<e-mail>", text)
        text = _DOTTED.sub(_dotted, _HOST.sub(_host, text))  # before the names: a person's can be a part of it
        text = _IP_NAME.sub("<address>", text)  # after the host names: one can start with it
        if self._models:
            text = self._models.sub("<model>", text)
        text = re.sub(r"models--[\w.\-]+", "<model>", text)
        text = re.sub(r"(/(?:Users|home|Volumes)/)[^/\s'\":]+", r"\1<name>", text)
        if self._names:
            text = self._names.sub("<name>", text)
        text = re.sub(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?!\w|\.\d)", "<address>", text)
        text = _IPV6.sub("<address>", text)
        return re.sub(r"(?<![\w/])[A-Za-z0-9_+=\-]{24,}(?![\w/])", "<code>", text)


def _error_names(text: str) -> str:
    found = (m.group(0).rsplit(".", 1)[-1] for m in _ERROR_NAME.finditer(text))
    names = list(dict.fromkeys(name if name in KNOWN_ERRORS else OTHER_ERROR for name in found))
    return ", ".join(names[-5:]) or "no error named"


def _read_end(path: Path) -> list[str]:
    """The last lines of a log of the service's own.

    Never through a link of either kind: this runs as root, and the service's account can write its own log folder.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return []
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return []
        handle.seek(max(0, info.st_size - LOG_BYTES))
        lines = handle.read(LOG_BYTES).decode("utf-8", "replace").splitlines()
    return lines[1:] if info.st_size > LOG_BYTES else lines


def log_summary(lines: Sequence[str], scrub: Scrub) -> list[str]:
    """The warnings and errors in *lines*, each told once with how often and when it came last."""
    entries: list[tuple[str, str, list[str]]] = []
    for line in lines:
        head = _ENTRY.match(line)
        if head:
            when, level, logger, message = head.groups()
            entries.append((when, f"{level} [{logger}]", [message]))
        elif entries:
            entries[-1][2].append(line)
    told: dict[str, tuple[int, str, list[str]]] = {}
    for when, source, body in entries:
        if source.split(" ", 1)[0] not in ("WARNING", "ERROR", "CRITICAL"):
            continue
        if source.endswith("[faden_agent.native.manager]") and re.match(r"Native worker \S+ exited: ", body[0]):
            text = [f"{source} a model's engine exited: {_error_names(chr(10).join(body))}"]
        else:
            text = [f"{source} {scrub(body[0])[:MAX_LINE]}"]
            frames = [f"    {m.group(1)}:{m.group(2)} {m.group(3)}" for m in map(_FRAME.match, body[1:]) if m]
            if frames:
                text += [*frames[-6:], f"    {_error_names(chr(10).join(body[1:]))}"]
        key = re.sub(r"\d+", "0", "\n".join(text))
        count = told.pop(key, (0, "", []))[0]
        told[key] = (count + 1, when, text)  # the last one said goes last
    out: list[str] = []
    for count, when, text in list(told.values())[-MAX_ENTRIES:]:
        out += [f"{when}{f' ({count} times)' if count > 1 else ''} {text[0]}", *text[1:]]
    return out


def _deployments(records: Sequence[dict[str, Any]], scrub: Scrub) -> list[str]:
    out: list[str] = []
    for number, record in enumerate(records, 1):
        served = bool(record.get("ready_at"))
        size = (record.get("model") or {}).get("bytes")
        facts = [
            f"state {record.get('state')}",
            f"model files {size / 2**30:.1f} GB" if isinstance(size, (int, float)) and size else None,
            f"exit code {record['exit_code']}" if record.get("exit_code") is not None else None,
            "answered before" if served else "never became ready",
        ]
        out.append(f"{number}. " + ", ".join(f for f in facts if f))
        error = str(record.get("last_error") or "")
        if error and served:
            out.append(f"    errors named: {_error_names(error)}")
        elif error:
            out += [f"    {scrub(line)[:MAX_LINE]}" for line in error.splitlines()[-20:]]
    return out or ["none"]


def _names_of(folder: Path) -> list[str]:
    try:
        return sorted(p.name for p in folder.iterdir() if not p.name.startswith("."))
    except OSError:
        return []


def make(
    *, version: str, layout: darwin_service.Layout, runner: darwin_service.Runner, env: dict[str, str],
    status: Sequence[str], store: Path, now: float | None = None,
) -> str:
    """The whole report. *env* is the agent's settings, *status* the lines ``status`` adds about this Mac."""
    prefix = "FADEN_NODE_AGENT_"
    backend = urlsplit(env.get(f"{prefix}BACKEND_URL", "")).hostname or ""
    paths = NativePaths.for_state_path(layout.state_file)
    records = [r for r in (read_json_nofollow(p) for p in sorted(paths.workers.glob("*.json"))) if r]
    records.sort(key=lambda r: r.get("created_at") or r.get("ready_at") or 0)
    host = socket.gethostname()
    scrub = Scrub(
        names=[host, host.split(".")[0], backend, os.environ.get("SUDO_USER", ""),
               *(user for user in _names_of(layout.root / "Users") if user != "Shared"),
               *(env.get(prefix + key, "") for key in ("AGENT_ID", "HOST", "ADVERTISE_HOST")),
               *(str(r.get("served_model_name") or "") for r in records)],
        models=[name for name in _names_of(store) if name.startswith("models--")],
    )

    def told(*argv: str) -> str:
        result = runner.run(list(argv))
        return result.stdout.strip() if result.returncode == 0 else "unknown"

    memory = told("/usr/sbin/sysctl", "-n", "hw.memsize")
    boot = re.search(r"sec = (\d+)", told("/usr/sbin/sysctl", "-n", "kern.boottime"))
    try:
        disk = os.statvfs(store)
        free = f"{disk.f_bavail * disk.f_frsize / 10**9:.0f} GB"
    except OSError:
        free = "unknown"
    job = darwin_service.job_state(runner)
    here = backend in ("localhost", "127.0.0.1", "::1")
    lines = [
        "Fadenstack: report about this Mac",
        "Nothing was sent. Addresses, names and codes were replaced; read it before you attach it anywhere.",
        "",
        f"Agent: {version}",
        f"macOS: {told('/usr/bin/sw_vers', '-productVersion')} ({told('/usr/bin/sw_vers', '-buildVersion')})",
        f"Mac: {told('/usr/sbin/sysctl', '-n', 'machdep.cpu.brand_string')}, "
        f"{told('/usr/sbin/sysctl', '-n', 'hw.ncpu')} cores, "
        f"{int(memory) // 2**30 if memory.isdigit() else '?'} GB memory, {free} free for models",
        *([f"Up for {(now or time.time()) - int(boot.group(1)):.0f} seconds"] if boot else []),
        f"Server: {'on this Mac' if here else 'on another machine'}",
        f"Service: {'running' if job.pid else 'not running'}, started {job.runs} times since the Mac started"
        if job.loaded else "Service: not installed",
        f"Engine: {', '.join(_names_of(paths.runtimes)) or 'none yet'}",
        f"Settings made: {', '.join(sorted(k.removeprefix(prefix) for k in env if k.startswith(prefix))) or 'none'}",
        *(scrub(line.strip()) for line in status),
        "",
        "Models hosted here",
        *_deployments(records, scrub),
        "",
        "Warnings and errors of the agent",
        *(log_summary(_read_end(layout.log_file), scrub) or ["none"]),
    ]
    return "\n".join(plain(line) for line in lines) + "\n"  # the facts beside the log too: a state, an engine's name
