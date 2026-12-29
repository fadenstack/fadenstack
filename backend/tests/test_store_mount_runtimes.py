"""A model container started here mounts the model store as Docker holds it for the backend, read-only.

The backend runs in a container, so its store path means nothing to Docker. A runtime's save and its creation
both hand the model container what holds the store there: the volume, or the host folder
(``services/llm/store_mount.py``, ASVS 5.0 V13.2.2). A store Docker cannot share starts nothing.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.llm_dao import ArtifactDAO
from faden_backend.services.llm import store_mount
from faden_backend.settings import settings
from tests.test_engine_port_bind import (  # noqa: F401 - fixture used by name
    API,
    _FakeDocker,
    _runtime_made_earlier,
    _superuser,
    docker,
)

STORE = "/srv/faden/models"
OWN = "backend-own-container"


def _backend_with(fake: _FakeDocker, monkeypatch: pytest.MonkeyPatch, *mounts: dict[str, Any]) -> None:
    """The backend runs in container OWN, which Docker made with *mounts*."""
    monkeypatch.setattr(settings, "model_store_root", STORE)
    monkeypatch.setattr(store_mount, "own_container_id", lambda: OWN)
    fake.made[OWN] = {"Mounts": list(mounts)}


_VOLUME = {"Type": "volume", "Name": "faden_models", "Source": "/var/lib/docker/volumes/faden_models/_data",
           "Destination": STORE}


async def test_a_save_mounts_the_store_s_volume_read_only(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, docker: _FakeDocker,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = await _runtime_made_earlier(dbsession, docker)
    await _superuser(dbsession, fastapi_app)
    _backend_with(docker, monkeypatch, _VOLUME)

    response = await client.patch(f"{API}/{runtime.id}", json={"generic_config": {"max_model_len": 4096}})
    assert response.status_code == 200, response.text
    assert docker.created[-1]["volumes"] == ["faden_models:/data/hf-cache:ro"]


async def test_a_new_runtime_mounts_the_store_s_host_folder_read_only(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, docker: _FakeDocker,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    earlier = await _runtime_made_earlier(dbsession, docker)
    await ArtifactDAO(session=dbsession).create_batch(
        earlier.model_id, [{"format": "safetensors", "path": "model.safetensors", "size_bytes": 1}],
    )
    await _superuser(dbsession, fastapi_app)
    _backend_with(docker, monkeypatch, {"Type": "bind", "Source": "/opt/faden/data", "Destination": "/srv/faden"})

    response = await client.post(f"{API}/", json={
        "name": "store-check", "provider_id": str(earlier.provider_id), "model_id": str(earlier.model_id),
    })
    assert response.status_code == 201, response.text
    assert docker.created[-1]["volumes"] == ["/opt/faden/data/models:/data/hf-cache:ro"]


async def test_a_store_docker_cannot_share_starts_nothing(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, docker: _FakeDocker,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = await _runtime_made_earlier(dbsession, docker)
    await _superuser(dbsession, fastapi_app)
    _backend_with(docker, monkeypatch, {"Type": "tmpfs", "Source": "", "Destination": STORE})

    response = await client.patch(f"{API}/{runtime.id}", json={"generic_config": {"max_model_len": 4096}})
    assert response.status_code == 400, response.text
    assert "Docker cannot share" in response.json()["detail"]
    assert docker.created == []
    assert docker.started == []
