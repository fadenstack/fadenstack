"""Runtime selection through the API for a Mac environment."""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import (
    EnvironmentStatus,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.db.models.node_control import InfraNode, NodeCommandStatus, NodeCommandType
from faden_backend.services.inference import membership, runtime_choice
from faden_backend.services.inference.bundles import RuntimeBundleRegistry
from faden_backend.services.inference.drivers.vllm_metal import environment as mac_driver
from faden_backend.services.inference.registry import registry as driver_registry
from faden_backend.services.inference.service import EnvironmentService
from tests.golden.conftest import SealingFakeNodeControl
from tests.test_inference_api import API, authed_fapp, superuser  # noqa: F401 (fixtures)
from tests.test_native_bundles import GB10, MAC

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("authed_fapp")]

MAC_RUNTIME = "faden-native-vllm-metal-darwin-arm64-vllm0.35.0"
MAC_PREVIOUS = "faden-native-vllm-metal-darwin-arm64-vllm0.34.0"
MAC_PREVIEW = "faden-native-vllm-metal-darwin-arm64-preview"
MAC_NEWER_STABLE = "faden-native-vllm-metal-darwin-arm64-newer-stable"
RAY_RUNTIME = "faden-ray-vllm-gb10-ray2.58-vllm0.31.0"
STAGE = NodeCommandType.STAGE_NATIVE_RUNTIME.value
STAGED = {"staged": True, "runtime_root": "/var/db/fadenstack/runtimes/vllm0.35.0"}


async def make_environment(
    session: AsyncSession, *, driver: str, capabilities: dict[str, Any],
) -> InferenceEnvironment:
    suffix = uuid.uuid4().hex[:8]
    plane = InferenceControlPlane(name=f"plane-{suffix}", driver=driver)
    node = InfraNode(
        agent_id=f"node-{suffix}", host="192.0.2.9", status="healthy", capabilities_json=capabilities,
    )
    session.add_all([plane, node])
    await session.flush()
    env = InferenceEnvironment(control_plane_id=plane.id, name=f"env-{suffix}", desired_state="running")
    session.add(env)
    await session.flush()
    session.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head"))
    await session.flush()
    return env


@pytest.fixture()
async def mac_environment(dbsession: AsyncSession) -> InferenceEnvironment:
    return await make_environment(dbsession, driver="vllm-metal", capabilities=MAC)


@pytest.fixture()
def catalogue(monkeypatch: pytest.MonkeyPatch) -> RuntimeBundleRegistry:
    catalogue = RuntimeBundleRegistry()
    monkeypatch.setattr(runtime_choice, "default_bundle_registry", catalogue)
    monkeypatch.setattr(mac_driver, "default_bundle_registry", catalogue)
    return catalogue


@pytest.fixture()
def preview_catalogue(catalogue: RuntimeBundleRegistry) -> RuntimeBundleRegistry:
    stable = catalogue.get_bundle(MAC_RUNTIME)
    assert stable is not None
    preview = stable.model_copy(update={
        "bundle_id": MAC_PREVIEW,
        "certification": stable.certification.model_copy(update={"channel": "preview"}),
    })
    catalogue.register_bundle(preview)
    return catalogue


def runtime_url(env: InferenceEnvironment) -> str:
    return f"{API}/environments/{env.id}/runtime"


async def test_mac_lists_and_defaults_to_the_shipped_runtime(
    client: AsyncClient, mac_environment: InferenceEnvironment,
) -> None:
    response = await client.get(runtime_url(mac_environment))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["runs"] == [MAC_RUNTIME]
    assert body["update"] is None
    assert [runtime["bundle_id"] for runtime in body["runtimes"]] == [MAC_RUNTIME, MAC_PREVIOUS]
    runtime = body["runtimes"][0]
    assert runtime["default"] is True
    assert body["runtimes"][1]["default"] is False
    assert runtime["channel"] == "stable"
    assert runtime["vllm_version"] == "0.35.0"


async def test_mac_accepts_its_runtime_and_refuses_a_ray_runtime(
    client: AsyncClient, mac_environment: InferenceEnvironment,
) -> None:
    url = runtime_url(mac_environment)
    accepted = await client.post(url, json={"runtime": MAC_RUNTIME})
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["runs"] == [MAC_RUNTIME]

    refused = await client.post(url, json={"runtime": RAY_RUNTIME})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"] == (
        "No machine of this cluster can run faden-ray-vllm-gb10-ray2.58-vllm0.31.0: it is built for other hardware."
    )


@pytest.mark.usefixtures("preview_catalogue")
async def test_mac_offers_a_preview_without_defaulting_to_it(
    client: AsyncClient, mac_environment: InferenceEnvironment,
) -> None:
    url = runtime_url(mac_environment)
    response = await client.get(url)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["runs"] == [MAC_RUNTIME]
    assert body["update"] is None
    runtimes = {runtime["bundle_id"]: runtime for runtime in body["runtimes"]}
    assert set(runtimes) == {MAC_RUNTIME, MAC_PREVIOUS, MAC_PREVIEW}
    assert runtimes[MAC_RUNTIME]["default"] is True
    assert runtimes[MAC_PREVIOUS]["default"] is False
    assert runtimes[MAC_PREVIEW]["default"] is False
    assert runtimes[MAC_PREVIEW]["channel"] == "preview"

    switched = await client.post(url, json={"runtime": MAC_PREVIEW})
    assert switched.status_code == 200, switched.text
    response = await client.get(url)
    assert response.status_code == 200, response.text
    assert response.json()["runs"] == [MAC_PREVIEW]
    assert response.json()["applied"] is False


async def test_mac_has_no_runtime_settings_to_apply(
    client: AsyncClient, mac_environment: InferenceEnvironment,
) -> None:
    response = await client.post(f"{runtime_url(mac_environment)}/apply-settings")

    assert response.status_code == 200, response.text
    assert response.json()["settings_pending"] is False


async def test_mac_and_ray_list_runtimes_for_their_own_drivers(
    client: AsyncClient, dbsession: AsyncSession, mac_environment: InferenceEnvironment,
) -> None:
    ray_environment = await make_environment(dbsession, driver="ray", capabilities=GB10)

    ray = await client.get(runtime_url(ray_environment))
    assert ray.status_code == 200, ray.text
    assert [runtime["bundle_id"] for runtime in ray.json()["runtimes"]] == [
        "faden-ray-vllm-gb10-ray2.58-vllm0.31.0-2", RAY_RUNTIME, "faden-ray-vllm-gb10-ray2.58-vllm0.29.0",
    ]

    mac = await client.get(runtime_url(mac_environment))
    assert mac.status_code == 200, mac.text
    mac_runtimes = [runtime["bundle_id"] for runtime in mac.json()["runtimes"]]
    assert mac_runtimes and all(runtime.startswith("faden-native-vllm-metal-darwin-") for runtime in mac_runtimes)


async def read_runtime(client: AsyncClient, url: str) -> dict[str, Any]:
    response = await client.get(url)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.usefixtures("preview_catalogue")
async def test_mac_applies_a_runtime_only_after_successful_staging(
    client: AsyncClient, dbsession: AsyncSession, mac_environment: InferenceEnvironment,
) -> None:
    driver = driver_registry.get("vllm-metal")
    assert driver is not None
    manager = driver().environment_manager
    url = runtime_url(mac_environment)
    succeeded = SealingFakeNodeControl(dbsession, result_json=STAGED)

    await manager.reconcile_environment(dbsession, mac_environment, node_control=succeeded)
    status = await read_runtime(client, url)
    assert status["runs"] == [MAC_RUNTIME]
    assert status["applied"] is True
    assert status["restarting"] is False

    switched = await client.post(url, json={"runtime": MAC_PREVIEW})
    assert switched.status_code == 200, switched.text

    running = SealingFakeNodeControl(dbsession, status=NodeCommandStatus.RUNNING.value)
    await manager.reconcile_environment(dbsession, mac_environment, node_control=running)
    status = await read_runtime(client, url)
    assert status["applied"] is False
    assert status["restarting"] is True

    [stage] = running.by_type(STAGE)
    stage.status = NodeCommandStatus.FAILED.value
    await dbsession.flush()
    await manager.reconcile_environment(dbsession, mac_environment, node_control=running)
    status = await read_runtime(client, url)
    assert status["applied"] is False
    assert status["restarting"] is True

    await manager.reconcile_environment(dbsession, mac_environment, node_control=succeeded)
    status = await read_runtime(client, url)
    assert status["runs"] == [MAC_PREVIEW]
    assert status["applied"] is True
    assert status["restarting"] is False


async def test_mac_keeps_its_staged_runtime_when_a_newer_stable_one_is_offered(
    client: AsyncClient, dbsession: AsyncSession, mac_environment: InferenceEnvironment,
    catalogue: RuntimeBundleRegistry,
) -> None:
    driver = driver_registry.get("vllm-metal")
    assert driver is not None
    manager = driver().environment_manager
    node_control = SealingFakeNodeControl(dbsession, result_json=STAGED)
    await manager.reconcile_environment(dbsession, mac_environment, node_control=node_control)
    [stage] = node_control.by_type(STAGE)

    stable = catalogue.get_bundle(MAC_RUNTIME)
    assert stable is not None
    catalogue.register_bundle(stable.model_copy(update={
        "bundle_id": MAC_NEWER_STABLE,
        "certification": stable.certification.model_copy(update={"timestamp": "2026-12-21T10:00:00Z"}),
    }))

    await manager.reconcile_environment(dbsession, mac_environment, node_control=node_control)

    assert node_control.by_type(STAGE) == [stage]
    status = await read_runtime(client, runtime_url(mac_environment))
    assert status["runs"] == [MAC_RUNTIME]
    assert status["update"] == MAC_NEWER_STABLE


async def replace_stopped_mac(
    session: AsyncSession, env: InferenceEnvironment, old_node_id: uuid.UUID,
) -> InfraNode:
    assert env.status == EnvironmentStatus.STOPPED
    result = await membership.remove_member(session, None, env.id, old_node_id)
    assert result == {"removed": True, "pending": False}
    replacement = InfraNode(
        agent_id=f"node-{uuid.uuid4().hex[:8]}", host="192.0.2.10", status="healthy", capabilities_json=MAC,
    )
    session.add(replacement)
    await session.flush()
    await EnvironmentService(session).add_node(env.id, replacement.id, role="head")
    return replacement


@pytest.mark.parametrize("agent_too_old", [False, True], ids=["capable-agent", "agent-updated"])
async def test_mac_stages_the_runtime_on_a_replacement_machine(
    client: AsyncClient, dbsession: AsyncSession, mac_environment: InferenceEnvironment, agent_too_old: bool,
) -> None:
    driver = driver_registry.get("vllm-metal")
    assert driver is not None
    manager = driver().environment_manager
    env = mac_environment
    service = EnvironmentService(dbsession)
    succeeded = SealingFakeNodeControl(dbsession, result_json=STAGED)
    await manager.reconcile_environment(dbsession, env, node_control=succeeded)
    [original_stage] = succeeded.by_type(STAGE)
    assert env.observed_status_json["runtime"] == {str(original_stage.node_id): MAC_RUNTIME}

    await service.update(env.id, desired_state="stopped")
    await manager.reconcile_environment(dbsession, env, node_control=succeeded)
    replacement = await replace_stopped_mac(dbsession, env, original_stage.node_id)
    await service.update(env.id, desired_state="running")
    running = SealingFakeNodeControl(dbsession, status=NodeCommandStatus.RUNNING.value)
    if agent_too_old:
        replacement.capabilities_json = {**MAC, "native_runtime": 0}
        await manager.reconcile_environment(dbsession, env, node_control=running)
        assert env.status == EnvironmentStatus.FAILED
        assert env.head_node_id == replacement.id
        assert running.by_type(STAGE) == []
        replacement.capabilities_json = MAC

    await manager.reconcile_environment(dbsession, env, node_control=running)
    assert [command.node_id for command in running.by_type(STAGE)] == [replacement.id]
    [stage] = running.by_type(STAGE)
    assert stage.payload_json == original_stage.payload_json
    assert stage.idempotency_key == original_stage.idempotency_key
    assert env.status == EnvironmentStatus.PREPARING
    assert str(replacement.id) not in env.observed_status_json.get("runtime", {})

    stage.status = NodeCommandStatus.SUCCEEDED.value
    stage.result_json = STAGED
    await dbsession.flush()
    await manager.reconcile_environment(dbsession, env, node_control=running)
    assert env.status == EnvironmentStatus.READY
    assert env.observed_status_json["runtime"] == {str(replacement.id): MAC_RUNTIME}
    status = await read_runtime(client, runtime_url(env))
    assert status["runs"] == [MAC_RUNTIME]
    assert status["applied"] is True
    assert status["restarting"] is False

    await manager.reconcile_environment(dbsession, env, node_control=running)
    assert running.by_type(STAGE) == [stage]


async def test_mac_deployment_sends_its_start_step_to_the_replacement_machine(
    dbsession: AsyncSession, mac_environment: InferenceEnvironment,
) -> None:
    driver_type = driver_registry.get("vllm-metal")
    assert driver_type is not None
    driver = driver_type()
    env = mac_environment
    service = EnvironmentService(dbsession)
    start_type = NodeCommandType.START_NATIVE_WORKER.value
    node_control = SealingFakeNodeControl(dbsession, results={
        STAGE: STAGED,
        start_type: {"pid": 4242, "port": 28100},
        NodeCommandType.NATIVE_WORKER_STATUS.value: {"state": "starting"},
    })
    await driver.environment_manager.reconcile_environment(dbsession, env, node_control=node_control)
    [original_stage] = node_control.by_type(STAGE)
    model = LLMModel(
        display_name="test-model", source=ModelSource.HUGGINGFACE, status=ModelStatus.AVAILABLE,
        hf_repo_id="test/model", hf_revision="main",
    )
    dbsession.add(model)
    await dbsession.flush()
    deployment = InferenceDeployment(
        environment_id=env.id, model_id=model.id, name="test-deployment",
        spec_json={"artifacts": {"source": "local_path", "root_path": "/var/db/fadenstack/agent/models/test-model"}},
    )
    dbsession.add(deployment)
    await dbsession.flush()
    await driver.deployment_manager.reconcile_deployment(dbsession, deployment, node_control=node_control)
    assert [command.node_id for command in node_control.by_type(start_type)] == [original_stage.node_id]

    await service.update(env.id, desired_state="stopped")
    await driver.environment_manager.reconcile_environment(dbsession, env, node_control=node_control)
    replacement = await replace_stopped_mac(dbsession, env, original_stage.node_id)
    await service.update(env.id, desired_state="running")
    await driver.environment_manager.reconcile_environment(dbsession, env, node_control=node_control)
    await driver.deployment_manager.reconcile_deployment(dbsession, deployment, node_control=node_control)
    await driver.deployment_manager.reconcile_deployment(dbsession, deployment, node_control=node_control)

    assert [command.node_id for command in node_control.by_type(start_type)] == [
        original_stage.node_id, replacement.id,
    ]


async def test_mac_records_an_already_staged_runtime_from_older_status(
    client: AsyncClient, dbsession: AsyncSession, mac_environment: InferenceEnvironment,
) -> None:
    driver = driver_registry.get("vllm-metal")
    assert driver is not None
    manager = driver().environment_manager
    env = mac_environment
    node_control = SealingFakeNodeControl(dbsession, result_json=STAGED)
    await manager.reconcile_environment(dbsession, env, node_control=node_control)
    [stage] = node_control.by_type(STAGE)
    observed = dict(env.observed_status_json)
    observed.pop("runtime")
    env.observed_status_json = observed
    await dbsession.flush()

    await manager.reconcile_environment(dbsession, env, node_control=node_control)

    assert node_control.by_type(STAGE) == [stage]
    assert env.observed_status_json["runtime"] == {str(stage.node_id): MAC_RUNTIME}
    status = await read_runtime(client, runtime_url(env))
    assert status["runs"] == [MAC_RUNTIME]
    assert status["applied"] is True
    assert status["restarting"] is False


def register_newer_stable(catalogue: RuntimeBundleRegistry) -> None:
    stable = catalogue.get_bundle(MAC_RUNTIME)
    assert stable is not None
    catalogue.register_bundle(stable.model_copy(update={
        "bundle_id": MAC_NEWER_STABLE,
        "certification": stable.certification.model_copy(update={"timestamp": "2026-12-21T10:00:00Z"}),
    }))


async def test_mac_keeps_its_staged_runtime_after_a_stop_and_start(
    client: AsyncClient, dbsession: AsyncSession, mac_environment: InferenceEnvironment,
    catalogue: RuntimeBundleRegistry,
) -> None:
    driver = driver_registry.get("vllm-metal")
    assert driver is not None
    manager = driver().environment_manager
    env = mac_environment
    service = EnvironmentService(dbsession)
    node_control = SealingFakeNodeControl(dbsession, result_json=STAGED)
    await manager.reconcile_environment(dbsession, env, node_control=node_control)
    [stage] = node_control.by_type(STAGE)

    await service.update(env.id, desired_state="stopped")
    await manager.reconcile_environment(dbsession, env, node_control=node_control)
    assert env.status == EnvironmentStatus.STOPPED
    register_newer_stable(catalogue)
    await service.update(env.id, desired_state="running")
    await manager.reconcile_environment(dbsession, env, node_control=node_control)

    assert node_control.by_type(STAGE) == [stage]
    status = await read_runtime(client, runtime_url(env))
    assert status["runs"] == [MAC_RUNTIME]
    assert status["applied"] is True
    assert status["update"] == MAC_NEWER_STABLE


async def test_mac_keeps_its_staged_runtime_when_a_new_stable_runtime_fails_to_stage(
    client: AsyncClient, dbsession: AsyncSession, mac_environment: InferenceEnvironment,
    catalogue: RuntimeBundleRegistry,
) -> None:
    driver = driver_registry.get("vllm-metal")
    assert driver is not None
    manager = driver().environment_manager
    env = mac_environment
    succeeded = SealingFakeNodeControl(dbsession, result_json=STAGED)
    await manager.reconcile_environment(dbsession, env, node_control=succeeded)
    register_newer_stable(catalogue)
    url = runtime_url(env)
    switched = await client.post(url, json={"runtime": MAC_NEWER_STABLE})
    assert switched.status_code == 200, switched.text

    failed = SealingFakeNodeControl(dbsession, status=NodeCommandStatus.FAILED.value)
    await manager.reconcile_environment(dbsession, env, node_control=failed)
    [stage] = failed.by_type(STAGE)
    assert stage.payload_json["bundle_id"] == MAC_NEWER_STABLE
    assert env.status == EnvironmentStatus.FAILED

    status = await read_runtime(client, url)
    assert status["runs"] == [MAC_NEWER_STABLE]
    assert status["applied"] is False
    assert status["restarting"] is True
