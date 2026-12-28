"""Models in the host's Hugging Face cache: chosen by an administrator, then sent from there.

Found on one machine that runs the server and the models: every model in the
host's cache appeared on the Models page when the tab opened, and hosting one
downloaded it again into the server's store, at the newest revision rather
than the cached one.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from faden_backend.services.llm import artifacts
from faden_backend.services.llm import service as llm_service_mod
from faden_backend.services.llm.service import LLMService

COMMIT = "0123456789abcdef0123456789abcdef01234567"


def _cached(cache: Path, repo_id: str, *, weights: bool = True) -> Path:
    """A Hugging Face cache entry with one blob linked from its snapshot (copies, not links)."""
    folder = cache / ("models--" + repo_id.replace("/", "--"))
    (folder / "refs").mkdir(parents=True)
    (folder / "refs" / "main").write_text(COMMIT)
    snapshot = folder / "snapshots" / COMMIT
    snapshot.mkdir(parents=True)
    (folder / "blobs").mkdir()
    (snapshot / "config.json").write_bytes(b"{}")
    if weights:
        (folder / "blobs" / ("a" * 64)).write_bytes(b"\0" * 64)
        (snapshot / "model.safetensors").write_bytes(b"\0" * 64)
    return folder


@pytest.fixture()
def caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    store, host = tmp_path / "store", tmp_path / "host-hf-cache"
    store.mkdir()
    host.mkdir()
    monkeypatch.setattr(llm_service_mod.settings, "model_store_root", str(store))
    monkeypatch.setattr(llm_service_mod.settings, "host_hf_cache_dir", str(host))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    return store, host


async def _scan(**kwargs: Any) -> list[dict[str, Any]]:
    created: list[dict[str, Any]] = []

    async def create(**kw: Any) -> SimpleNamespace:
        created.append(kw)
        return SimpleNamespace(id=len(created), **kw)

    model_dao = SimpleNamespace(list_all=AsyncMock(return_value=[]), create=create)
    artifact_dao = SimpleNamespace(create_batch=AsyncMock())
    await LLMService.__new__(LLMService).auto_import_hf_cache(model_dao, artifact_dao, **kwargs)
    return created


@pytest.mark.anyio
async def test_the_scan_when_the_tab_opens_reads_only_the_servers_store(caches: tuple[Path, Path]) -> None:
    store, host = caches
    _cached(store, "Qwen/Qwen3-0.6B")
    _cached(host, "Qwen/Qwen3-Embedding-0.6B")

    assert [m["hf_repo_id"] for m in await _scan()] == ["Qwen/Qwen3-0.6B"]


@pytest.mark.anyio
async def test_an_administrators_scan_brings_in_the_host_cache_at_its_cached_commit(
    caches: tuple[Path, Path],
) -> None:
    _store, host = caches
    _cached(host, "Qwen/Qwen3-Embedding-0.6B")

    created = await _scan(host_cache=True)

    assert [(m["hf_repo_id"], m["hf_revision"]) for m in created] == [("Qwen/Qwen3-Embedding-0.6B", COMMIT)]


def test_a_model_only_the_host_has_is_sent_from_the_host_cache(caches: tuple[Path, Path]) -> None:
    _store, host = caches
    folder = _cached(host, "Qwen/Qwen3-Embedding-0.6B")

    assert artifacts.model_cache_dir("Qwen/Qwen3-Embedding-0.6B") == folder
    assert artifacts.server_has_files("Qwen/Qwen3-Embedding-0.6B")


def test_the_servers_own_copy_comes_first(caches: tuple[Path, Path]) -> None:
    store, host = caches
    own = _cached(store, "Qwen/Qwen3-Embedding-0.6B")
    _cached(host, "Qwen/Qwen3-Embedding-0.6B")

    assert artifacts.model_cache_dir("Qwen/Qwen3-Embedding-0.6B") == own


def test_an_empty_folder_in_the_store_does_not_hide_the_host_copy(caches: tuple[Path, Path]) -> None:
    store, host = caches
    _cached(store, "Qwen/Qwen3-Embedding-0.6B", weights=False)  # a download that never got a file
    folder = _cached(host, "Qwen/Qwen3-Embedding-0.6B")

    assert artifacts.model_cache_dir("Qwen/Qwen3-Embedding-0.6B") == folder


def test_without_a_host_cache_only_the_store_is_read(caches: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    store, host = caches
    _cached(host, "Qwen/Qwen3-Embedding-0.6B")
    monkeypatch.setattr(llm_service_mod.settings, "host_hf_cache_dir", "")

    assert artifacts.model_cache_dir("Qwen/Qwen3-Embedding-0.6B") is None
    partial = _cached(store, "Qwen/Qwen3-Embedding-0.6B", weights=False)
    assert artifacts.model_cache_dir("Qwen/Qwen3-Embedding-0.6B") == partial  # its partial download is still seen
