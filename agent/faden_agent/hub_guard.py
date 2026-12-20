"""Check the values in a model hub's answers that name files in the ``huggingface_hub`` cache.

``huggingface_hub`` names files in its cache after values in the server's
answers:

- the file id (``X-Linked-Etag``, else ``ETag``, on the answer to its HEAD
  call) names the file's blob, ``blobs/<id>``, and the ``.lock`` and
  ``.incomplete`` files beside it;
- the commit id (``X-Repo-Commit``) names ``.no_exist/<commit>/`` when the
  server says a file does not exist;
- the commit id in a repository's details (``sha``) names
  ``snapshots/<sha>`` and ``trees/<sha>.json``, and a caller that passes it on
  as the revision names ``refs/<revision>`` with it;
- the LFS hash in a file list names the blob of a file the cache knows from
  that list.

The server may be a mirror set with ``HF_ENDPOINT``, and answers may pass a
proxy, so these values are input from outside. Each must be in the Hub's own
form before the library uses it (ASVS 5.0 V5.3.2, V2.2.1):

- a file id and an LFS hash must be plain names: letters, digits, ``_`` and ``-``;
- a commit id must be 40 lower-case hexadecimal digits, as the Hub writes it.

The checks hook in through the library's public ``set_client_factory`` (a
response hook on its HTTP client, which sees every answer before the library
reads it) and by wrapping ``HfApi``'s details and file-list calls. ``require``
comes before every download. It stops the download when the library's version
was not tested with these checks, or when a check is not in place: a library
that changed may name its files in new ways, so the download fails closed.

``install`` also sets the library's ``HF_HUB_DISABLE_TELEMETRY``. Without it,
the library's first call to a server fetches a list of AI agent tools from it
(``/api/agent-harnesses``), keeps the list under ``HF_HOME``, and names a tool
it finds in the environment in its User-Agent; it also names the installed
torch version. A download needs none of this, so it is not sent (ASVS 5.0
V14.2.3). ``require`` stops a download when the setting is off.

The agent and the backend each carry this file, byte for byte the same; a test
in each compares them.
"""

from __future__ import annotations

import functools
import importlib
import re
import threading
from collections.abc import Callable, Iterator
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urljoin, urlsplit

#: Versions of ``huggingface_hub`` these checks were tested with: a fake server
#: sends each value (tests/test_hub_guard.py). Add a version only with those
#: tests passing on it.
TESTED_VERSIONS = frozenset({"1.32.0", "2.8.0"})

_PLAIN_NAME = re.compile(r"[A-Za-z0-9_-]+")
_COMMIT_ID = re.compile(r"[0-9a-f]{40}")
#: An ETag header the library makes a plain name of: ``W/`` and quotes around one.
_ETAG_HEADER = re.compile(r'(?:W/)?"?[A-Za-z0-9_-]+"?')

#: ``HfApi`` calls whose answer carries a commit id; ``repo_info`` goes through them.
_DETAILS = ("model_info", "dataset_info", "space_info")
_FILE_LIST = "list_repo_tree"
_MARK = "_faden_hub_guard"

_lock = threading.Lock()
#: Whether ``install`` has run in this process.
_state = {"installed": False}


class HubAnswerRefusedError(ValueError):
    """The hub's server sent a value that would name a file in the cache, and it is not a plain one."""


class HubGuardUnavailableError(RuntimeError):
    """The checks cannot be put in place, so nothing is downloaded."""


def _refused(what: str, value: object) -> HubAnswerRefusedError:
    shown = str(value)
    if len(shown) > 80:
        shown = shown[:80] + "..."
    return HubAnswerRefusedError(
        f"The model hub sent a {what} that cannot name a file in the cache: {shown!r}. "
        "Nothing was written, and the download stops."
    )


def check_commit(value: object, what: str = "commit id") -> None:
    """Refuse *value* unless it is None or 40 lower-case hexadecimal digits."""
    if value is None:
        return
    if not isinstance(value, str) or not _COMMIT_ID.fullmatch(value):
        raise _refused(what, value)


def check_name(value: object, what: str) -> None:
    """Refuse *value* unless it is None or a plain name: letters, digits, ``_`` and ``-``."""
    if value is None:
        return
    if not isinstance(value, str) or not _PLAIN_NAME.fullmatch(value):
        raise _refused(what, value)


def check_etag(header: str) -> None:
    """Refuse an ETag header unless the library makes a plain name of it.

    The library drops ``W/`` and quotes (``_normalize_etag``). The header may
    hold nothing else, and what is left must be a plain name.
    """
    if not _ETAG_HEADER.fullmatch(header):
        raise _refused("file id (ETag)", header)
    check_name(header.lstrip("W/").strip('"'), "file id (ETag)")


def check_file_name(value: object) -> None:
    """Refuse a file name from a repository's details that could leave the folder it is joined to.

    A relative path with ``/`` between its parts: no ``..``, no backslash, no
    ``:`` (a Windows drive) and no empty part.
    """
    if not isinstance(value, str) or not value or "\\" in value or ":" in value or "\x00" in value:
        raise _refused("file name", value)
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in value.split("/")):
        raise _refused("file name", value)


def _followed(response: Any) -> bool:
    """Whether the library follows this redirect itself, so it reads the next answer instead.

    The library follows a redirect to the same host or to another Hub host.
    Only the same host is counted here: every answer it may read is checked.
    """
    if not getattr(response, "has_redirect_location", False):
        return False
    url = str(response.request.url)
    target = urljoin(url, response.headers.get("Location", ""))
    return (urlsplit(target).hostname or "").lower() == (urlsplit(url).hostname or "").lower()


def _check_answer(response: Any) -> None:
    """The response hook: refuse an answer whose commit id or file id would make a bad file name."""
    check_commit(response.headers.get("X-Repo-Commit"), "commit id (X-Repo-Commit)")
    if response.request.method == "HEAD" and not _followed(response):
        etag = response.headers.get("X-Linked-Etag") or response.headers.get("ETag")
        if etag is not None:
            check_etag(etag)


def _checked_details(call: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(call)
    def details(self: Any, *args: Any, **kwargs: Any) -> Any:
        info = call(self, *args, **kwargs)
        check_commit(getattr(info, "sha", None), "commit id (sha) in the repository's details")
        return info

    setattr(details, _MARK, True)
    return details


def _checked_file_list(call: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(call)
    def file_list(self: Any, *args: Any, **kwargs: Any) -> Iterator[Any]:
        for entry in call(self, *args, **kwargs):
            lfs = getattr(entry, "lfs", None)
            if lfs is not None:
                check_name(getattr(lfs, "sha256", None), "file id (LFS hash) in the file list")
            yield entry

    setattr(file_list, _MARK, True)
    return file_list


def install() -> None:
    """Put the checks in place, once per process; HubGuardUnavailableError when they cannot be."""
    with _lock:
        if _state["installed"]:
            return
        try:
            # Loaded here, not with this module: the library is large, and only a download needs it.
            huggingface_hub = importlib.import_module("huggingface_hub")
            # HfApi from its own module: the class itself, whatever the package exports.
            hf_api = importlib.import_module("huggingface_hub.hf_api")
            http = importlib.import_module("huggingface_hub.utils._http")
            constants = importlib.import_module("huggingface_hub.constants")
        except ImportError as exc:
            raise HubGuardUnavailableError(f"huggingface_hub cannot be loaded: {exc}") from exc
        version = str(getattr(huggingface_hub, "__version__", ""))
        if version not in TESTED_VERSIONS:
            raise HubGuardUnavailableError(
                f"huggingface_hub {version or '(unknown version)'} was not tested with the checks of the "
                f"hub's answers (tested: {', '.join(sorted(TESTED_VERSIONS))}), so nothing is downloaded."
            )
        default_factory = getattr(http, "default_client_factory", None)
        set_client_factory = getattr(huggingface_hub, "set_client_factory", None)
        if default_factory is None or set_client_factory is None:
            raise HubGuardUnavailableError(
                "huggingface_hub offers no way to check the hub's answers, so nothing is downloaded."
            )

        def checked_client() -> Any:
            client = default_factory()
            hooks = dict(client.event_hooks)
            hooks["response"] = [*hooks.get("response", []), _check_answer]
            client.event_hooks = hooks
            return client

        api = hf_api.HfApi
        for name in _DETAILS:
            call = getattr(api, name)
            if not getattr(call, _MARK, False):
                setattr(api, name, _checked_details(call))
        call = getattr(api, _FILE_LIST)
        if not getattr(call, _MARK, False):
            setattr(api, _FILE_LIST, _checked_file_list(call))
        set_client_factory(checked_client)
        # Read on every call (utils/_headers.py), so this holds for clients made before it.
        constants.HF_HUB_DISABLE_TELEMETRY = True
        _state["installed"] = True


def require() -> None:
    """Stop unless every check is in place; puts them in place on first use. Call it before a download."""
    install()
    client = importlib.import_module("huggingface_hub").get_session()
    api = importlib.import_module("huggingface_hub.hf_api").HfApi
    if _check_answer not in client.event_hooks.get("response", []):
        raise HubGuardUnavailableError(
            "The check of the hub's answers is not on the library's HTTP client, so nothing is downloaded."
        )
    for name in (*_DETAILS, _FILE_LIST):
        if not getattr(getattr(api, name, None), _MARK, False):
            raise HubGuardUnavailableError(f"HfApi.{name} is not checked, so nothing is downloaded.")
    if importlib.import_module("huggingface_hub.constants").HF_HUB_DISABLE_TELEMETRY is not True:
        raise HubGuardUnavailableError(
            "huggingface_hub would send its telemetry and fetch its agent list, so nothing is downloaded."
        )
