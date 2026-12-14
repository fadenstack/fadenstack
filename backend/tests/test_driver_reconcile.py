"""Reconcile through the managers held by registered drivers."""

import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import (
    DeploymentDesiredState,
    DeploymentPhase,
    EnvironmentStatus,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.node_control import InfraNode, NodeCommandType
from faden_backend.services.inference.registry import registry
from faden_backend.services.llm import monitoring
from faden_backend.services.llm.monitoring import MonitoringProvisioner
from tests.golden.conftest import SealingFakeNodeControl
from tests.golden.test_mac_golden import _seed_fixed_mac_stack
from tests.golden.test_ray_golden import DGX_SPARK_PLATFORM, _healthy_cluster_probe

pytestmark = pytest.mark.anyio


@pytest.fixture
async def ray_head(dbsession: AsyncSession) -> tuple[InferenceEnvironment, InferenceEnvironmentNode]:
    plane = InferenceControlPlane(name="manager-ray", driver="ray")
    node = InfraNode(
        agent_id="manager-ray-head", host="10.0.0.1", status="healthy",
        capabilities_json=DGX_SPARK_PLATFORM,
    )
    dbsession.add_all([plane, node])
    await dbsession.flush()
    environment = InferenceEnvironment(
        control_plane_id=plane.id, name="rec-ray-env", head_node_id=node.id,
        desired_state="running", config_json={"ray_tls": False},
        observed_status_json={
            "resolved_fabric": {
                "node_bindings": {str(node.id): {"node_id": str(node.id), "ip": node.host}},
            },
        },
    )
    dbsession.add(environment)
    await dbsession.flush()
    member = InferenceEnvironmentNode(environment_id=environment.id, node_id=node.id, role="head")
    dbsession.add(member)
    await dbsession.flush()
    return environment, member


@pytest.fixture
def ray_node_control(dbsession: AsyncSession) -> SealingFakeNodeControl:
    return SealingFakeNodeControl(
        dbsession,
        result_json=_healthy_cluster_probe(),
        results={
            NodeCommandType.ENSURE_RAY_RUNTIME.value: {"installed": True, "version": "2.58.0"},
            NodeCommandType.START_RAY_HEAD.value: {"started": True},
        },
    )


async def test_ray_environment_manager_writes_member_status_from_its_probe(
    dbsession: AsyncSession,
    ray_head: tuple[InferenceEnvironment, InferenceEnvironmentNode],
    ray_node_control: SealingFakeNodeControl,
) -> None:
    environment, member = ray_head
    manager = registry.get("ray")().environment_manager

    before = datetime.now(UTC)
    await manager.reconcile_environment(dbsession, environment, node_control=ray_node_control)
    await dbsession.flush()
    await dbsession.refresh(member)

    assert member.member_status == "alive"
    assert member.joined_at is not None
    assert before <= member.joined_at <= datetime.now(UTC)


@pytest.fixture
async def targets_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Path]:
    targets = tmp_path / "targets.json"
    targets.write_text("[]", encoding="utf-8")
    provisioner = MonitoringProvisioner(
        targets_file=str(targets),
        dashboard_dir=str(tmp_path),
        template_path=str(
            Path(__file__).resolve().parents[2] / "shared/grafana/dashboards/templates/vllm-runtime.json"
        ),
    )
    monkeypatch.setattr(monitoring, "get_monitoring_provisioner", lambda: provisioner)
    monkeypatch.setattr(provisioner, "_prom_reload", lambda: True)
    try:
        yield targets
    finally:
        await provisioner.close()


async def test_ray_environment_manager_registers_targets_from_its_probe(
    dbsession: AsyncSession,
    ray_head: tuple[InferenceEnvironment, InferenceEnvironmentNode],
    ray_node_control: SealingFakeNodeControl,
    targets_file: Path,
) -> None:
    environment, _ = ray_head
    manager = registry.get("ray")().environment_manager

    await manager.reconcile_environment(dbsession, environment, node_control=ray_node_control)

    assert json.loads(targets_file.read_text(encoding="utf-8")) == [
        {
            "targets": ["10.0.0.1:40535"],
            "labels": {
                "job": "ray",
                "environment_id": str(environment.id),
                "environment_name": "rec-ray-env",
                "runtime_name": "rec-ray-env",
                "node_host": "10.0.0.1",
            },
        },
    ]


async def test_ray_environment_manager_keeps_member_row_when_status_writeback_fails(
    dbsession: AsyncSession,
    ray_head: tuple[InferenceEnvironment, InferenceEnvironmentNode],
    ray_node_control: SealingFakeNodeControl,
    targets_file: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    environment, member = ray_head
    node = await dbsession.get(InfraNode, member.node_id)
    assert node is not None
    # While the agent reconnects, reconciliation keeps the last observation.
    node.status = "offline"
    node.last_seen = datetime.now(UTC)
    environment.status = EnvironmentStatus.READY.value
    environment.observed_status_json = {
        **environment.observed_status_json,
        "cluster": {**_healthy_cluster_probe(), "nodes": 1},
    }
    joined_at = datetime(2026, 1, 1, tzinfo=UTC)
    member.member_status = "dead"
    member.joined_at = joined_at
    await dbsession.flush()
    manager = registry.get("ray")().environment_manager

    await manager.reconcile_environment(dbsession, environment, node_control=ray_node_control)

    await dbsession.flush()
    await dbsession.refresh(member)
    assert member.member_status == "dead"
    assert member.joined_at == joined_at
    (target,) = json.loads(targets_file.read_text(encoding="utf-8"))
    assert target["targets"] == ["10.0.0.1:40535"]
    assert target["labels"]["environment_id"] == str(environment.id)
    assert (
        "faden_backend.services.inference.drivers.ray.post_reconcile",
        logging.ERROR,
        f"Could not record member status for environment {environment.id}",
    ) in caplog.record_tuples


async def test_ray_environment_manager_writes_member_status_when_targets_write_fails(
    dbsession: AsyncSession,
    ray_head: tuple[InferenceEnvironment, InferenceEnvironmentNode],
    ray_node_control: SealingFakeNodeControl,
    targets_file: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    environment, member = ray_head
    targets_file.rename(targets_file.with_suffix(".previous.json"))
    targets_file.mkdir()
    manager = registry.get("ray")().environment_manager

    await manager.reconcile_environment(dbsession, environment, node_control=ray_node_control)

    await dbsession.flush()
    await dbsession.refresh(member)
    assert member.member_status == "alive"
    assert member.joined_at is not None
    assert (
        "faden_backend.services.inference.drivers.ray.post_reconcile",
        logging.ERROR,
        f"Could not register Prometheus targets for environment {environment.id}",
    ) in caplog.record_tuples
    assert "IsADirectoryError" in caplog.text


def assert_native_target(targets_file: Path, environment: InferenceEnvironment) -> None:
    assert json.loads(targets_file.read_text(encoding="utf-8")) == [
        {
            "targets": ["10.0.0.9:9468"],
            "labels": {
                "job": "native",
                "environment_id": str(environment.id),
                "environment_name": "mac-fixed-env",
                "runtime_name": "mac-fixed-env",
                "node_host": "10.0.0.9",
            },
        },
    ]


async def test_mac_environment_manager_registers_the_native_target(
    dbsession: AsyncSession, targets_file: Path,
) -> None:
    environment, node, deployment = await _seed_fixed_mac_stack(dbsession)
    node.capabilities_json = {**node.capabilities_json, "native_metrics": {"port": 9468}}
    deployment.phase = DeploymentPhase.RUNNING.value
    await dbsession.flush()
    node_control = SealingFakeNodeControl(
        dbsession,
        results={
            NodeCommandType.STAGE_NATIVE_RUNTIME.value: {
                "staged": True,
                "runtime_root": "/var/db/fadenstack/runtimes/vllm0.34.0",
            },
        },
    )
    manager = registry.get("vllm-metal")().environment_manager

    await manager.reconcile_environment(dbsession, environment, node_control=node_control)

    assert environment.status == EnvironmentStatus.READY.value
    assert_native_target(targets_file, environment)


async def test_mac_deployment_manager_registers_the_target_after_starting_the_worker(
    dbsession: AsyncSession, targets_file: Path,
) -> None:
    environment, node, deployment = await _seed_fixed_mac_stack(
        dbsession, env_status=EnvironmentStatus.READY.value,
    )
    node.capabilities_json = {**node.capabilities_json, "native_metrics": {"port": 9468}}
    await dbsession.flush()
    node_control = SealingFakeNodeControl(
        dbsession,
        results={
            NodeCommandType.START_NATIVE_WORKER.value: {"pid": 4242, "port": 28100},
            NodeCommandType.NATIVE_WORKER_STATUS.value: {"state": "ready", "port": 28100},
            NodeCommandType.MODEL_TLS_ROUTE.value: {"protected": True},
        },
    )
    manager = registry.get("vllm-metal")().deployment_manager

    assert deployment.phase == DeploymentPhase.PENDING.value
    await manager.reconcile_deployment(dbsession, deployment, node_control=node_control)

    assert deployment.phase == DeploymentPhase.RUNNING.value
    assert_native_target(targets_file, environment)


async def test_ray_environment_manager_leaves_follow_ups_untouched_when_the_pass_raises(
    dbsession: AsyncSession,
    ray_head: tuple[InferenceEnvironment, InferenceEnvironmentNode],
    ray_node_control: SealingFakeNodeControl,
    targets_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environment, member = ray_head
    environment.observed_status_json = {
        **environment.observed_status_json,
        "cluster": _healthy_cluster_probe(),
    }
    await dbsession.flush()

    async def unavailable(**_: Any) -> None:
        raise RuntimeError("simulated command service failure")

    monkeypatch.setattr(ray_node_control, "issue_command", unavailable)
    manager = registry.get("ray")().environment_manager

    with pytest.raises(RuntimeError, match="simulated command service failure"):
        await manager.reconcile_environment(dbsession, environment, node_control=ray_node_control)

    await dbsession.flush()
    await dbsession.refresh(member)
    assert member.member_status is None
    assert member.joined_at is None
    assert json.loads(targets_file.read_text(encoding="utf-8")) == []


@pytest.fixture
def failing_mac_node_control(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> tuple[SealingFakeNodeControl, RuntimeError]:
    node_control = SealingFakeNodeControl(dbsession)
    error = RuntimeError("simulated command service failure")

    async def unavailable(**_: Any) -> None:
        raise error

    monkeypatch.setattr(node_control, "issue_command", unavailable)
    return node_control, error


async def test_mac_deployment_manager_leaves_targets_untouched_when_the_pass_raises(
    dbsession: AsyncSession,
    targets_file: Path,
    failing_mac_node_control: tuple[SealingFakeNodeControl, RuntimeError],
) -> None:
    _, node, deployment = await _seed_fixed_mac_stack(
        dbsession, env_status=EnvironmentStatus.READY.value,
    )
    node.capabilities_json = {**node.capabilities_json, "native_metrics": {"port": 9468}}
    deployment.phase = DeploymentPhase.RUNNING.value
    await dbsession.flush()
    before = targets_file.read_bytes()
    node_control, command_error = failing_mac_node_control
    manager = registry.get("vllm-metal")().deployment_manager

    with pytest.raises(RuntimeError) as raised:
        await manager.reconcile_deployment(dbsession, deployment, node_control=node_control)

    assert raised.value is command_error
    assert targets_file.read_bytes() == before


async def test_mac_environment_manager_leaves_targets_untouched_when_the_pass_raises(
    dbsession: AsyncSession,
    targets_file: Path,
    failing_mac_node_control: tuple[SealingFakeNodeControl, RuntimeError],
) -> None:
    environment, node, deployment = await _seed_fixed_mac_stack(dbsession)
    node.capabilities_json = {**node.capabilities_json, "native_metrics": {"port": 9468}}
    deployment.phase = DeploymentPhase.RUNNING.value
    await dbsession.flush()
    before = targets_file.read_bytes()
    node_control, command_error = failing_mac_node_control
    manager = registry.get("vllm-metal")().environment_manager

    with pytest.raises(RuntimeError) as raised:
        await manager.reconcile_environment(dbsession, environment, node_control=node_control)

    assert raised.value is command_error
    assert targets_file.read_bytes() == before


async def test_mac_deployment_manager_skips_metrics_without_an_environment(
    dbsession: AsyncSession, targets_file: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    deployment = InferenceDeployment(
        id=uuid.uuid4(), environment_id=uuid.uuid4(),
        desired_state=DeploymentDesiredState.ACTIVE.value, generation=1,
    )
    manager = registry.get("vllm-metal")().deployment_manager

    with caplog.at_level(logging.ERROR):
        await manager.reconcile_deployment(
            dbsession, deployment, node_control=SealingFakeNodeControl(dbsession),
        )

    assert deployment.phase == DeploymentPhase.FAILED.value
    assert deployment.phase_message == "environment not found"
    assert json.loads(targets_file.read_text(encoding="utf-8")) == []
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
