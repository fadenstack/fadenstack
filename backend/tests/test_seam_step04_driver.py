import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import EndpointDAO
from faden_backend.db.models.inference import (
    DeploymentPhase,
    EndpointStatus,
    EnvironmentStatus,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.db.models.node_control import InfraNode, NodeCommandStatus, NodeCommandType
from faden_backend.services.inference.bundles import RuntimeBundleRegistry, load_bundle_manifest
from faden_backend.services.inference.drivers.vllm_metal import deployment as metal_deployment
from faden_backend.services.inference.drivers.vllm_metal.deployment import VllmMetalDeploymentManager
from faden_backend.services.nodes import payload_secrets
from faden_backend.services.nodes.service import NodeControlService
from faden_backend.settings import settings
from tests.golden.conftest import SealingFakeNodeControl
from tests.test_native_bundle_fields import MAC_MANIFEST, write_entry
from tests.test_native_bundles import MAC

pytestmark = pytest.mark.anyio()

MAC_034 = "faden-native-vllm-metal-darwin-arm64-vllm0.34.0"
TOKENIZER = "Qwen/Qwen3-0.6B"
START = NodeCommandType.START_NATIVE_WORKER.value
STATUS = NodeCommandType.NATIVE_WORKER_STATUS.value
ROUTE = NodeCommandType.MODEL_TLS_ROUTE.value
PUBLISHED_RECORD = {"algorithm": "gumbel", "context_width": 4, "key_version": 2, "tokenizer": TOKENIZER}


@pytest.fixture
async def deployment(dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> InferenceDeployment:
    monkeypatch.setattr(settings, "provenance_enabled", True)
    monkeypatch.setattr(settings, "provenance_watermark_keys", "2:4242")
    plane = InferenceControlPlane(name="test-watermark-plane", driver="vllm-metal")
    node = InfraNode(
        agent_id="test-watermark-mac", host="192.0.2.1", status="healthy",
        capabilities_json={**MAC, "metal": {"unified_memory_bytes": 64 * 2**30}},
    )
    model = LLMModel(
        id=uuid.UUID("11111111-1111-4111-8111-000000000004"),
        display_name=TOKENIZER, source=ModelSource.HUGGINGFACE, status=ModelStatus.AVAILABLE,
        hf_repo_id=TOKENIZER, hf_revision="main",
    )
    dbsession.add_all([plane, node, model])
    await dbsession.flush()
    environment = InferenceEnvironment(
        name="test-watermark-env", control_plane_id=plane.id,
        desired_state="running", status=EnvironmentStatus.READY.value,
    )
    dbsession.add(environment)
    await dbsession.flush()
    dbsession.add(InferenceEnvironmentNode(environment_id=environment.id, node_id=node.id, role="head"))
    deployment = InferenceDeployment(
        id=uuid.UUID("11111111-1111-4111-8111-000000000005"),
        environment_id=environment.id, model_id=model.id, name="test-watermark-deployment",
        spec_json={
            "api_version": "inference.fadenstack.com/v1alpha1",
            "engine": {"name": "vllm", "config": {}},
            "scale": {"replicas": 1},
            "artifacts": {"source": "local_path", "root_path": "/var/db/fadenstack/agent/models/qwen3-0.6b"},
            "service": {"path": "/v1"},
        },
    )
    dbsession.add(deployment)
    await dbsession.flush()
    return deployment


@pytest.fixture
async def mac_catalogue_runtime(
    dbsession: AsyncSession, deployment: InferenceDeployment, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> str:
    entry = json.loads(MAC_MANIFEST.read_text(encoding="utf-8"))
    entry["runtime_id"] = f"{MAC_034}-fixture"
    capability = getattr(request, "param", True)
    if capability is not None:
        entry["runtime_capabilities"] = {"text_watermark": capability}
    path = write_entry(tmp_path / "runtime-manifest-watermark-fixture.json", entry)
    bundle = load_bundle_manifest(path)
    registry = RuntimeBundleRegistry()
    registry.register_bundle(bundle)
    monkeypatch.setattr(metal_deployment, "default_bundle_registry", registry)

    environment = await dbsession.get(InferenceEnvironment, deployment.environment_id)
    assert environment is not None
    environment.config_json = {"runtime": bundle.bundle_id}
    return bundle.bundle_id


def agent_for(
    dbsession: AsyncSession, echo: int | None = None, *, results: dict[str, dict[str, Any]] | None = None,
) -> SealingFakeNodeControl:
    version = {"watermark_key_version": echo} if echo is not None else {}
    return SealingFakeNodeControl(dbsession, results={
        START: {"pid": 1234, "port": 28100, **version},
        STATUS: {"state": "ready", "port": 28100, **version},
        ROUTE: {"protected": True},
        **(results or {}),
    })


async def published_watermark(dbsession: AsyncSession, deployment: InferenceDeployment) -> dict[str, Any] | None:
    assert deployment.phase == DeploymentPhase.RUNNING.value, deployment.phase_message
    [endpoint] = await EndpointDAO(dbsession).list_for_deployment(deployment.id)
    return endpoint.published_json["watermark"]


async def test_mac_034_without_a_declared_capability_keeps_the_golden_start(
    dbsession: AsyncSession, deployment: InferenceDeployment,
) -> None:
    environment = await dbsession.get(InferenceEnvironment, deployment.environment_id)
    assert environment is not None
    environment.config_json = {"runtime": MAC_034}
    agent = agent_for(dbsession)

    await VllmMetalDeploymentManager().reconcile_deployment(dbsession, deployment, node_control=agent)

    [start] = agent.by_type(START)
    assert start.payload_json["bundle_id"] == MAC_034
    assert "watermark_config" not in start.payload_json
    # Same IDs and payload as the recorded G2 start command.
    assert start.idempotency_key == f"standalone:deployment:{deployment.id}:start:584bd527959adcb0"
    assert await published_watermark(dbsession, deployment) is None


@pytest.mark.parametrize(("results", "phase"), [
    ({STATUS: {"state": "starting"}}, DeploymentPhase.DEGRADED),
    ({ROUTE: {"ok": False, "error": "port refused"}}, DeploymentPhase.FAILED),
])
async def test_mac_clears_an_old_record_when_a_new_start_does_not_confirm_it(
    dbsession: AsyncSession, deployment: InferenceDeployment,
    results: dict[str, dict[str, Any]], phase: DeploymentPhase,
) -> None:
    driver = VllmMetalDeploymentManager()
    await driver.reconcile_deployment(dbsession, deployment, node_control=agent_for(dbsession))
    dao = EndpointDAO(dbsession)
    [endpoint] = await dao.list_for_deployment(deployment.id)
    published = dict(endpoint.published_json, watermark=None)
    await dao.update(endpoint.id, published={**published, "watermark": PUBLISHED_RECORD})
    address, message = endpoint.address, endpoint.status_message

    deployment.generation += 1
    await driver.reconcile_deployment(dbsession, deployment, node_control=agent_for(dbsession, results=results))

    assert deployment.phase == phase.value
    await dbsession.refresh(endpoint)
    assert endpoint.published_json == published
    assert endpoint.address == address
    if phase == DeploymentPhase.FAILED:
        # A deployment that gave up is no longer published.
        assert endpoint.status == EndpointStatus.RETIRED.value
        assert deployment.ready_replicas == 0
    else:
        assert endpoint.status == EndpointStatus.PUBLISHED.value
        assert endpoint.status_message == message


@pytest.mark.usefixtures("mac_catalogue_runtime")
@pytest.mark.parametrize("keys", ["", "2:4242,3:9999"])
async def test_mac_clears_a_confirmed_record_while_an_unconfirmed_replacement_loads(
    dbsession: AsyncSession, deployment: InferenceDeployment, monkeypatch: pytest.MonkeyPatch, keys: str,
) -> None:
    driver = VllmMetalDeploymentManager()
    await driver.reconcile_deployment(dbsession, deployment, node_control=agent_for(dbsession, echo=2))
    assert await published_watermark(dbsession, deployment) == PUBLISHED_RECORD

    monkeypatch.setattr(settings, "provenance_watermark_keys", keys)
    deployment.generation += 1
    replacement = agent_for(dbsession, results={STATUS: {"state": "starting"}})
    await driver.reconcile_deployment(dbsession, deployment, node_control=replacement)

    [start] = replacement.by_type(START)
    if keys:
        assert start.payload_json["watermark_config"]["key_version"] == 3
    else:
        assert "watermark_config" not in start.payload_json
    assert deployment.phase == DeploymentPhase.DEGRADED.value
    [endpoint] = await EndpointDAO(dbsession).list_for_deployment(deployment.id)
    assert endpoint.published_json["watermark"] is None


@pytest.mark.usefixtures("mac_catalogue_runtime")
async def test_mac_keeps_a_confirmed_record_when_the_status_question_is_unanswered(
    dbsession: AsyncSession, deployment: InferenceDeployment,
) -> None:
    driver = VllmMetalDeploymentManager()
    await driver.reconcile_deployment(dbsession, deployment, node_control=agent_for(dbsession, echo=2))
    assert await published_watermark(dbsession, deployment) == PUBLISHED_RECORD

    silent_agent = SealingFakeNodeControl(dbsession, status=NodeCommandStatus.QUEUED.value)
    await driver.reconcile_deployment(dbsession, deployment, node_control=silent_agent)

    assert not silent_agent.by_type(START)
    assert deployment.phase == DeploymentPhase.DEGRADED.value
    assert deployment.observed_status_json["native"]["worker"] is None
    [endpoint] = await EndpointDAO(dbsession).list_for_deployment(deployment.id)
    assert endpoint.published_json["watermark"] == PUBLISHED_RECORD


@pytest.mark.usefixtures("mac_catalogue_runtime")
async def test_mac_keeps_the_key_in_the_sealed_start_on_success_and_failure(
    dbsession: AsyncSession, deployment: InferenceDeployment, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    key_digits = "7123456789012345678"
    monkeypatch.setattr(settings, "provenance_watermark_keys", f"2:{key_digits}")
    caplog.set_level(logging.DEBUG)
    driver = VllmMetalDeploymentManager()
    dao = EndpointDAO(dbsession)
    success = agent_for(dbsession, echo=2)
    failure = agent_for(dbsession, results={START: {"ok": False, "error": "no memory"}})

    for agent in (success, failure):
        await driver.reconcile_deployment(dbsession, deployment, node_control=agent)
        [start] = agent.by_type(START)
        assert start.payload_json["watermark_config"]["key_sealed"]
        if agent is success:
            assert await published_watermark(dbsession, deployment) == PUBLISHED_RECORD
            assert deployment.observed_status_json["native"]["watermark"] == {"generation": 1, "key_version": 2}
        else:
            assert deployment.phase == DeploymentPhase.DEGRADED.value
            assert "no memory" in deployment.phase_message

        [endpoint] = await dao.list_for_deployment(deployment.id)
        assert key_digits not in str(deployment.observed_status_json)
        assert key_digits not in deployment.phase_message
        assert key_digits not in str(endpoint.published_json)
        for command in agent.issued:
            assert key_digits not in str(command.payload_json)
            assert key_digits not in command.idempotency_key
            assert key_digits not in str(NodeControlService.serialize_command(command))
        assert key_digits not in caplog.text
        deployment.generation += 1


@pytest.mark.usefixtures("mac_catalogue_runtime")
@pytest.mark.parametrize(("echo", "expected"), [
    (2, PUBLISHED_RECORD),
    (None, None),
    (3, None),
])
async def test_mac_publishes_record_only_for_the_matching_start_echo(
    dbsession: AsyncSession, deployment: InferenceDeployment, echo: int | None, expected: dict[str, Any] | None,
) -> None:
    agent = agent_for(dbsession, echo)

    await VllmMetalDeploymentManager().reconcile_deployment(dbsession, deployment, node_control=agent)

    [start] = agent.by_type(START)
    config = start.payload_json["watermark_config"]
    assert "key" not in config
    assert config["key_sealed"]
    opened = payload_secrets.for_machine(start.payload_json)
    assert opened is not None
    assert opened["watermark_config"] == {
        "algorithm": "gumbel", "context_width": 4, "enforce": True, "key": 4242, "key_version": 2,
    }
    assert await published_watermark(dbsession, deployment) == expected

    native = deployment.observed_status_json["native"]
    assert native["worker"] == {
        "state": "ready", "port": 28100, **({"watermark_key_version": echo} if echo is not None else {}),
    }


@pytest.mark.usefixtures("mac_catalogue_runtime")
@pytest.mark.parametrize(("echo_in", "expected"), [(START, PUBLISHED_RECORD), (STATUS, None)])
async def test_mac_confirms_the_watermark_from_the_start_result(
    dbsession: AsyncSession, deployment: InferenceDeployment, echo_in: str, expected: dict[str, Any] | None,
) -> None:
    results = {START: {"pid": 1234, "port": 28100}, STATUS: {"state": "ready", "port": 28100}}
    results[echo_in]["watermark_key_version"] = 2
    agent = agent_for(dbsession, results=results)

    await VllmMetalDeploymentManager().reconcile_deployment(dbsession, deployment, node_control=agent)

    [start] = agent.by_type(START)
    assert start.payload_json["watermark_config"]["key_version"] == 2
    assert await published_watermark(dbsession, deployment) == expected


@pytest.mark.usefixtures("mac_catalogue_runtime")
async def test_mac_publishes_the_repository_id_for_a_model_with_a_display_name(
    dbsession: AsyncSession, deployment: InferenceDeployment,
) -> None:
    model = await dbsession.get(LLMModel, deployment.model_id)
    assert model is not None
    model.display_name = "Example chat model"

    await VllmMetalDeploymentManager().reconcile_deployment(dbsession, deployment, node_control=agent_for(dbsession, echo=2))

    record = await published_watermark(dbsession, deployment)
    assert record is not None
    assert record["tokenizer"] == TOKENIZER


@pytest.mark.usefixtures("mac_catalogue_runtime")
async def test_mac_keeps_the_start_key_version_until_the_next_generation(
    dbsession: AsyncSession, deployment: InferenceDeployment, monkeypatch: pytest.MonkeyPatch,
) -> None:
    driver = VllmMetalDeploymentManager()
    agent = agent_for(dbsession, echo=2)
    await driver.reconcile_deployment(dbsession, deployment, node_control=agent)
    [original] = agent.by_type(START)
    original_config = dict(original.payload_json["watermark_config"])
    assert original_config["key_version"] == 2
    await dbsession.flush()
    await dbsession.refresh(deployment)

    monkeypatch.setattr(settings, "provenance_watermark_keys", "2:4242,3:9999")
    await driver.reconcile_deployment(dbsession, deployment, node_control=agent)
    assert [command.id for command in agent.by_type(START)] == [original.id]
    assert original.payload_json["watermark_config"] == original_config

    deployment.generation += 1
    new_agent = agent_for(dbsession, echo=3)
    await driver.reconcile_deployment(dbsession, deployment, node_control=new_agent)
    [replacement] = new_agent.by_type(START)
    assert replacement.id != original.id
    opened = payload_secrets.for_machine(replacement.payload_json)
    assert opened is not None
    assert opened["watermark_config"] == {
        "algorithm": "gumbel", "context_width": 4, "enforce": True, "key": 9999, "key_version": 3,
    }


@pytest.mark.usefixtures("mac_catalogue_runtime")
async def test_mac_restarts_with_the_generations_key_version_after_rotation(
    dbsession: AsyncSession, deployment: InferenceDeployment, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(metal_deployment, "datetime", Clock)
    driver = VllmMetalDeploymentManager()
    initial = agent_for(dbsession, echo=2)
    await driver.reconcile_deployment(dbsession, deployment, node_control=initial)
    [original] = initial.by_type(START)
    assert original.payload_json["watermark_config"]["key_version"] == 2
    assert await published_watermark(dbsession, deployment) == PUBLISHED_RECORD

    monkeypatch.setattr(settings, "provenance_watermark_keys", "2:4242,3:9999")
    failed = agent_for(dbsession, results={STATUS: {"state": "failed", "last_error": "engine exited"}})
    await driver.reconcile_deployment(dbsession, deployment, node_control=failed)
    assert deployment.phase == DeploymentPhase.DEGRADED.value
    assert not failed.by_type(START)

    restarted = agent_for(dbsession, echo=2)
    await driver.reconcile_deployment(dbsession, deployment, node_control=restarted)
    assert not restarted.by_type(START)
    now += timedelta(seconds=31)
    await driver.reconcile_deployment(dbsession, deployment, node_control=restarted)

    [replacement] = restarted.by_type(START)
    assert replacement.id != original.id
    assert replacement.payload_json["generation"] == original.payload_json["generation"]
    assert replacement.payload_json["watermark_config"]["key_version"] == 2


@pytest.mark.usefixtures("mac_catalogue_runtime")
@pytest.mark.parametrize("reason", ["non-chat", "no-keys"])
async def test_mac_omits_watermark_when_a_new_generation_is_ineligible(
    dbsession: AsyncSession, deployment: InferenceDeployment, monkeypatch: pytest.MonkeyPatch, reason: str,
) -> None:
    driver = VllmMetalDeploymentManager()
    agent = agent_for(dbsession, echo=2)
    await driver.reconcile_deployment(dbsession, deployment, node_control=agent)
    [original] = agent.by_type(START)
    assert original.payload_json["watermark_config"]["key_version"] == 2
    assert await published_watermark(dbsession, deployment) is not None

    if reason == "non-chat":
        deployment.spec_json = {**deployment.spec_json, "engine": {"name": "diffusers", "config": {}}}
    else:
        monkeypatch.setattr(settings, "provenance_watermark_keys", "")
    deployment.generation += 1
    new_agent = agent_for(dbsession)
    await driver.reconcile_deployment(dbsession, deployment, node_control=new_agent)

    [replacement] = new_agent.by_type(START)
    assert "watermark_config" not in replacement.payload_json
    assert await published_watermark(dbsession, deployment) is None


@pytest.mark.parametrize("mac_catalogue_runtime", [False, None], indirect=True, ids=["false", "undeclared"])
async def test_mac_start_requires_an_explicit_true_capability(
    dbsession: AsyncSession, deployment: InferenceDeployment, mac_catalogue_runtime: str,
) -> None:
    agent = agent_for(dbsession, echo=2)

    await VllmMetalDeploymentManager().reconcile_deployment(dbsession, deployment, node_control=agent)

    [start] = agent.by_type(START)
    assert start.payload_json["bundle_id"] == mac_catalogue_runtime
    assert "watermark_config" not in start.payload_json
    assert await published_watermark(dbsession, deployment) is None
