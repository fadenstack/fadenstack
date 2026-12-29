"""Machines that keep their models in different host folders, in one cluster.

The DGX pair on 29 Dec 2026: agent 0.3.3 gave a newly joined machine its own
model store (``~/.cache/faden-agent/models``) while the head kept
``~/.cache/huggingface``. The deployment compared the host folders, found two,
and sat on "Artifacts syncing" for twenty minutes, the reason in no API and no
page. Each machine's store is mounted at ``/models`` in its runtime container,
so both hold the model at one path there: that is what has to agree.
Where the copies really do sit at different container paths, the deployment
says so as its phase message.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import ModelAvailabilityDAO
from faden_backend.db.models.inference import (
    DeploymentPhase,
    EnvironmentStatus,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
    ModelAvailabilityStatus,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.db.models.node_control import InfraNode, NodeCommandType
from faden_backend.services.inference.drivers.ray import deployment as deployment_module
from faden_backend.services.inference.drivers.ray.deployment import RayDeploymentManager
from tests.platform_fixtures import DGX_SPARK_PLATFORM
from tests.test_inference_deployment_preparation import _FakeNodeControlService, _spec

OLD_STORE = "/home/user/.cache/huggingface"
NEW_STORE = "/home/user/.cache/faden-agent/models"
SNAPSHOT = "models--org--two-stores/snapshots/c0ffee"
REPO = "org/two-stores"


async def _cluster(
    dbsession: AsyncSession, head_paths: dict[str, str], worker_paths: dict[str, str],
    *, artifacts: dict[str, Any] | None = None,
) -> tuple[InferenceDeployment, InfraNode, InfraNode, LLMModel]:
    cp = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:8]}", driver="ray")
    dbsession.add(cp)
    await dbsession.flush()
    head = InfraNode(
        agent_id=f"spark-head-{uuid.uuid4().hex[:6]}", host="10.0.0.11", status="healthy",
        capabilities_json={**DGX_SPARK_PLATFORM, "paths": head_paths},
    )
    worker = InfraNode(
        agent_id=f"spark-new-{uuid.uuid4().hex[:6]}", host="10.0.0.12", status="healthy",
        capabilities_json={**DGX_SPARK_PLATFORM, "paths": worker_paths},
    )
    dbsession.add_all([head, worker])
    await dbsession.flush()
    env = InferenceEnvironment(
        control_plane_id=cp.id,
        name=f"env-{uuid.uuid4().hex[:8]}",
        head_node_id=head.id,
        status=EnvironmentStatus.READY.value,
        config_json={
            "runtime_bundle_id": "bundle-dgx-spark-gb10-v1",
            "artifacts": {"allow_remote_fetch": True} if artifacts is None else artifacts,
            "serve_open_listener": True,
        },
    )
    dbsession.add(env)
    await dbsession.flush()
    dbsession.add(InferenceEnvironmentNode(environment_id=env.id, node_id=head.id, role="head"))
    dbsession.add(InferenceEnvironmentNode(environment_id=env.id, node_id=worker.id, role="worker"))
    model = LLMModel(
        display_name=REPO, source=ModelSource.HUGGINGFACE, status=ModelStatus.AVAILABLE,
        hf_repo_id=REPO, hf_revision="main",
    )
    dbsession.add(model)
    await dbsession.flush()
    dep = InferenceDeployment(
        environment_id=env.id, model_id=model.id, name=f"dep-{uuid.uuid4().hex[:8]}",
        spec_json=_spec(), phase=DeploymentPhase.PENDING.value,
    )
    dbsession.add(dep)
    await dbsession.flush()
    return dep, head, worker, model


async def _ready(dbsession: AsyncSession, model: LLMModel, node: InfraNode, root: str) -> None:
    await ModelAvailabilityDAO(dbsession).mark(
        model_id=model.id, node_id=node.id, status=ModelAvailabilityStatus.READY,
        root_path=root, revision="c0ffee", manifest_sha256="sha256:abc", size_bytes=1000,
    )


async def _facts(dbsession: AsyncSession, dep: InferenceDeployment) -> Any:
    facts = await RayDeploymentManager()._resolve(dbsession, dep)  # noqa: SLF001
    assert not isinstance(facts, deployment_module._ResolveError), facts  # noqa: SLF001
    return facts


@pytest.mark.anyio()
async def test_machines_with_their_own_stores_load_from_one_container_path(dbsession: AsyncSession) -> None:
    """The DGX pair: two host folders, one ``/models`` path inside both containers."""
    dep, head, worker, model = await _cluster(
        dbsession, {"model_store": OLD_STORE}, {"model_store": NEW_STORE},
    )
    await _ready(dbsession, model, head, f"{OLD_STORE}/{SNAPSHOT}")
    await _ready(dbsession, model, worker, f"{NEW_STORE}/{SNAPSHOT}")

    facts = await _facts(dbsession, dep)

    assert facts.availability_root_path == f"/models/{SNAPSHOT}"
    assert facts.artifact_readiness.all_ready
    assert facts.artifact_layout_blockers == []


@pytest.mark.anyio()
async def test_copies_at_different_container_paths_name_both_machines(dbsession: AsyncSession) -> None:
    """The head uses its Hugging Face cache in place, the new machine its store: two paths in the containers."""
    dep, head, worker, model = await _cluster(
        dbsession,
        {"model_store": "/srv/faden/models", "hf_cache": f"{OLD_STORE}/hub"},
        {"model_store": NEW_STORE},
    )
    await _ready(dbsession, model, head, f"{OLD_STORE}/hub/{SNAPSHOT}")
    await _ready(dbsession, model, worker, f"{NEW_STORE}/{SNAPSHOT}")

    facts = await _facts(dbsession, dep)

    assert facts.availability_root_path is None
    assert not facts.artifact_readiness.all_ready
    [reason] = facts.artifact_layout_blockers
    assert "different paths inside their runtime containers" in reason
    assert f"{head.agent_id}: /root/.cache/huggingface/hub/{SNAPSHOT}" in reason
    assert f"{worker.agent_id}: /models/{SNAPSHOT}" in reason
    assert reason in facts.artifact_readiness.blockers


@pytest.mark.anyio()
async def test_a_copy_no_container_can_see_names_its_machine(dbsession: AsyncSession) -> None:
    dep, head, worker, model = await _cluster(
        dbsession, {"model_store": OLD_STORE}, {"model_store": NEW_STORE},
    )
    await _ready(dbsession, model, head, f"{OLD_STORE}/{SNAPSHOT}")
    await _ready(dbsession, model, worker, f"/mnt/elsewhere/{SNAPSHOT}")

    facts = await _facts(dbsession, dep)

    assert facts.availability_root_path is None
    assert any(
        f"/mnt/elsewhere/{SNAPSHOT} on machine {worker.agent_id} is not mapped" in b
        for b in facts.artifact_layout_blockers
    )


@pytest.mark.anyio()
async def test_a_machine_still_copying_is_not_a_layout_problem(dbsession: AsyncSession) -> None:
    """The new machine has no copy yet: the deployment waits for it, with no layout sentence."""
    dep, head, worker, model = await _cluster(
        dbsession, {"model_store": OLD_STORE}, {"model_store": NEW_STORE},
    )
    await _ready(dbsession, model, head, f"{OLD_STORE}/{SNAPSHOT}")

    facts = await _facts(dbsession, dep)

    assert facts.artifact_layout_blockers == []
    assert not facts.artifact_readiness.all_ready
    assert facts.availability_root_path is None
    assert facts.artifact_root_path == f"{OLD_STORE}/{SNAPSHOT}"


@pytest.mark.anyio()
async def test_the_reason_is_the_phase_message_and_nothing_is_applied(dbsession: AsyncSession) -> None:
    """Not "Artifacts syncing" for good: the sentence that names the machines and their paths."""
    dep, head, worker, model = await _cluster(
        dbsession,
        {"model_store": "/srv/faden/models", "hf_cache": f"{OLD_STORE}/hub"},
        {"model_store": NEW_STORE},
    )
    await _ready(dbsession, model, head, f"{OLD_STORE}/hub/{SNAPSHOT}")
    await _ready(dbsession, model, worker, f"{NEW_STORE}/{SNAPSHOT}")
    await dbsession.commit()
    fleet = _FakeNodeControlService()

    await RayDeploymentManager().reconcile_deployment(dbsession, dep, node_control=fleet)

    assert dep.phase == DeploymentPhase.PREPARING.value
    assert "different paths inside their runtime containers" in (dep.phase_message or "")
    assert "Artifacts syncing" not in (dep.phase_message or "")
    observation = (dep.observed_status_json or {})["observation"]
    assert observation["reason"] == "artifact_layout"
    assert observation["blockers"]
    assert not any(c["command_type"] == NodeCommandType.RUN_SERVE_APP.value for c in fleet.issued)


@pytest.mark.anyio()
async def test_a_server_only_cluster_waits_with_the_reason_rather_than_failing(dbsession: AsyncSession) -> None:
    """No remote fetch: the layout is no refusal to send the model, and moving a mount fixes it without a new deploy."""
    dep, head, worker, model = await _cluster(
        dbsession,
        {"model_store": "/srv/faden/models", "hf_cache": f"{OLD_STORE}/hub"},
        {"model_store": NEW_STORE},
        artifacts={},
    )
    await _ready(dbsession, model, head, f"{OLD_STORE}/hub/{SNAPSHOT}")
    await _ready(dbsession, model, worker, f"{NEW_STORE}/{SNAPSHOT}")
    await dbsession.commit()
    fleet = _FakeNodeControlService()

    await RayDeploymentManager().reconcile_deployment(dbsession, dep, node_control=fleet)

    assert dep.phase == DeploymentPhase.PREPARING.value
    assert (dep.observed_status_json or {})["observation"]["reason"] == "artifact_layout"
    assert not any(c["command_type"] == NodeCommandType.RUN_SERVE_APP.value for c in fleet.issued)


@pytest.mark.anyio()
async def test_a_machine_without_a_runtime_is_named_not_given_the_heads(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dep, head, worker, model = await _cluster(
        dbsession, {"model_store": OLD_STORE}, {"model_store": NEW_STORE},
    )
    await _ready(dbsession, model, head, f"{OLD_STORE}/{SNAPSHOT}")
    await _ready(dbsession, model, worker, f"{NEW_STORE}/{SNAPSHOT}")
    real = deployment_module.node_and_bundle_for

    async def _worker_uncertified(session: Any, node_id: Any, **kw: Any) -> Any:
        row, bundle = await real(session, node_id, **kw)
        return (row, None) if str(node_id) == str(worker.id) else (row, bundle)

    monkeypatch.setattr(deployment_module, "node_and_bundle_for", _worker_uncertified)

    facts = await _facts(dbsession, dep)

    assert facts.availability_root_path is None
    [reason] = facts.artifact_layout_blockers
    assert f"Machine {worker.agent_id} holds the model at {NEW_STORE}/{SNAPSHOT}" in reason
    assert "no certified runtime" in reason


@pytest.mark.anyio()
async def test_ray_on_the_host_still_compares_the_host_folders(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a runtime container the engine reads the host path itself: those must agree."""
    dep, head, worker, model = await _cluster(
        dbsession, {"model_store": OLD_STORE}, {"model_store": NEW_STORE},
    )
    await _ready(dbsession, model, head, f"{OLD_STORE}/{SNAPSHOT}")
    await _ready(dbsession, model, worker, f"{NEW_STORE}/{SNAPSHOT}")
    real = deployment_module.node_and_bundle_for

    async def _no_bundle(session: Any, node_id: Any, **kw: Any) -> Any:
        row, _bundle = await real(session, node_id, **kw)
        return row, None

    monkeypatch.setattr(deployment_module, "node_and_bundle_for", _no_bundle)

    facts = await _facts(dbsession, dep)

    assert facts.runtime_bundle is None
    assert facts.availability_root_path is None
    [reason] = facts.artifact_layout_blockers
    assert reason.startswith("Nodes report different artifact roots")


@pytest.mark.anyio()
async def test_ray_on_the_host_with_one_folder_loads_from_it(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    dep, head, worker, model = await _cluster(
        dbsession, {"model_store": OLD_STORE}, {"model_store": OLD_STORE},
    )
    await _ready(dbsession, model, head, f"{OLD_STORE}/{SNAPSHOT}")
    await _ready(dbsession, model, worker, f"{OLD_STORE}/{SNAPSHOT}")
    real = deployment_module.node_and_bundle_for

    async def _no_bundle(session: Any, node_id: Any, **kw: Any) -> Any:
        row, _bundle = await real(session, node_id, **kw)
        return row, None

    monkeypatch.setattr(deployment_module, "node_and_bundle_for", _no_bundle)

    facts = await _facts(dbsession, dep)

    assert facts.artifact_layout_blockers == []
    assert facts.availability_root_path == f"{OLD_STORE}/{SNAPSHOT}"
