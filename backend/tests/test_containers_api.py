"""Integration tests for admin container API endpoints.

Docker is mocked — these tests validate policy enforcement, registry interactions,
and audit trail creation without a live Docker daemon.
"""

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.container_registry_dao import ContainerRegistryDAO
from faden_backend.db.models.containers import ContainerClass, ContainerPolicy
from faden_backend.db.models.users import User, current_active_user
from faden_backend.web.api.admin.dependencies import get_docker
from faden_backend.web.api.admin.containers.views import _classify, _classify_by_name

_FAKE_ID = "abc123def456" * 3  # 36-char fake container ID


async def _make_superuser(dbsession: AsyncSession) -> User:
    """A superuser that exists in the database.

    What these endpoints write -- root sessions, registered containers -- points
    at the user with a foreign key, so a mock user id failed every insert.
    """
    user = User(
        id=uuid.uuid4(),
        email=f"root-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="not-a-real-hash",
        is_active=True,
        is_superuser=True,
        is_verified=True,
    )
    dbsession.add(user)
    await dbsession.flush()
    return user


def _mock_docker(extra: dict[str, Any] | None = None) -> MagicMock:
    """Return a mock DockerService with sensible defaults."""
    docker = MagicMock()
    docker.list_containers = AsyncMock(
        return_value=[
            {
                "Id": _FAKE_ID,
                "Names": ["/test-container"],
                "Image": "nginx:latest",
                "Status": "Up 5 minutes",
                "State": "running",
                "Created": "2026-01-01T00:00:00Z",
                "Ports": [],
                "NetworkSettings": {"Networks": {"bridge": {}}},
            }
        ]
    )
    docker.inspect_container = AsyncMock(
        return_value={
            "Id": _FAKE_ID,
            "Name": "/test-container",
            "Created": "2026-01-01T00:00:00Z",
            "State": {"Status": "running"},
            "Config": {"Image": "nginx:latest"},
            "NetworkSettings": {"Ports": {}, "Networks": {"bridge": {}}},
        }
    )
    docker.start = AsyncMock()
    docker.stop = AsyncMock()
    docker.restart = AsyncMock()
    docker.pause = AsyncMock()
    docker.unpause = AsyncMock()
    docker.delete = AsyncMock()
    if extra:
        for k, v in extra.items():
            setattr(docker, k, v)
    return docker


@pytest.fixture()
async def superuser(dbsession: AsyncSession) -> User:
    return await _make_superuser(dbsession)


@pytest.fixture()
def mock_docker() -> MagicMock:
    return _mock_docker()


@pytest.fixture()
def authed_app(fastapi_app: FastAPI, superuser: User, mock_docker: MagicMock) -> FastAPI:
    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    fastapi_app.dependency_overrides[get_docker] = lambda: mock_docker
    return fastapi_app


# ──────────────────────────────────────────────────────────────────────────────
# Container list
# ──────────────────────────────────────────────────────────────────────────────


async def test_list_containers(
    authed_app: FastAPI,
    client: AsyncClient,
) -> None:
    url = authed_app.url_path_for("list_containers")
    resp = await client.get(url)
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert isinstance(data, list)
    assert data[0]["id"] == _FAKE_ID
    assert data[0]["container_class"] == ContainerClass.UNTRUSTED.value  # not in registry


# ──────────────────────────────────────────────────────────────────────────────
# Register container → TENANT_APP
# ──────────────────────────────────────────────────────────────────────────────


async def test_register_container_as_tenant(
    authed_app: FastAPI,
    client: AsyncClient,
    dbsession: AsyncSession,
) -> None:
    url = authed_app.url_path_for("register_container", container_id=_FAKE_ID)
    resp = await client.put(
        url,
        json={
            "container_class": ContainerClass.TENANT_APP.value,
            "owner_scope": "workspace-1",
            "policy": ContainerPolicy.FREE.value,
        },
    )
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    assert data["container_class"] == ContainerClass.TENANT_APP.value

    # Verify registry was persisted
    dao = ContainerRegistryDAO(dbsession)
    entry = await dao.get(_FAKE_ID)
    assert entry is not None
    assert entry.container_class == ContainerClass.TENANT_APP


# ──────────────────────────────────────────────────────────────────────────────
# Lifecycle: TENANT_APP — start allowed without root mode
# ──────────────────────────────────────────────────────────────────────────────


async def test_tenant_app_lifecycle_start_allowed(
    authed_app: FastAPI,
    client: AsyncClient,
    dbsession: AsyncSession,
    mock_docker: MagicMock,
) -> None:
    # Register first
    reg_url = authed_app.url_path_for("register_container", container_id=_FAKE_ID)
    await client.put(
        reg_url,
        json={
            "container_class": ContainerClass.TENANT_APP.value,
            "owner_scope": "ws-1",
            "policy": ContainerPolicy.FREE.value,
        },
    )
    lc_url = authed_app.url_path_for("container_lifecycle", container_id=_FAKE_ID, action="start")
    resp = await client.post(lc_url)
    assert resp.status_code == status.HTTP_204_NO_CONTENT
    mock_docker.start.assert_awaited_once_with(_FAKE_ID)


# ──────────────────────────────────────────────────────────────────────────────
# Lifecycle: SYSTEM_CORE — stop denied without root mode
# ──────────────────────────────────────────────────────────────────────────────


async def test_system_core_stop_denied_without_root(
    authed_app: FastAPI,
    client: AsyncClient,
    dbsession: AsyncSession,
) -> None:
    # Register as SYSTEM_CORE
    reg_url = authed_app.url_path_for("register_container", container_id=_FAKE_ID)
    await client.put(
        reg_url,
        json={
            "container_class": ContainerClass.SYSTEM_CORE.value,
            "owner_scope": "platform",
            "policy": ContainerPolicy.FREE.value,
        },
    )
    lc_url = authed_app.url_path_for("container_lifecycle", container_id=_FAKE_ID, action="stop")
    resp = await client.post(lc_url)
    assert resp.status_code == status.HTTP_403_FORBIDDEN


async def test_system_core_start_allowed_without_root(
    authed_app: FastAPI,
    client: AsyncClient,
    dbsession: AsyncSession,
    mock_docker: MagicMock,
) -> None:
    """SYSTEM_CORE start is allowed even without root mode."""
    reg_url = authed_app.url_path_for("register_container", container_id=_FAKE_ID)
    await client.put(
        reg_url,
        json={
            "container_class": ContainerClass.SYSTEM_CORE.value,
            "owner_scope": "platform",
            "policy": ContainerPolicy.FREE.value,
        },
    )
    lc_url = authed_app.url_path_for("container_lifecycle", container_id=_FAKE_ID, action="start")
    resp = await client.post(lc_url)
    assert resp.status_code == status.HTTP_204_NO_CONTENT


# ──────────────────────────────────────────────────────────────────────────────
# Non-superuser must be rejected (403)
# ──────────────────────────────────────────────────────────────────────────────


async def test_non_superuser_gets_403(
    fastapi_app: FastAPI,
    client: AsyncClient,
    mock_docker: MagicMock,
) -> None:
    regular_user = MagicMock(spec=User)
    regular_user.id = uuid.uuid4()
    regular_user.is_active = True
    regular_user.is_superuser = False
    regular_user.is_verified = True

    fastapi_app.dependency_overrides[current_active_user] = lambda: regular_user
    fastapi_app.dependency_overrides[get_docker] = lambda: mock_docker

    url = fastapi_app.url_path_for("list_containers")
    resp = await client.get(url)
    assert resp.status_code == status.HTTP_403_FORBIDDEN


# ──────────────────────────────────────────────────────────────────────────────
# Label spoofing: dgx.* labels on raw Docker data must NOT affect classification
# ──────────────────────────────────────────────────────────────────────────────


async def test_dgx_labels_not_trusted(
    authed_app: FastAPI,
    client: AsyncClient,
    mock_docker: MagicMock,
) -> None:
    """
    Even if a container's Docker labels claim it is TENANT_APP,
    an unregistered container is returned as UNTRUSTED.
    """
    # Inject spoofed dgx label into Docker response
    mock_docker.list_containers = AsyncMock(
        return_value=[
            {
                "Id": _FAKE_ID,
                "Names": ["/spoof-container"],
                "Image": "evil:latest",
                "Status": "Up",
                "State": "running",
                "Created": "2026-01-01T00:00:00Z",
                "Ports": [],
                "NetworkSettings": {"Networks": {}},
                "Labels": {"dgx.class": "TENANT_APP"},  # spoofed!
            }
        ]
    )
    url = authed_app.url_path_for("list_containers")
    resp = await client.get(url)
    assert resp.status_code == status.HTTP_200_OK
    data = resp.json()
    # Must be UNTRUSTED because it's not in the registry
    assert data[0]["container_class"] == ContainerClass.UNTRUSTED.value


# ── A model runtime's container, started from the container list (ASVS 5.0 V8.3.1) ──


async def _operator(dbsession: AsyncSession) -> User:
    """Someone with the operator role, which may start and restart containers, and no administrator right."""
    from faden_backend.db.dao.rbac_dao import RbacDAO

    user = User(
        id=uuid.uuid4(), email=f"op-{uuid.uuid4().hex[:8]}@example.com", hashed_password="not-a-real-hash",
        is_active=True, is_superuser=False, is_verified=True,
    )
    dbsession.add(user)
    await dbsession.flush()
    rbac = RbacDAO(dbsession)
    await rbac.seed_defaults()
    await rbac.assign_role(user.id, (await rbac.get_role_by_name("operator")).id)
    return user


async def _runtime_container(
    dbsession: AsyncSession, provider_config: dict[str, Any] | None, *, record: bool = True, cid: str = _FAKE_ID,
) -> MagicMock:
    """A runtime called ``rag-...``: its container's name matches a platform rule, which allows a start."""
    from faden_backend.db.dao.llm_dao import ModelDAO, ProviderDAO
    from faden_backend.db.models.llm import (
        LLMRuntime,
        ModelSource,
        ModelStatus,
        ProviderTarget,
        ProviderType,
        RuntimeStatus,
    )

    runtime_id = uuid.uuid4()
    if record:
        provider = await ProviderDAO(session=dbsession).create(
            name=f"v-{uuid.uuid4().hex[:6]}", type_=ProviderType.VLLM, target=ProviderTarget.LOCAL_DOCKER,
            endpoint_url="http://vllm:8000/v1", capabilities={}, extra_params={},
        )
        model = await ModelDAO(session=dbsession).create(
            display_name="m", source=ModelSource.HUGGINGFACE, hf_repo_id="org/model", hf_revision="main",
            license_ack_required=False, tags=[], status=ModelStatus.AVAILABLE,
        )
        dbsession.add(LLMRuntime(
            id=runtime_id, name="rag-helper", provider_id=provider.id, model_id=model.id,
            status=RuntimeStatus.STOPPED, desired_state="stopped", execution_target="local",
            openai_compat=True, container_ref=cid, provider_config=provider_config, generic_config={},
        ))
    registry = ContainerRegistryDAO(dbsession)
    await registry.upsert(
        container_id=cid, name="faden-rag-helper", container_class=ContainerClass.SYSTEM_AUX,
        owner_scope="platform", policy=ContainerPolicy.FREE,
    )
    await dbsession.flush()
    docker = _mock_docker()
    docker.inspect_container = AsyncMock(return_value={
        "Id": cid, "Name": "/faden-rag-helper", "State": {"Status": "exited"},
        "Config": {"Image": "x", "Labels": {"faden.service": "llm-runtime", "faden.runtime_id": str(runtime_id)}},
    })
    return docker


def _returns(docker: MagicMock) -> Any:
    """An override without parameters: FastAPI would copy a default value."""
    return lambda: docker


@pytest.mark.parametrize("action", ["start", "restart"])
async def test_a_runtime_container_starts_here_only_as_its_runtime_would(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, superuser: User, action: str,
) -> None:
    """Superusers included: the runtime's own start refuses them the same."""
    from faden_backend.services.llm import runtime_guard

    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    approved = runtime_guard.approve(
        {"image": "registry.example/vllm:custom"}, {}, previous=None, superuser=True, by="su",
    )
    for config, answer in (
        # Saved before the rule with an image no superuser approved, and with --config.
        ({"image": "registry.example/vllm:custom"}, "must save the runtime again"),
        ({"extra_args": ["--config", "/srv/f.yaml"]}, "nobody may use"),
        # Approved by a superuser's save: it starts.
        (approved, None),
    ):
        cid = uuid.uuid4().hex * 2
        docker = await _runtime_container(dbsession, config, cid=cid)
        fastapi_app.dependency_overrides[get_docker] = _returns(docker)
        resp = await client.post(fastapi_app.url_path_for("container_lifecycle", container_id=cid, action=action))
        if answer is None:
            assert resp.status_code == status.HTTP_204_NO_CONTENT, resp.text
            getattr(docker, action).assert_awaited_once_with(cid)
        else:
            assert resp.status_code == status.HTTP_409_CONFLICT, resp.text
            assert answer in resp.json()["detail"]
            getattr(docker, action).assert_not_awaited()


@pytest.mark.parametrize("action", ["start", "restart"])
async def test_a_runtime_container_made_on_the_network_does_not_start_here(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, superuser: User, action: str,
) -> None:
    """The runtime's own start refuses it (port_bind.py), and so does this list: a failed save can leave one."""
    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    for host_ip, refused in (("", True), ("0.0.0.0", True), ("127.0.0.1", False)):  # noqa: S104 - the case under test
        cid = uuid.uuid4().hex * 2
        docker = await _runtime_container(dbsession, {}, cid=cid)
        raw = docker.inspect_container.return_value
        raw["HostConfig"] = {"PortBindings": {"8000/tcp": [{"HostIp": host_ip, "HostPort": "18000"}]}}
        fastapi_app.dependency_overrides[get_docker] = _returns(docker)
        resp = await client.post(fastapi_app.url_path_for("container_lifecycle", container_id=cid, action=action))
        if refused:
            assert resp.status_code == status.HTTP_409_CONFLICT, resp.text
            assert "Save the runtime once" in resp.json()["detail"]
            getattr(docker, action).assert_not_awaited()
        else:
            assert resp.status_code == status.HTTP_204_NO_CONTENT, resp.text
            getattr(docker, action).assert_awaited_once_with(cid)


async def test_a_paused_runtime_container_on_the_network_does_not_resume_here(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, superuser: User,
) -> None:
    """Unpausing lets the engine serve again on the ports it was made with: checked as a start."""
    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    for host_ip, refused in (("0.0.0.0", True), ("127.0.0.1", False)):  # noqa: S104 - the case under test
        cid = uuid.uuid4().hex * 2
        docker = await _runtime_container(dbsession, {}, cid=cid)
        await ContainerRegistryDAO(dbsession).upsert(  # a class whose containers may be paused
            container_id=cid, name="faden-rag-helper", container_class=ContainerClass.TENANT_APP,
            owner_scope="platform", policy=ContainerPolicy.FREE,
        )
        raw = docker.inspect_container.return_value
        raw["HostConfig"] = {"PortBindings": {"8000/tcp": [{"HostIp": host_ip, "HostPort": "18000"}]}}
        fastapi_app.dependency_overrides[get_docker] = _returns(docker)
        resp = await client.post(fastapi_app.url_path_for("container_lifecycle", container_id=cid, action="unpause"))
        if refused:
            assert resp.status_code == status.HTTP_409_CONFLICT, resp.text
            assert "Save the runtime once" in resp.json()["detail"]
            docker.unpause.assert_not_awaited()
        else:
            assert resp.status_code == status.HTTP_204_NO_CONTENT, resp.text
            docker.unpause.assert_awaited_once_with(cid)


async def test_a_container_docker_cannot_read_does_not_start_here(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, superuser: User,
) -> None:
    """Not read, not started (ASVS 5.0 V16.5.3); a container that is gone gets Docker's own answer."""
    from aiodocker.exceptions import DockerError

    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    docker = await _runtime_container(dbsession, {})
    docker.inspect_container = AsyncMock(side_effect=DockerError(500, {"message": "daemon busy"}))
    fastapi_app.dependency_overrides[get_docker] = lambda: docker
    url = fastapi_app.url_path_for("container_lifecycle", container_id=_FAKE_ID, action="start")
    resp = await client.post(url)
    assert resp.status_code == status.HTTP_502_BAD_GATEWAY, resp.text
    docker.start.assert_not_awaited()

    docker.inspect_container = AsyncMock(side_effect=DockerError(404, {"message": "no such container"}))
    resp = await client.post(url)
    assert resp.status_code == status.HTTP_204_NO_CONTENT, resp.text  # the mock starts it; Docker answers 404
    docker.start.assert_awaited_once_with(_FAKE_ID)


async def test_a_runtime_container_without_its_runtime_does_not_start_here(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, superuser: User,
) -> None:
    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    docker = await _runtime_container(dbsession, None, record=False)
    fastapi_app.dependency_overrides[get_docker] = lambda: docker
    resp = await client.post(fastapi_app.url_path_for("container_lifecycle", container_id=_FAKE_ID, action="start"))
    assert resp.status_code == status.HTTP_409_CONFLICT, resp.text
    assert "its runtime is gone" in resp.json()["detail"]
    docker.start.assert_not_awaited()


@pytest.mark.parametrize("action", ["start", "restart"])
async def test_the_operator_role_starts_no_container_from_this_list(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, action: str,
) -> None:
    """The role holds containers start and restart; the route needs the administrator right as well."""
    operator = await _operator(dbsession)
    fastapi_app.dependency_overrides[current_active_user] = lambda: operator
    docker = await _runtime_container(dbsession, {"image": "registry.example/vllm:custom"})
    fastapi_app.dependency_overrides[get_docker] = lambda: docker
    resp = await client.post(fastapi_app.url_path_for("container_lifecycle", container_id=_FAKE_ID, action=action))
    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.text
    getattr(docker, action).assert_not_awaited()


async def test_a_runtime_container_is_classed_by_its_label_not_its_name(
    authed_app: FastAPI, client: AsyncClient, mock_docker: MagicMock,
) -> None:
    mock_docker.list_containers = AsyncMock(return_value=[
        {"Id": _FAKE_ID, "Names": ["/faden-rag-helper"], "Image": "x", "Status": "Exited", "State": "exited",
         "Created": "2026-01-01T00:00:00Z", "Ports": [], "Labels": {"faden.service": "llm-runtime"},
         "NetworkSettings": {"Networks": {}}},
    ])
    resp = await client.get(authed_app.url_path_for("list_containers"))
    assert resp.status_code == status.HTTP_200_OK, resp.text
    assert [c["container_class"] for c in resp.json()] == [ContainerClass.UNTRUSTED.value]


@pytest.mark.parametrize("name", ["faden-ray-runtime", "faden-model-tls"])
async def test_a_node_agents_container_on_the_servers_host_is_fadenstacks_own(
    authed_app: FastAPI, client: AsyncClient, mock_docker: MagicMock, name: str,
) -> None:
    """On one machine the agent runs these on the server's Docker: they carry every prompt to its models."""
    mock_docker.list_containers = AsyncMock(return_value=[
        {"Id": _FAKE_ID, "Names": [f"/{name}"], "Image": "x", "Status": "Up", "State": "running",
         "Created": "2026-01-01T00:00:00Z", "Ports": [], "Labels": {}, "NetworkSettings": {"Networks": {}}},
    ])
    resp = await client.get(authed_app.url_path_for("list_containers"))
    assert resp.status_code == status.HTTP_200_OK, resp.text
    assert [c["container_class"] for c in resp.json()] == [ContainerClass.SYSTEM_AUX.value]


def test_a_runtime_named_like_an_agent_container_is_not_one() -> None:
    """A runtime's container is named after the runtime: only the exact names are the agent's."""
    assert _classify_by_name("faden-model-tls-test") == (ContainerClass.UNTRUSTED, "unknown")
    assert _classify_by_name("FADEN-RAY-RUNTIME") == (ContainerClass.UNTRUSTED, "unknown")
    assert _classify_by_name("faden-ray-runtime") == (ContainerClass.SYSTEM_AUX, "platform")
    # The server's own model runtime keeps its class by its label, whatever its name.
    assert _classify("faden-ray-runtime", {"faden.service": "llm-runtime"}) == (ContainerClass.UNTRUSTED, "platform")
