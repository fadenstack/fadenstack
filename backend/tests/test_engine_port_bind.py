"""A runtime on this server's Docker publishes the engine's port on the loopback address only.

vLLM asks no credential of a caller, so its port is for this machine alone
(``services/llm/port_bind.py``, ASVS 5.0 V13.2.1). A container made earlier
with a port on every address does not start as it is; a save makes it anew.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from aiodocker.exceptions import DockerError
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.llm_dao import ModelDAO, ProviderDAO
from faden_backend.db.models.llm import (
    LLMRuntime,
    ModelSource,
    ModelStatus,
    ProviderTarget,
    ProviderType,
    RuntimeStatus,
)
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.llm.gateway_sync import GatewaySyncService
from faden_backend.services.llm.port_bind import LOOPBACK_BIND, open_bindings
from faden_backend.services.llm.service import LLMService
from faden_backend.web.api.llm.dependencies import get_llm_service

API = "/api/llm/runtimes"


def _made_with(*entries: dict[str, str]) -> dict[str, Any]:
    return {"HostConfig": {"PortBindings": {"8000/tcp": list(entries)}}}


@pytest.mark.parametrize(
    ("entry", "found"),
    [
        ({"HostIp": "", "HostPort": "18000"}, ["*:18000"]),
        ({"HostIp": "0.0.0.0", "HostPort": "18000"}, ["0.0.0.0:18000"]),  # noqa: S104 - the open port under test
        ({"HostIp": "::", "HostPort": "18000"}, ["[::]:18000"]),
        ({"HostIp": "192.0.2.10", "HostPort": "18000"}, ["192.0.2.10:18000"]),
        ({"HostIp": "0.0.0.0", "HostPort": ""}, ["0.0.0.0:8000"]),  # noqa: S104 - the open port under test
        ({"HostIp": "127.0.0.1", "HostPort": "18000"}, []),
        ({"HostIp": "127.0.0.2", "HostPort": "18000"}, []),
        ({"HostIp": "::1", "HostPort": "18000"}, []),
    ],
)
def test_a_port_beyond_this_machine_is_found(entry: dict[str, str], found: list[str]) -> None:
    assert open_bindings(_made_with(entry)) == found


def test_a_container_with_no_published_port_has_none_open() -> None:
    assert open_bindings({}) == []
    assert open_bindings(None) == []
    assert open_bindings({"HostConfig": {"PortBindings": None}}) == []
    assert open_bindings(_made_with()) == []


class _FakeDocker:
    """Docker as far as a runtime's start and save need it; it keeps what each container was made with."""

    def __init__(self) -> None:
        self.made: dict[str, dict[str, Any]] = {}
        self.created: list[dict[str, Any]] = []
        self.started: list[str] = []

    async def create_container(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        ref = f"c-{len(self.created)}"
        self.made[ref] = {"HostConfig": {"PortBindings": kwargs.get("ports") or {}}}
        ports = {port: [{"HostIp": e["HostIp"], "HostPort": "18000"} for e in bound]
                 for port, bound in (kwargs.get("ports") or {}).items()}
        return {"Id": ref, "NetworkSettings": {"Ports": ports}}

    async def inspect_container(self, ref: str) -> dict[str, Any]:
        return self.made[ref]

    async def start(self, ref: str) -> None:
        self.started.append(ref)

    async def restart(self, ref: str) -> None:
        self.started.append(ref)

    async def stop(self, ref: str) -> None:
        return None

    async def delete(self, ref: str, force: bool = False) -> None:
        self.made.pop(ref, None)


@pytest.fixture
def docker(fastapi_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> _FakeDocker:
    from faden_backend.services.llm.adapters import vllm as vllm_adapter

    monkeypatch.setattr(vllm_adapter, "detect_gpus", lambda: SimpleNamespace(
        primary_vendor=vllm_adapter.GpuVendor.UNKNOWN, primary_compute_api=None, has_gpu=False,
    ))
    fake = _FakeDocker()
    service = LLMService(fake, gateway_sync=GatewaySyncService(None))  # type: ignore[arg-type]
    fastapi_app.dependency_overrides[get_llm_service] = lambda: service
    return fake


async def _superuser(dbsession: AsyncSession, fastapi_app: FastAPI) -> None:
    user = User(
        id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex}@test.local", hashed_password="x",  # noqa: S106 - never signs in
        is_active=True, is_verified=True, is_superuser=True,
    )
    dbsession.add(user)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: user


async def _runtime_made_earlier(dbsession: AsyncSession, docker: _FakeDocker) -> LLMRuntime:
    """A Local Docker runtime whose container was made with the port on every address."""
    provider = await ProviderDAO(session=dbsession).create(
        name=f"vllm-{uuid.uuid4().hex[:6]}", type_=ProviderType.VLLM, target=ProviderTarget.LOCAL_DOCKER,
        endpoint_url="http://vllm:8000/v1", capabilities={}, extra_params={},
    )
    model = await ModelDAO(session=dbsession).create(
        display_name="m", source=ModelSource.HUGGINGFACE, hf_repo_id="org/model", hf_revision="main",
        license_ack_required=False, tags=[], status=ModelStatus.AVAILABLE,
    )
    docker.made["c-old"] = _made_with({"HostIp": "0.0.0.0", "HostPort": "18000"})  # noqa: S104 - made earlier, open
    runtime = LLMRuntime(
        id=uuid.uuid4(), name=f"rt-{uuid.uuid4().hex[:6]}", provider_id=provider.id, model_id=model.id,
        status=RuntimeStatus.STOPPED, desired_state="stopped", execution_target="local", openai_compat=True,
        container_ref="c-old", provider_config={}, generic_config={},
    )
    dbsession.add(runtime)
    await dbsession.flush()
    return runtime


async def test_a_container_made_with_an_open_port_does_not_start_until_it_is_saved(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, docker: _FakeDocker,
) -> None:
    runtime = await _runtime_made_earlier(dbsession, docker)
    await _superuser(dbsession, fastapi_app)

    for action in ("start", "restart"):
        response = await client.post(f"{API}/{runtime.id}/{action}")
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert "0.0.0.0:18000" in detail and "Save the runtime once" in detail
    assert docker.started == []

    # A save makes the container anew, on the loopback address, and it starts.
    response = await client.patch(f"{API}/{runtime.id}", json={"generic_config": {"max_model_len": 4096}})
    assert response.status_code == 200, response.text
    assert docker.created[-1]["ports"] == {"8000/tcp": [{"HostIp": LOOPBACK_BIND, "HostPort": "0"}]}
    assert response.json()["endpoint_url"] == "http://127.0.0.1:18000"
    response = await client.post(f"{API}/{runtime.id}/restart")
    assert response.status_code == 200, response.text
    assert docker.started == [response.json()["container_ref"]]


async def test_a_container_made_with_an_open_port_still_stops(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, docker: _FakeDocker,
) -> None:
    """Until it is saved, it can be stopped: a stop checks nothing and runs nothing."""
    runtime = await _runtime_made_earlier(dbsession, docker)
    runtime.status = RuntimeStatus.RUNNING
    await dbsession.flush()
    await _superuser(dbsession, fastapi_app)
    stopped: list[str] = []

    async def stop(ref: str) -> None:
        stopped.append(ref)

    docker.stop = stop  # type: ignore[method-assign]
    response = await client.post(f"{API}/{runtime.id}/stop")
    assert response.status_code == 200, response.text
    assert stopped == ["c-old"]


async def test_a_container_docker_cannot_read_does_not_start(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, docker: _FakeDocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check fails closed: only a container that is gone passes it, and its start fails by itself (V16.5.3)."""
    runtime = await _runtime_made_earlier(dbsession, docker)
    docker.made["c-old"] = _made_with()
    await _superuser(dbsession, fastapi_app)

    async def unreadable(ref: str) -> dict[str, Any]:
        raise DockerError(500, {"message": "daemon busy"})

    monkeypatch.setattr(docker, "inspect_container", unreadable)
    for action in ("start", "restart"):
        response = await client.post(f"{API}/{runtime.id}/{action}")
        assert response.status_code == 409, response.text
        assert "could not be checked before its start" in response.json()["detail"]
    assert docker.started == []

    async def gone(ref: str) -> dict[str, Any]:
        raise DockerError(404, {"message": "no such container"})

    monkeypatch.setattr(docker, "inspect_container", gone)
    response = await client.post(f"{API}/{runtime.id}/start")
    assert response.status_code == 200, response.text
    assert docker.started == ["c-old"]  # the fake starts it; Docker itself answers 404
