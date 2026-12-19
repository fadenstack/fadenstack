"""The checks of a hub's answers (``hub_guard``) before the backend's downloads name files after them.

A fake hub on 127.0.0.1 answers as each test tells it, and the real
``huggingface_hub`` talks to it: through the model download
(``tasks._run_download_sync``, also its ``snapshot_download`` fallback) and
through the marketplace's detail view, which fetches config.json and
README.md. Each value the library makes a file name of gets a test: the
download stops, and nothing is written outside the cache (ASVS 5.0 V5.3.2).
Real-looking answers still download, and an untested library version stops a
download before the first request.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from faden_backend.services.llm import hub_guard, tasks
from faden_backend.services.marketplace import hub as marketplace_hub

REPO = "fake/model"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
ESCAPE = "../../../ESCAPED"
CONFIG = b'{"model_type": "fake"}'
README = (
    b"# Fake\n\nA fake model that a test serves from a fake hub on this machine, "
    b"to check what the download does with the hub's answers.\n"
)


class FakeHub:
    """A hub that answers as the test sets it, and notes every request."""

    def __init__(self) -> None:
        self.sha: Any = COMMIT
        self.files: dict[str, bytes] = {"config.json": CONFIG}
        self.list_siblings = True
        self.commit_header = COMMIT
        self.etag: str | None = None  # None: the file's own hash, quoted, as the Hub sends it
        self.etag_header = "ETag"
        self.missing: set[str] = set()
        self.tree_lfs_oid: str | None = None
        #: "same": /resolve/ sends each file to another path here; "other": to another host.
        self.redirect: str | None = None
        self.requests: list[str] = []
        self.user_agents: list[str] = []
        self.url = ""

    def answer(self, method: str, target: str) -> tuple[int, dict[str, str], bytes]:
        """Status, headers and body for one request."""
        self.requests.append(f"{method} {target}")
        parts = urlsplit(target).path.strip("/").split("/")
        if parts[:2] == ["api", "agent-harnesses"]:
            # The Hub's list of AI agent tools: a library that reads it names a tool it finds.
            registry = {"standardEnvVars": ["AI_AGENT"], "harnesses": {"test-agent": {}}}
            return 200, {"Content-Type": "application/json"}, json.dumps(registry).encode()
        if parts[:2] == ["api", "models"]:
            if "tree" in parts:
                return self._file_list()
            return self._details()
        if "/".join(parts[:3]) == f"{REPO}/resolve":
            name = "/".join(parts[4:])
            return self._moved(name) if self.redirect else self._file(name)
        if parts[0] == "cdn":
            return self._file("/".join(parts[1:]))
        return 404, {}, b""

    def _file_list(self) -> tuple[int, dict[str, str], bytes]:
        entries = []
        for name, body in self.files.items():
            entry: dict[str, Any] = {"type": "file", "path": name, "size": len(body), "oid": "b" * 40}
            if self.tree_lfs_oid is not None:
                entry["lfs"] = {"oid": self.tree_lfs_oid, "size": len(body), "pointerSize": 134}
                entry["xetHash"] = "c" * 64
            entries.append(entry)
        return 200, {"Content-Type": "application/json"}, json.dumps(entries).encode()

    def _details(self) -> tuple[int, dict[str, str], bytes]:
        siblings = [{"rfilename": name, "size": len(body)} for name, body in self.files.items()]
        details = {
            "id": REPO, "modelId": REPO, "sha": self.sha, "private": False,
            "siblings": siblings if self.list_siblings else [],
        }
        return 200, {"Content-Type": "application/json"}, json.dumps(details).encode()

    def _file(self, name: str) -> tuple[int, dict[str, str], bytes]:
        if name in self.missing or name not in self.files:
            return 404, {"X-Error-Code": "EntryNotFound", "X-Repo-Commit": self.commit_header}, b""
        body = self.files[name]
        etag = self.etag or f'"{hashlib.sha1(body, usedforsecurity=False).hexdigest()}"'
        return 200, {"X-Repo-Commit": self.commit_header, self.etag_header: etag}, body

    def _moved(self, name: str) -> tuple[int, dict[str, str], bytes]:
        """A redirect for a file: to another path on this host, or to another host as to the Hub's CDN."""
        if self.redirect == "same":
            return 307, {"Location": f"/cdn/{name}"}, b""
        body = self.files.get(name, b"")
        cdn = self.url.replace("127.0.0.1", "localhost")
        return 302, {
            "Location": f"{cdn}/cdn/{name}",
            "X-Repo-Commit": self.commit_header,
            "X-Linked-Etag": self.etag or f'"{hashlib.sha256(body).hexdigest()}"',
            "X-Linked-Size": str(len(body)),
        }, b""

    def handler(self) -> type[BaseHTTPRequestHandler]:
        """The request handler for a server that answers as this hub."""
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _answer(self) -> None:
                hub.user_agents.append(self.headers.get("User-Agent", ""))
                status, headers, body = hub.answer(self.command, self.path)
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = _answer  # noqa: N815 - the names http.server calls
            do_HEAD = _answer  # noqa: N815 - the names http.server calls

        return Handler


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeHub]:
    import huggingface_hub
    from huggingface_hub import constants

    fake = FakeHub()
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # Only the fake hub is reachable: anything else goes to a closed port.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("HF_ENDPOINT", fake.url)
    monkeypatch.setattr(constants, "ENDPOINT", fake.url)
    monkeypatch.setattr(
        constants, "HUGGINGFACE_CO_URL_TEMPLATE", fake.url + "/{repo_id}/resolve/{revision}/{filename}"
    )
    huggingface_hub.close_session()  # the next client reads the environment above
    marketplace_hub.clear_cache()
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
        huggingface_hub.close_session()
        marketplace_hub.clear_cache()


def _outside(root: Path, cache: Path) -> list[str]:
    """Everything under *root* that is neither in *cache* nor one of its folders."""
    keep = {cache, *cache.parents}
    return sorted(
        str(p.relative_to(root)) for p in root.rglob("*") if p not in keep and cache not in p.parents
    )


def _download(tmp_path: Path) -> tuple[Path, str]:
    cache = tmp_path / "a" / "b" / "cache"
    snapshot = tasks._run_download_sync(REPO, "main", str(cache), None, lambda pct: None)  # noqa: SLF001
    return cache, snapshot


def test_answers_like_the_hubs_still_download(hub: FakeHub, tmp_path: Path) -> None:
    cache, snapshot = _download(tmp_path)
    assert Path(snapshot) == cache / "models--fake--model" / "snapshots" / COMMIT
    assert (Path(snapshot) / "config.json").read_bytes() == CONFIG
    assert _outside(tmp_path, cache) == []


def test_the_whole_repository_still_downloads_when_the_details_list_no_files(hub: FakeHub, tmp_path: Path) -> None:
    hub.list_siblings = False
    cache, snapshot = _download(tmp_path)
    assert (Path(snapshot) / "config.json").read_bytes() == CONFIG
    assert _outside(tmp_path, cache) == []


@pytest.mark.parametrize("header", ["ETag", "X-Linked-Etag"])
@pytest.mark.parametrize("etag", [f'"{ESCAPE}"', ESCAPE, '"a/b"'])
def test_a_file_id_that_is_not_a_plain_name_stops_the_download(
    hub: FakeHub, tmp_path: Path, header: str, etag: str,
) -> None:
    hub.etag_header, hub.etag = header, etag
    cache = tmp_path / "a" / "b" / "cache"
    with pytest.raises(hub_guard.HubAnswerRefusedError, match="file id"):
        _download(tmp_path)
    assert _outside(tmp_path, cache) == []


def test_a_commit_id_on_a_missing_file_stops_the_download(hub: FakeHub, tmp_path: Path) -> None:
    hub.missing = {"config.json"}
    hub.commit_header = ESCAPE
    cache = tmp_path / "a" / "b" / "cache"
    with pytest.raises(hub_guard.HubAnswerRefusedError, match="X-Repo-Commit"):
        _download(tmp_path)
    assert not list(cache.rglob(".no_exist"))
    assert _outside(tmp_path, cache) == []


@pytest.mark.parametrize("siblings", [True, False], ids=["file by file", "whole repository"])
def test_a_commit_id_in_the_details_that_is_not_one_stops_the_download(
    hub: FakeHub, tmp_path: Path, siblings: bool,
) -> None:
    hub.list_siblings = siblings
    hub.sha = ESCAPE
    cache = tmp_path / "a" / "b" / "cache"
    with pytest.raises(hub_guard.HubAnswerRefusedError, match="sha"):
        _download(tmp_path)
    assert _outside(tmp_path, cache) == []
    assert not any(r.startswith("HEAD") for r in hub.requests), "no file was asked for"


def test_an_lfs_hash_in_the_file_list_stops_the_whole_repository_download(
    hub: FakeHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from huggingface_hub import file_download

    def storage(*, incomplete_path: Path, **_: Any) -> None:
        """The Xet storage behind the hub delivers the file; a mirror names its own."""
        incomplete_path.write_bytes(CONFIG)

    monkeypatch.setattr(file_download, "xet_get", storage)
    hub.list_siblings = False
    hub.tree_lfs_oid = ESCAPE
    cache = tmp_path / "a" / "b" / "cache"
    with pytest.raises(hub_guard.HubAnswerRefusedError, match="LFS hash"):
        _download(tmp_path)
    assert _outside(tmp_path, cache) == []


def test_an_untested_library_version_downloads_nothing(
    hub: FakeHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import huggingface_hub

    monkeypatch.setattr(hub_guard, "_state", {"installed": False})
    monkeypatch.setattr(huggingface_hub, "__version__", "99.0.0")
    with pytest.raises(hub_guard.HubGuardUnavailableError, match="not tested"):
        _download(tmp_path)
    assert hub.requests == []


@pytest.mark.anyio
async def test_the_marketplace_fetches_config_and_readme_with_good_answers(
    hub: FakeHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = tmp_path / "a" / "b" / "cache"
    monkeypatch.setattr(marketplace_hub, "METADATA_CACHE", cache)
    hub.files = {"config.json": CONFIG, "README.md": README}
    detail = await marketplace_hub.HubClient().detail(REPO)
    assert detail["summary"]
    assert _outside(tmp_path, cache) == []


@pytest.mark.anyio
async def test_the_marketplace_writes_nothing_outside_its_cache_for_a_bad_file_id(
    hub: FakeHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = tmp_path / "a" / "b" / "cache"
    monkeypatch.setattr(marketplace_hub, "METADATA_CACHE", cache)
    hub.files = {"config.json": CONFIG, "README.md": README}
    hub.etag = f'"{ESCAPE}"'
    detail = await marketplace_hub.HubClient().detail(REPO)
    assert detail["summary"] is None, "the card stands; README.md was not fetched"
    assert _outside(tmp_path, cache) == []


@pytest.mark.anyio
async def test_the_marketplace_fetches_no_file_with_an_untested_library(
    hub: FakeHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import huggingface_hub

    cache = tmp_path / "a" / "b" / "cache"
    monkeypatch.setattr(marketplace_hub, "METADATA_CACHE", cache)
    monkeypatch.setattr(hub_guard, "_state", {"installed": False})
    monkeypatch.setattr(huggingface_hub, "__version__", "99.0.0")
    hub.files = {"config.json": CONFIG, "README.md": README}
    detail = await marketplace_hub.HubClient().detail(REPO)
    assert detail["summary"] is None
    assert not any("/resolve/" in r for r in hub.requests)
    assert not cache.exists()


@pytest.mark.parametrize("where", ["same", "other"])
def test_answers_behind_a_redirect_still_download(hub: FakeHub, tmp_path: Path, where: str) -> None:
    hub.redirect = where
    cache, got = _download(tmp_path)
    assert (Path(got) / "config.json").read_bytes() == CONFIG
    assert any(r.startswith("GET /cdn/") for r in hub.requests)
    assert _outside(tmp_path, cache) == []


def test_a_file_id_behind_a_redirect_to_another_path_is_checked(hub: FakeHub, tmp_path: Path) -> None:
    hub.redirect, hub.etag = "same", f'"{ESCAPE}"'
    cache = tmp_path / "a" / "b" / "cache"
    with pytest.raises(hub_guard.HubAnswerRefusedError, match="file id"):
        _download(tmp_path)
    assert any(r.startswith("HEAD /cdn/") for r in hub.requests)
    assert _outside(tmp_path, cache) == []


def test_a_file_id_on_a_redirect_to_another_host_is_checked(hub: FakeHub, tmp_path: Path) -> None:
    hub.redirect, hub.etag = "other", f'"{ESCAPE}"'
    cache = tmp_path / "a" / "b" / "cache"
    with pytest.raises(hub_guard.HubAnswerRefusedError, match="file id"):
        _download(tmp_path)
    assert not any("/cdn/" in r for r in hub.requests)
    assert _outside(tmp_path, cache) == []


def test_a_commit_id_on_a_missing_file_after_a_redirect_stops_the_download(hub: FakeHub, tmp_path: Path) -> None:
    hub.redirect, hub.missing, hub.commit_header = "same", {"config.json"}, ESCAPE
    cache = tmp_path / "a" / "b" / "cache"
    with pytest.raises(hub_guard.HubAnswerRefusedError, match="X-Repo-Commit"):
        _download(tmp_path)
    assert "HEAD /cdn/config.json" in hub.requests
    assert not list(cache.rglob(".no_exist"))
    assert _outside(tmp_path, cache) == []


def test_a_direct_call_of_the_library_is_checked_too(hub: FakeHub, tmp_path: Path) -> None:
    import huggingface_hub

    hub_guard.require()
    hub.etag = f'"{ESCAPE}"'
    cache = tmp_path / "a" / "b" / "cache"
    with pytest.raises(hub_guard.HubAnswerRefusedError, match="file id"):
        huggingface_hub.hf_hub_download(REPO, "config.json", revision=COMMIT, cache_dir=str(cache))
    assert _outside(tmp_path, cache) == []


def test_a_download_sends_no_telemetry_and_fetches_no_agent_list(
    hub: FakeHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The library would fetch the Hub's list of AI agent tools and name one found here in its User-Agent."""
    from huggingface_hub import constants
    from huggingface_hub.utils import _detect_agent

    kept = tmp_path / "agent_harnesses.json"
    monkeypatch.setattr(constants, "AGENT_HARNESSES_PATH", str(kept))
    monkeypatch.setattr(_detect_agent, "_registry", None)
    monkeypatch.setenv("AI_AGENT", "test-agent")
    _download(tmp_path)
    assert hub.user_agents, "the download asked the fake hub"
    assert not any("agent-harnesses" in r for r in hub.requests)
    assert not any("; agent/" in ua for ua in hub.user_agents)
    assert not kept.exists()


def test_a_download_stops_when_the_library_would_send_telemetry(
    hub: FakeHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from huggingface_hub import constants

    hub_guard.require()
    monkeypatch.setattr(constants, "HF_HUB_DISABLE_TELEMETRY", False)
    with pytest.raises(hub_guard.HubGuardUnavailableError, match="telemetry"):
        _download(tmp_path)
    assert hub.requests == []


def test_the_tested_versions_include_the_one_installed() -> None:
    import huggingface_hub

    assert huggingface_hub.__version__ in hub_guard.TESTED_VERSIONS


def test_the_agent_has_the_same_file() -> None:
    """The agent is its own package, so the checks are written twice: byte for byte the same text."""
    here = Path(hub_guard.__file__)
    agent = Path(__file__).resolve().parents[2] / "agent" / "faden_agent" / "hub_guard.py"
    if not agent.exists():
        pytest.skip("the agent package is not next to the backend here")

    def text(p: Path) -> str:
        return p.read_bytes().decode("utf-8").replace("\r\n", "\n")

    assert text(here) == text(agent)
