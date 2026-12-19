"""An engine on a joined machine serves only behind the machine's model-TLS proxy.

The engine asks no credential of a caller. On a machine the agent publishes it
on the loopback address and the proxy serves the published port with mutual
TLS; without the proxy's ports in the command the agent published it on every
address. So every command that makes or starts an engine names the ports, and
where the proxy cannot be used the server refuses it (``LLMService._required_model_tls``,
``services/llm/port_bind.py``, ASVS 5.0 V12.3.1).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.llm_dao import ModelDAO, ProviderDAO
from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.llm import (
    LLMRuntime,
    ModelSource,
    ModelStatus,
    ProviderTarget,
    ProviderType,
    RuntimeStatus,
)
from faden_backend.db.models.node_control import InfraNode, NodeCommandType
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.llm.gateway_sync import GatewaySyncService
from faden_backend.services.llm.port_bind import MachineTlsRequired
from faden_backend.services.llm.service import LLMService
from faden_backend.services.nodes.service import NodeControlService
from faden_backend.settings import settings
from faden_backend.web.api.llm.dependencies import get_llm_service

API = "/api/llm/runtimes"
PROXY = {"model_tls": 1}
required_model_tls = LLMService._required_model_tls  # noqa: SLF001 - the rule under test


# ── which ports, or why not ──────────────────────────────────────────


def test_a_machine_whose_agent_runs_the_proxy_gets_its_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "machine_tls_enabled", True)
    node = SimpleNamespace(capabilities_json=PROXY)
    assert required_model_tls(node, {"host_port": 8001}) == {"public_port": 8001, "internal_port": 28001}
    assert required_model_tls(node, None) == {"public_port": 8000, "internal_port": 28000}


@pytest.mark.parametrize(
    ("enabled", "node", "reason", "said"),
    [
        (False, SimpleNamespace(capabilities_json=PROXY), "switched_off", "switched off on this server"),
        (True, SimpleNamespace(capabilities_json={}), "agent", "Update the agent first"),
        (True, SimpleNamespace(capabilities_json=None), "agent", "Update the agent first"),
        (True, None, "no_machine", "has no machine"),
    ],
)
def test_without_the_proxy_it_is_refused_and_says_why(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, node: Any, reason: str, said: str,
) -> None:
    monkeypatch.setattr(settings, "machine_tls_enabled", enabled)
    with pytest.raises(MachineTlsRequired) as refused:
        required_model_tls(node, {})
    assert refused.value.reasons == [reason]
    assert said in str(refused.value) and "model-TLS proxy" in str(refused.value)


# ── through the API ──────────────────────────────────────────────────


class _Machines:
    """The node control service as far as a runtime's commands need it; it keeps what was sent."""

    def __init__(self, node: InfraNode) -> None:
        self.node = node
        self.sent: list[dict[str, Any]] = []

    async def get_node_record(self, *, node_id: uuid.UUID) -> InfraNode | None:
        return self.node if node_id == self.node.id else None

    async def upsert_workload_assignment(self, **kwargs: Any) -> None:
        return None

    async def issue_command(self, **kwargs: Any) -> SimpleNamespace:
        self.sent.append(kwargs)
        return SimpleNamespace(id=None)


async def _machine(dbsession: AsyncSession, capabilities: dict[str, Any]) -> InfraNode:
    node = InfraNode(agent_id=f"agent-{uuid.uuid4().hex[:8]}", host="192.0.2.20", status="healthy",
                     capabilities_json=capabilities)
    dbsession.add(node)
    await dbsession.flush()
    return node


@pytest.fixture
async def machines(
    fastapi_app: FastAPI, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> _Machines:
    """A superuser, a service whose machine is the one the test names, and model TLS on."""
    monkeypatch.setattr(settings, "machine_tls_enabled", True)
    user = User(
        id=uuid.uuid4(), email=f"p-{uuid.uuid4().hex}@test.local", hashed_password="x",  # noqa: S106 - never signs in
        is_active=True, is_verified=True, is_superuser=True,
    )
    dbsession.add(user)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: user
    fake = _Machines(await _machine(dbsession, getattr(request, "param", PROXY)))
    service = LLMService(object(), gateway_sync=GatewaySyncService(None))  # type: ignore[arg-type]
    service._build_node_control_service = lambda session: fake  # type: ignore[method-assign]  # noqa: SLF001
    fastapi_app.dependency_overrides[get_llm_service] = lambda: service
    return fake


async def _provider_and_model(dbsession: AsyncSession) -> tuple[uuid.UUID, uuid.UUID]:
    provider = await ProviderDAO(session=dbsession).create(
        name=f"vllm-{uuid.uuid4().hex[:6]}", type_=ProviderType.VLLM, target=ProviderTarget.LOCAL_DOCKER,
        endpoint_url="http://vllm:8000/v1", capabilities={}, extra_params={},
    )
    model = await ModelDAO(session=dbsession).create(
        display_name="m", source=ModelSource.HUGGINGFACE, hf_repo_id="org/model", hf_revision="main",
        license_ack_required=False, tags=[], status=ModelStatus.AVAILABLE,
    )
    return provider.id, model.id


async def _on_the_machine(dbsession: AsyncSession, node: InfraNode, *, machine_tls: bool = False) -> LLMRuntime:
    provider_id, model_id = await _provider_and_model(dbsession)
    runtime = LLMRuntime(
        id=uuid.uuid4(), name=f"rt-{uuid.uuid4().hex[:6]}", provider_id=provider_id, model_id=model_id,
        status=RuntimeStatus.STOPPED, desired_state="stopped", execution_target="node", openai_compat=True,
        assigned_node_id=node.id, provider_config={"host_port": 8001}, generic_config={}, machine_tls=machine_tls,
    )
    dbsession.add(runtime)
    await dbsession.flush()
    return runtime


async def test_every_command_that_makes_or_starts_the_engine_names_the_proxy(
    client: AsyncClient, dbsession: AsyncSession, machines: _Machines,
) -> None:
    ports = {"public_port": 8001, "internal_port": 28001}
    provider_id, model_id = await _provider_and_model(dbsession)
    response = await client.post(f"{API}/", json={
        "name": f"rt-{uuid.uuid4().hex[:6]}", "provider_id": str(provider_id), "model_id": str(model_id),
        "target_node_id": str(machines.node.id), "model_source": "download_from_hf",
        "provider_config": {"host_port": 8001},
    })
    assert response.status_code == 201, response.text

    runtime = await _on_the_machine(dbsession, machines.node, machine_tls=True)
    for action in ("start", "restart"):
        response = await client.post(f"{API}/{runtime.id}/{action}")
        assert response.status_code == 200, response.text
    # A save makes the container anew on the machine: before, it came back on every address.
    response = await client.patch(f"{API}/{runtime.id}", json={
        "generic_config": {"max_model_len": 4096}, "provider_config": {"host_port": 8001},
    })
    assert response.status_code == 200, response.text

    sent = [(c["command_type"], c["payload"].get("model_tls")) for c in machines.sent]
    assert sent == [
        (NodeCommandType.DEPLOY_WORKLOAD.value, ports),
        (NodeCommandType.START_WORKLOAD.value, ports),
        (NodeCommandType.RESTART_WORKLOAD.value, ports),
        (NodeCommandType.UPDATE_WORKLOAD.value, ports),
    ]


@pytest.mark.parametrize("machines", [{}], indirect=True)
async def test_a_machine_whose_agent_cannot_run_the_proxy_gets_no_engine(
    client: AsyncClient, dbsession: AsyncSession, machines: _Machines,
) -> None:
    provider_id, model_id = await _provider_and_model(dbsession)
    response = await client.post(f"{API}/", json={
        "name": f"rt-{uuid.uuid4().hex[:6]}", "provider_id": str(provider_id), "model_id": str(model_id),
        "target_node_id": str(machines.node.id), "model_source": "download_from_hf",
    })
    assert response.status_code == 409, response.text
    assert "Update the agent first" in response.json()["detail"]

    runtime = await _on_the_machine(dbsession, machines.node)
    for action in ("start", "restart"):
        response = await client.post(f"{API}/{runtime.id}/{action}")
        assert response.status_code == 409, response.text
    response = await client.patch(f"{API}/{runtime.id}", json={"generic_config": {"max_model_len": 4096}})
    assert response.status_code == 409, response.text
    assert machines.sent == []


async def test_an_engine_made_without_the_proxy_does_not_start_until_saved(
    client: AsyncClient, dbsession: AsyncSession, machines: _Machines,
) -> None:
    """The agent starts the container it has, as it was made: on every address."""
    runtime = await _on_the_machine(dbsession, machines.node)
    for action in ("start", "restart"):
        response = await client.post(f"{API}/{runtime.id}/{action}")
        assert response.status_code == 409, response.text
        assert "Save the runtime once" in response.json()["detail"]
    assert machines.sent == []
    response = await client.patch(f"{API}/{runtime.id}", json={
        "generic_config": {"max_model_len": 4096}, "provider_config": {"host_port": 8001},
    })
    assert response.status_code == 200, response.text
    assert [(c["command_type"], c["payload"].get("model_tls")) for c in machines.sent] == [
        (NodeCommandType.UPDATE_WORKLOAD.value, {"public_port": 8001, "internal_port": 28001}),
    ]


async def test_an_engine_made_without_the_proxy_still_stops(
    client: AsyncClient, dbsession: AsyncSession, machines: _Machines,
) -> None:
    """Until it can be saved, an administrator can stop it: a stop runs nothing (service.py stop_runtime)."""
    runtime = await _on_the_machine(dbsession, machines.node)
    response = await client.post(f"{API}/{runtime.id}/stop")
    assert response.status_code == 200, response.text
    assert [c["command_type"] for c in machines.sent] == [NodeCommandType.STOP_WORKLOAD.value]


async def test_a_save_takes_the_address_the_agent_answers(dbsession: AsyncSession) -> None:
    """After a save the engine is behind the proxy: the route follows, or chats went to it in plain HTTP."""
    node = await _machine(dbsession, PROXY)
    runtime = await _on_the_machine(dbsession, node)
    runtime.endpoint_url = "http://192.0.2.20:8001"
    await dbsession.flush()
    dao = NodeControlDAO(dbsession)
    nodes = NodeControlService(dao, pepper="test-pepper", enrollment_ttl_minutes=10, default_command_timeout_sec=300)
    command = await dao.create_command(
        node_id=node.id, command_type=NodeCommandType.UPDATE_WORKLOAD.value,
        payload_json={"runtime_id": str(runtime.id)}, idempotency_key=str(uuid.uuid4()), issued_by=None,
        correlation_id=str(runtime.id), timeout_sec=300,
    )
    await nodes.record_command_result(node_id=node.id, command_id=command.id, payload={
        "success": True,
        "result": {"runtime_id": str(runtime.id), "endpoint_url": "https://127.0.0.1:8001", "model_tls": True},
    })
    await dbsession.refresh(runtime)
    assert runtime.machine_tls is True
    assert runtime.endpoint_url == "https://192.0.2.20:8001"
    assert runtime.status == RuntimeStatus.RUNNING


async def test_with_model_traffic_tls_switched_off_no_engine_starts_on_a_machine(
    client: AsyncClient, dbsession: AsyncSession, machines: _Machines, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "machine_tls_enabled", False)
    runtime = await _on_the_machine(dbsession, machines.node)
    response = await client.post(f"{API}/{runtime.id}/start")
    assert response.status_code == 409, response.text
    assert "FADEN_BACKEND_MACHINE_TLS_ENABLED=false" in response.json()["detail"]
    assert machines.sent == []
