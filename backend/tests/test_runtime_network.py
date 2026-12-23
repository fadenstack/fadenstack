"""A runtime on this server's Docker joins the runtimes network, so the gateway reaches it by name.

``services/llm/runtime_network.py``: in a Compose install the gateway, the backend and Prometheus run in
containers of their own, where the engine's port on 127.0.0.1 is out of reach. The runtime's container also
joins ``faden-runtimes`` under a name from its id, and that is its address from then on; the runtimes made
before are brought there at the backend's start, and the gateway follows. A runtime whose container goes
away stops being routed.
"""

from __future__ import annotations

import asyncio
import copy
import ipaddress
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, Self
from unittest.mock import MagicMock

import pytest
from aiodocker.exceptions import DockerError
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.gzip import GZipMiddleware

from faden_backend.db.dao.llm_dao import ModelDAO, ProviderDAO, RuntimeDAO
from faden_backend.db.models.llm import (
    LLMRuntime,
    ModelSource,
    ModelStatus,
    ProviderTarget,
    ProviderType,
    RuntimeStatus,
)
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.docker.client import DockerService
from faden_backend.services.llm import runtime_network
from faden_backend.services.llm.base import ContainerSpec
from faden_backend.services.llm.gateway_sync import GatewaySyncService
from faden_backend.services.llm.service import LLMService
from faden_backend.settings import settings
from faden_backend.web.api.llm.dependencies import get_llm_service
from faden_backend.web.middleware import RuntimesNetworkMiddleware, keep_runtimes_network_outermost

NET = "faden-runtimes"
API = "/api/llm/runtimes"


class _Docker:
    """Docker as far as joining a network, a runtime's save and its start need it."""

    def __init__(self) -> None:
        self.containers: dict[str, dict[str, Any]] = {}
        self.joined: list[tuple[str, str, dict[str, Any]]] = []
        self.deleted: list[str] = []
        self.created: list[dict[str, Any]] = []
        self.refuse_join = False
        self.busy = False

    def add(self, cid: str, networks: dict[str, Any] | None = None, *, owner: str | None = None) -> str:
        self.containers[cid] = {
            "Id": cid, "State": {"Status": "running"},
            "Config": {"Labels": {"faden.runtime_id": owner} if owner else {}},
            "NetworkSettings": {"Networks": networks or {"bridge": {}}},
        }
        return cid

    async def inspect_container(self, cid: str) -> dict[str, Any]:
        if self.busy:
            raise DockerError(500, {"message": "daemon busy"})
        if cid not in self.containers:
            raise DockerError(404, {"message": f"No such container: {cid}"})
        return copy.deepcopy(self.containers[cid])

    async def connect_with_endpoint(self, network: str, cid: str, endpoint: dict[str, Any]) -> None:
        if self.refuse_join:
            raise DockerError(404, {"message": f"network {network} not found"})
        self.joined.append((network, cid, endpoint))
        self.containers[cid]["NetworkSettings"]["Networks"][network] = {"Aliases": list(endpoint["Aliases"])}

    async def delete(self, cid: str, force: bool = False) -> None:
        self.deleted.append(cid)
        self.containers.pop(cid, None)

    async def create_container(self, **kwargs: Any) -> dict[str, Any]:
        self.created.append(kwargs)
        cid = self.add(f"c-{len(self.created)}")
        ports = {port: [{"HostIp": e["HostIp"], "HostPort": "18000"} for e in bound]
                 for port, bound in (kwargs.get("ports") or {}).items()}
        return {"Id": cid, "NetworkSettings": {"Ports": ports, "Networks": {"bridge": {}}}}

    async def stop(self, cid: str) -> None:
        return None

    async def inspect_network(self, name: str) -> dict[str, Any]:
        self.inspected = getattr(self, "inspected", 0) + 1
        if self.busy:
            raise DockerError(500, {"message": "daemon busy"})
        return {"Name": name, "IPAM": {"Config": [{"Subnet": "172.30.0.0/16", "Gateway": "172.30.0.1"}]}}


class _Gateway:
    """The gateway's side: the addresses and the health it was told."""

    def __init__(self) -> None:
        self.addresses: list[tuple[uuid.UUID, str]] = []
        self.health: list[tuple[uuid.UUID, str]] = []

    async def set_instance_base_url(self, *, runtime_id: uuid.UUID, base_url: str) -> None:
        self.addresses.append((runtime_id, base_url))

    async def set_instance_health(self, *, runtime_id: uuid.UUID, health_status: str) -> None:
        self.health.append((runtime_id, health_status))


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(settings, "runtime_network", NET)
    return NET


@pytest.fixture(autouse=True)
def _no_routing_table(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No routing table to read, whatever machine the tests run on, unless a test writes one."""
    monkeypatch.setattr(runtime_network, "ROUTES_V4", tmp_path / "no-route")
    monkeypatch.setattr(runtime_network, "ROUTES_V6", tmp_path / "no-ipv6_route")


_ROUTE_V4 = (
    "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
    "eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"  # default route, via 172.18.0.1
    "eth0\t000012AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"  # 172.18.0.0/16: Compose, nginx
    "eth1\t00001EAC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"  # 172.30.0.0/16: the runtimes
)
_ROUTE_V6 = (
    "00000000000000000000000000000000 00 00000000000000000000000000000000 00 "
    "fd000000000000000000000000000001 00000400 00000001 00000000 00000003 eth0\n"
    "fd000000000000000000000000000000 40 00000000000000000000000000000000 00 "
    "00000000000000000000000000000000 00000100 00000001 00000000 00000001 eth0\n"
    "fd010000000000000000000000000000 40 00000000000000000000000000000000 00 "
    "00000000000000000000000000000000 00000100 00000001 00000000 00000001 eth1\n"
)


def _routing_table(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "route").write_text(_ROUTE_V4, encoding="ascii")
    (tmp_path / "ipv6_route").write_text(_ROUTE_V6, encoding="ascii")
    monkeypatch.setattr(runtime_network, "ROUTES_V4", tmp_path / "route")
    monkeypatch.setattr(runtime_network, "ROUTES_V6", tmp_path / "ipv6_route")


async def _runtime(dbsession: AsyncSession, container_ref: str | None, **fields: Any) -> LLMRuntime:
    provider = await ProviderDAO(session=dbsession).create(
        name=f"v-{uuid.uuid4().hex[:6]}", type_=ProviderType.VLLM, target=ProviderTarget.LOCAL_DOCKER,
        endpoint_url="http://vllm:8000/v1", capabilities={}, extra_params={},
    )
    model = await ModelDAO(session=dbsession).create(
        display_name="m", source=ModelSource.HUGGINGFACE, hf_repo_id="org/model", hf_revision="main",
        license_ack_required=False, tags=[], status=ModelStatus.AVAILABLE,
    )
    values: dict[str, Any] = {
        "status": RuntimeStatus.RUNNING, "desired_state": "running", "execution_target": "local",
        "provider_config": {}, "generic_config": {}, **fields,
    }
    runtime = LLMRuntime(
        id=uuid.uuid4(), name="Qwen 3 / 8B (team A)", provider_id=provider.id, model_id=model.id,
        openai_compat=True, container_ref=container_ref, endpoint_url="http://127.0.0.1:18000", **values,
    )
    dbsession.add(runtime)
    await dbsession.flush()
    return runtime


def test_a_runtime_s_name_there_comes_from_its_id() -> None:
    """Runtime names are free text; the name on the network is a valid host name whatever they are.

    Under ``.invalid`` (RFC 6761), written with a trailing dot: when the container is gone, no resolver on
    the local network, and no search domain, answers in its place.
    """
    rid = uuid.uuid4()
    assert runtime_network.alias(rid) == f"faden-runtime-{rid}.invalid"
    assert re.fullmatch(r"[a-z0-9-]{1,63}\.invalid", runtime_network.alias(rid))
    assert runtime_network.address(rid) == f"http://faden-runtime-{rid}.invalid.:8000"


async def test_without_a_network_nothing_joins_and_the_address_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    """``faden dev``: the services run on the host, where 127.0.0.1 reaches the engine."""
    monkeypatch.setattr(settings, "runtime_network", "")
    docker = _Docker()
    docker.add("c-1")
    assert await runtime_network.join(docker, "c-1", uuid.uuid4()) is None
    assert docker.joined == []


async def test_a_container_joins_under_its_runtime_s_name(network: str) -> None:
    docker = _Docker()
    docker.add("c-1")
    rid = uuid.uuid4()
    assert await runtime_network.join(docker, "c-1", rid) == runtime_network.address(rid)
    assert docker.joined == [(network, "c-1", {"Aliases": [runtime_network.alias(rid)]})]

    # Already there under that name: left as it is.
    assert await runtime_network.join(docker, "c-1", rid) == runtime_network.address(rid)
    assert len(docker.joined) == 1


async def test_a_container_there_under_another_name_is_not_taken_as_joined(network: str) -> None:
    docker = _Docker()
    docker.add("c-1", {"bridge": {}, network: {"Aliases": ["something-else"]}})
    with pytest.raises(runtime_network.JoinRefusedError, match="under another name"):
        await runtime_network.join(docker, "c-1", uuid.uuid4())
    assert docker.joined == []


async def test_another_runtime_s_container_is_not_joined_under_this_one_s_name(network: str) -> None:
    docker = _Docker()
    docker.add("c-1", owner=str(uuid.uuid4()))
    with pytest.raises(runtime_network.JoinRefusedError, match="another runtime"):
        await runtime_network.join(docker, "c-1", uuid.uuid4())
    assert docker.joined == []
    # Its own label, or none (made before the label), joins.
    rid = uuid.uuid4()
    docker.add("c-2", owner=str(rid))
    assert await runtime_network.join(docker, "c-2", rid) == runtime_network.address(rid)


async def test_a_network_docker_does_not_have_is_said(network: str) -> None:
    docker = _Docker()
    docker.add("c-1")
    docker.refuse_join = True
    with pytest.raises(runtime_network.JoinRefusedError, match="has no network faden-runtimes"):
        await runtime_network.join(docker, "c-1", uuid.uuid4())


async def test_a_new_container_that_cannot_join_is_removed_again(network: str) -> None:
    """A runtime the gateway cannot reach is not left running as if it could."""
    docker = _Docker()
    docker.add("c-1")
    docker.refuse_join = True
    service = LLMService(docker, gateway_sync=GatewaySyncService(None))  # type: ignore[arg-type]
    with pytest.raises(runtime_network.JoinRefusedError):
        await service._join_runtime_network("c-1", uuid.uuid4())  # noqa: SLF001
    assert docker.deleted == ["c-1"]


async def test_a_save_puts_the_new_container_there_and_tells_the_gateway(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession, network: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The container a save makes has its address on the network; the gateway had the old container's."""
    from faden_backend.services.llm.adapters import vllm as vllm_adapter

    monkeypatch.setattr(vllm_adapter, "detect_gpus", lambda: SimpleNamespace(
        primary_vendor=vllm_adapter.GpuVendor.UNKNOWN, primary_compute_api=None, has_gpu=False,
    ))
    docker = _Docker()
    docker.add("c-old")
    gateway = _Gateway()
    service = LLMService(docker, gateway_sync=gateway)  # type: ignore[arg-type]
    fastapi_app.dependency_overrides[get_llm_service] = lambda: service
    user = User(
        id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex}@test.local", hashed_password="x",  # noqa: S106 - never signs in
        is_active=True, is_verified=True, is_superuser=True,
    )
    dbsession.add(user)
    runtime = await _runtime(dbsession, "c-old", status=RuntimeStatus.STOPPED, desired_state="stopped")
    fastapi_app.dependency_overrides[current_active_user] = lambda: user

    response = await client.patch(f"{API}/{runtime.id}", json={"generic_config": {"max_model_len": 4096}})
    assert response.status_code == 200, response.text
    new = response.json()["container_ref"]
    assert response.json()["endpoint_url"] == runtime_network.address(runtime.id)
    assert docker.joined == [(network, new, {"Aliases": [runtime_network.alias(runtime.id)]})]
    assert gateway.addresses == [(runtime.id, runtime_network.address(runtime.id))]
    # The old container's address was taken out of routing before it went.
    assert gateway.health == [(runtime.id, "unhealthy")]
    # The engine's port stays on the loopback address for this machine.
    assert docker.created[-1]["ports"] == {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "0"}]}
    # And the container goes without raw sockets.
    assert docker.created[-1]["cap_drop"] == ["NET_RAW"]


async def test_at_the_start_runtimes_made_before_join_and_the_gateway_follows(
    dbsession: AsyncSession, network: str,
) -> None:
    docker = _Docker()
    made_before = await _runtime(dbsession, docker.add("c-a"))
    already = await _runtime(dbsession, docker.add("c-b"))
    docker.containers["c-b"]["NetworkSettings"]["Networks"][network] = {"Aliases": [runtime_network.alias(already.id)]}
    already.endpoint_url = runtime_network.address(already.id)
    gone = await _runtime(dbsession, "c-gone")
    machine = await _runtime(dbsession, "node:abc", execution_target="node")
    not_made = await _runtime(dbsession, None)
    await dbsession.flush()
    gateway = _Gateway()

    joined = await runtime_network.join_existing(dbsession, docker, gateway)
    for row in (made_before, already, gone, machine, not_made):
        await dbsession.refresh(row)

    assert sorted(joined) == sorted([str(made_before.id), str(already.id)])
    assert docker.joined == [(network, "c-a", {"Aliases": [runtime_network.alias(made_before.id)]})]
    assert made_before.endpoint_url == runtime_network.address(made_before.id)
    assert sorted(gateway.addresses) == sorted([
        (made_before.id, runtime_network.address(made_before.id)),
        (already.id, runtime_network.address(already.id)),
    ])
    for left in (gone, machine, not_made):
        assert left.endpoint_url == "http://127.0.0.1:18000"


async def test_at_the_start_without_a_network_nothing_changes(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "runtime_network", "")
    docker = _Docker()
    runtime = await _runtime(dbsession, docker.add("c-a"))
    gateway = _Gateway()
    assert await runtime_network.join_existing(dbsession, docker, gateway) == []
    assert docker.joined == [] and gateway.addresses == []
    assert runtime.endpoint_url == "http://127.0.0.1:18000"


async def test_one_that_cannot_join_keeps_its_address_and_the_rest_go_on(
    dbsession: AsyncSession, network: str,
) -> None:
    docker = _Docker()
    other = await _runtime(dbsession, docker.add("c-x", {"bridge": {}, network: {"Aliases": ["not-its-name"]}}))
    fine = await _runtime(dbsession, docker.add("c-y"))
    stranger = await _runtime(dbsession, docker.add("c-z", owner=str(uuid.uuid4())))
    gateway = _Gateway()
    assert await runtime_network.join_existing(dbsession, docker, gateway) == [str(fine.id)]
    for row in (other, fine, stranger):
        await dbsession.refresh(row)
    assert other.endpoint_url == stranger.endpoint_url == "http://127.0.0.1:18000"
    assert fine.endpoint_url == runtime_network.address(fine.id)
    assert gateway.addresses == [(fine.id, runtime_network.address(fine.id))]


async def test_without_the_network_the_runtimes_keep_their_address_and_it_is_said(
    dbsession: AsyncSession, network: str, caplog: pytest.LogCaptureFixture,
) -> None:
    docker = _Docker()
    runtime = await _runtime(dbsession, docker.add("c-a"))
    docker.refuse_join = True
    gateway = _Gateway()
    assert await runtime_network.join_existing(dbsession, docker, gateway) == []
    await dbsession.refresh(runtime)
    assert runtime.endpoint_url == "http://127.0.0.1:18000" and gateway.addresses == []
    assert any("has no network faden-runtimes" in r.getMessage() for r in caplog.records)


async def test_a_running_runtime_whose_container_is_gone_is_no_longer_routed(dbsession: AsyncSession) -> None:
    """Its name would lead nowhere, or, through a resolver, somewhere else: the gateway stops using it."""
    docker = _Docker()
    gateway = _Gateway()
    service = LLMService(docker, gateway_sync=gateway)  # type: ignore[arg-type]
    runtime = await _runtime(dbsession, "c-gone")
    reconciled = await service.reconcile_runtime_status(RuntimeDAO(dbsession), runtime)
    assert reconciled.status == RuntimeStatus.ERROR
    assert gateway.health == [(runtime.id, "unhealthy")]

    # Docker that cannot answer just now says nothing about the container: the runtime stays as it is.
    docker.busy = True
    up = await _runtime(dbsession, docker.add("c-up"))
    gateway.health.clear()
    assert (await service.reconcile_runtime_status(RuntimeDAO(dbsession), up)).status == RuntimeStatus.RUNNING
    assert gateway.health == []


async def test_the_gateway_changes_the_address_of_an_instance_it_has_only() -> None:
    executed: list[tuple[str, dict[str, Any]]] = []

    class _Session:
        async def execute(self, stmt: Any, params: dict[str, Any]) -> None:
            executed.append((str(stmt.text), dict(params)))

        async def commit(self) -> None:
            return None

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

    rid = uuid.uuid4()
    await GatewaySyncService(MagicMock(return_value=_Session())).set_instance_base_url(
        runtime_id=rid, base_url=f"http://faden-runtime-{rid}:8000/v1/",
    )
    [(sql, params)] = executed
    assert sql.lstrip().startswith("UPDATE llm_provider_instance") and "INSERT" not in sql
    assert params == {"iid": rid, "base_url": f"http://faden-runtime-{rid}:8000"}


# -- requests over the network ------------------------------------------------------------------------


async def test_the_subnets_are_read_once_and_again_after_a_failure(
    network: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_network, "_subnets", None)
    monkeypatch.setattr(runtime_network, "_next_try", 0.0)
    monkeypatch.setattr(runtime_network, "RETRY_SECONDS", 0.0)
    docker = _Docker()
    docker.busy = True
    await runtime_network.load_subnets(docker)
    assert runtime_network.may_come_from_a_runtime("172.18.0.3"), "unread: cannot tell"
    docker.busy = False
    await runtime_network.load_subnets(docker)
    await runtime_network.load_subnets(docker)
    assert runtime_network.may_come_from_a_runtime("172.30.0.5")
    assert not runtime_network.may_come_from_a_runtime("172.18.0.3")
    assert docker.inspected == 2, "once failed, once read, then no more"


@pytest.mark.parametrize(
    ("local", "expected"),
    [
        ("172.30.0.5", True),  # the backend's address on the runtimes network
        ("::ffff:172.30.0.5", True),
        ("172.18.0.3", False),  # its address on the Compose network, where nginx is
        ("fd00::3", False),
        ("127.0.0.1", False),
        ("fe80::42:acff:fe1e:5%eth1", True),  # link-local names no network
        ("169.254.0.7", True),
        (None, True),
        ("", True),
        ("testserver", True),
    ],
)
def test_a_request_to_an_address_on_the_network_may_come_from_a_runtime(
    network: str, monkeypatch: pytest.MonkeyPatch, local: str | None, expected: bool,
) -> None:
    monkeypatch.setattr(runtime_network, "_subnets", (ipaddress.ip_network("172.30.0.0/16"),))
    assert runtime_network.may_come_from_a_runtime(local) is expected


async def test_after_a_failure_docker_is_not_asked_at_every_request(
    network: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_network, "_subnets", None)
    monkeypatch.setattr(runtime_network, "_next_try", 0.0)
    docker = _Docker()
    docker.busy = True
    for _ in range(3):
        await runtime_network.load_subnets(docker)
    assert docker.inspected == 1
    assert runtime_network.over_network("172.30.0.5") is None


async def test_without_a_network_no_request_comes_from_a_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """``faden dev``: no runtime shares a network with the backend, and Docker is not asked."""
    monkeypatch.setattr(settings, "runtime_network", "")
    monkeypatch.setattr(runtime_network, "_subnets", None)
    docker = _Docker()
    await runtime_network.load_subnets(docker)
    assert not hasattr(docker, "inspected")
    assert runtime_network.may_come_from_a_runtime("testserver") is False


_RUNTIMES_SIDE = "http://172.30.0.5"  # the backend's address on the runtimes network
_COMPOSE_SIDE = "http://172.18.0.3"  # its address on the Compose network, where nginx is


async def _ask(app: FastAPI, base: str, method: str, path: str, **kwargs: Any) -> Any:
    async with AsyncClient(transport=ASGITransport(app), base_url=base, timeout=2.0) as ac:
        return await ac.request(method, path, **kwargs)


async def test_over_the_network_only_the_gateway_s_calls_are_answered(
    fastapi_app: FastAPI, network: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A runtime reaches the backend there without nginx: no sign-in, no API docs, no pairing."""
    monkeypatch.setattr(runtime_network, "_subnets", (ipaddress.ip_network("172.30.0.0/16"),))
    login = {"data": {"username": "someone@example.org", "password": "guess"}}
    for method, path, kwargs in (
        ("POST", "/api/auth/jwt/login", login),
        ("GET", "/api/openapi.json", {}),
        ("POST", "/api/agent-tokens/pairings", {"json": {}}),
        ("GET", "/api/health", {}),
        ("DELETE", "/api/admin/rag/search", {}),
    ):
        r = await _ask(fastapi_app, _RUNTIMES_SIDE, method, path, **kwargs)
        assert (r.status_code, r.json()) == (404, {"detail": "Not Found"}), path
    # The gateway's knowledge-base calls go on to the route, which asks for a person's token.
    r = await _ask(fastapi_app, _RUNTIMES_SIDE, "GET", "/api/admin/rag/searchable")
    assert r.status_code == 401, r.text
    # The same requests from the Compose network, as nginx sends them, are the routes' own business.
    r = await _ask(fastapi_app, _COMPOSE_SIDE, "POST", "/api/auth/jwt/login", **login)
    assert r.status_code == 400, r.text
    r = await _ask(fastapi_app, _COMPOSE_SIDE, "GET", "/api/openapi.json")
    assert r.status_code == 200


async def _settled() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def test_until_docker_names_the_subnets_the_routing_table_decides_closed(
    network: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Only the networks of the interface with the default route, where nginx is, count as not over it."""
    monkeypatch.setattr(runtime_network, "_subnets", None)
    _routing_table(monkeypatch, tmp_path)
    for local, expected in (
        ("172.18.0.3", False), ("172.30.0.5", True), ("10.1.2.3", True), ("127.0.0.1", False),
        ("fd00::3", False), ("fd01::5", True),
    ):
        assert runtime_network.over_network(local) is expected, local


async def test_until_docker_answers_a_runtime_still_gets_no_route(
    fastapi_app: FastAPI, network: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Docker is slow or down: the request does not wait for it, and the routing table decides."""
    monkeypatch.setattr(runtime_network, "_subnets", None)
    monkeypatch.setattr(runtime_network, "_next_try", 0.0)
    _routing_table(monkeypatch, tmp_path)
    docker = _Docker()
    docker.busy = True
    monkeypatch.setattr(fastapi_app.state, "docker", docker, raising=False)
    r = await _ask(fastapi_app, _RUNTIMES_SIDE, "GET", "/api/openapi.json")
    assert (r.status_code, r.json()) == (404, {"detail": "Not Found"})
    r = await _ask(fastapi_app, _COMPOSE_SIDE, "GET", "/api/openapi.json")
    assert r.status_code == 200
    await _settled()
    assert docker.inspected == 1, "asked in the background, once"


async def test_when_nothing_says_where_a_request_came_from_it_goes_on(
    fastapi_app: FastAPI, network: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither Docker nor a routing table: the console stays up (the pairing routes still ask for the code)."""
    monkeypatch.setattr(runtime_network, "_subnets", None)
    monkeypatch.setattr(runtime_network, "_next_try", 0.0)
    docker = _Docker()
    docker.busy = True
    monkeypatch.setattr(fastapi_app.state, "docker", docker, raising=False)
    r = await _ask(fastapi_app, _RUNTIMES_SIDE, "GET", "/api/openapi.json")
    assert r.status_code == 200


async def test_the_subnets_are_read_in_the_background_and_docker_has_a_time_limit(
    network: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime_network, "_subnets", None)
    monkeypatch.setattr(runtime_network, "_next_try", 0.0)
    monkeypatch.setattr(runtime_network, "RETRY_SECONDS", 0.0)
    monkeypatch.setattr(runtime_network, "DOCKER_TIMEOUT", 0.05)

    class _Hung(_Docker):
        async def inspect_network(self, name: str) -> dict[str, Any]:
            await asyncio.sleep(5)
            return {}

    await runtime_network.load_subnets(_Hung())
    assert runtime_network.over_network("172.30.0.5") is None, "not read: no table either"
    runtime_network.load_subnets_soon(docker := _Docker())
    await _settled()
    assert docker.inspected == 1
    assert runtime_network.over_network("172.30.0.5") is True


async def test_a_runtime_s_container_goes_without_raw_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without NET_RAW, code in a runtime cannot hand-craft packets to the backend's other addresses."""
    created: dict[str, Any] = {}

    class _Container:
        _container: ClassVar[dict[str, Any]] = {"Id": "c-1"}

        async def show(self) -> None:
            return None

    class _Containers:
        async def create(self, *, config: dict[str, Any], name: str | None = None) -> _Container:
            created.update(config)
            return _Container()

    monkeypatch.setattr(DockerService, "client", property(lambda self: SimpleNamespace(containers=_Containers())))
    spec = ContainerSpec(image="vllm/vllm-openai:latest")
    assert spec.cap_drop == ["NET_RAW"]
    await DockerService().create_container(image=spec.image, cap_drop=spec.cap_drop)
    assert created["HostConfig"]["CapDrop"] == ["NET_RAW"]


def test_the_guard_is_put_before_what_the_start_up_adds() -> None:
    app = FastAPI()
    app.add_middleware(RuntimesNetworkMiddleware)
    app.add_middleware(GZipMiddleware)  # as the metrics and tracing add theirs at the start
    assert app.user_middleware[0].cls is GZipMiddleware
    keep_runtimes_network_outermost(app.user_middleware)
    assert [m.cls for m in app.user_middleware] == [RuntimesNetworkMiddleware, GZipMiddleware]


async def test_without_a_network_every_request_goes_on(fastapi_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "runtime_network", "")
    r = await _ask(fastapi_app, _RUNTIMES_SIDE, "GET", "/api/openapi.json")
    assert r.status_code == 200
