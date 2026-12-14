"""Reconcile through the managers held by registered drivers."""

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import (
    InferenceControlPlane,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.node_control import InfraNode, NodeCommandType
from faden_backend.services.inference.registry import registry
from tests.golden.conftest import SealingFakeNodeControl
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
