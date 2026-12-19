"""HTTP behaviour at the inference driver seam."""

import uuid

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, Response
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import InferenceDeployment, InferenceEnvironment, InferenceEnvironmentNode
from faden_backend.db.models.node_control import InfraNode
from faden_backend.services.inference import wakeup
from faden_backend.services.inference.registry import registry
from faden_backend.services.inference.service import EnvironmentService
from tests.test_inference_api import (
    authed_fapp,  # noqa: F401
    good_spec,
    make_control_plane,
    make_environment,
    make_model,
    make_node,
    superuser,  # noqa: F401
)
from tests.test_native_bundles import MAC
from tests.test_ray_tls_default import GB10

pytestmark = pytest.mark.anyio()
API = "/api/inference"


async def test_mac_readiness_names_driver(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    plane = await client.post(f"{API}/control-planes", json={"name": "mac-cp", "driver": "vllm-metal"})
    assert plane.status_code == 201, plane.text
    env = await client.post(f"{API}/environments", json={"control_plane_id": plane.json()["id"], "name": "mac"})
    assert env.status_code == 201, env.text
    env_id = env.json()["id"]
    node = InfraNode(agent_id="mac-platform", host="192.0.2.1", status="healthy",
                     capabilities_json={"os": "Darwin", "machine": "riscv64"})
    dbsession.add(node)
    await dbsession.flush()
    dbsession.add(InferenceEnvironmentNode(environment_id=uuid.UUID(env_id), node_id=node.id, role="head"))
    await dbsession.flush()

    plan = await client.post(f"{API}/environments/{env_id}/plan", params={"validate": "false"})
    assert plan.status_code == 200, plan.text
    assert plan.json()["runtime"]["node_results"][str(node.id)] == (
        "No certified Mac (vLLM Metal) runtime bundle for this platform (riscv64)"
    )


class ConfigManager:
    async def prepare_config(self, session, current, config):
        if current is None:
            return {"prepared_for": "create", **(config or {})}
        return {"prepared_for": current.name, **config}


class ConfigDriver:
    key = "config-contract"
    label = "Config contract"
    environment_manager = ConfigManager()


class NoConfigHookDriver:
    key = "config-pass-through"
    label = "Config pass-through"
    environment_manager = object()


@pytest.mark.parametrize(
    ("driver", "expected_create", "expected_update"),
    [
        (NoConfigHookDriver, {"setting": "first"}, {"setting": "second"}),
        (
            ConfigDriver,
            {"prepared_for": "create", "setting": "first"},
            {"prepared_for": "config-env", "setting": "second"},
        ),
    ],
)
async def test_environment_config(
    authed_fapp: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
    driver: type, expected_create: dict, expected_update: dict,
) -> None:
    monkeypatch.setattr(registry, "_drivers", registry._drivers.copy())
    registry.register(driver.key, driver)
    plane = await client.post(f"{API}/control-planes", json={"name": "config-cp", "driver": driver.key})
    assert plane.status_code == 201, plane.text
    env = await client.post(
        f"{API}/environments",
        json={"control_plane_id": plane.json()["id"], "name": "config-env", "config": {"setting": "first"}},
    )
    assert env.status_code == 201, env.text
    assert env.json()["config"] == expected_create

    url = f"{API}/environments/{env.json()['id']}"
    updated = await client.patch(url, json={"config": {"setting": "second"}})
    assert updated.status_code == 200, updated.text
    assert updated.json()["config"] == expected_update
    stored = await client.get(url)
    assert stored.status_code == 200, stored.text
    assert stored.json()["config"] == expected_update


async def test_standalone_requires_a_registered_entry_point(
    authed_fapp: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(registry._drivers, "vllm-metal")
    response = await client.post(f"{API}/environments/standalone", json={"node_id": str(uuid.uuid4())})
    assert response.status_code == 501, response.text
    assert response.json() == {"detail": "No registered driver sets up an environment on a single machine."}


async def test_deployment_spec_is_validated_before_admission(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    plane = await make_control_plane(client, driver="vllm-metal")
    env = await make_environment(client, plane["id"])
    model = await make_model(dbsession)
    response = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model),
            "name": "invalid-spec",
            "spec": good_spec(api_version="inference.fadenstack.com/v999"),
        },
    )
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": "invalid deployment spec: unsupported or missing api_version: 'inference.fadenstack.com/v999'",
    }


async def test_unregistered_environment_keeps_ray_tls_member_check(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    plane = await make_control_plane(client, driver="vllm")
    env = await client.post(
        f"{API}/environments",
        json={"control_plane_id": plane["id"], "name": "unregistered-tls", "config": {"ray_tls": True}},
    )
    assert env.status_code == 201, env.text
    node = InfraNode(agent_id="legacy-agent", host="192.0.2.2", status="healthy", capabilities_json={})
    dbsession.add(node)
    await dbsession.flush()

    response = await client.post(
        f"{API}/environments/{env.json()['id']}/nodes",
        json={"node_id": str(node.id), "role": "head"},
    )
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": "Ray TLS needs agent 0.1.18 or later on every machine of the cluster; update 192.0.2.2 "
                  "(re-run the install line), or switch Ray TLS off for this cluster.",
    }


@pytest.mark.parametrize(
    ("providers_registered", "detail"),
    [
        (True, "Only a deployment on a Test driver or Mac (vLLM Metal) environment can be force-deleted."),
        (False, "Only a deployment on a standalone environment can be force-deleted."),
    ],
)
async def test_force_delete_lists_capable_drivers_in_key_order(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    providers_registered: bool, detail: str,
) -> None:
    if providers_registered:
        mac_driver = registry.get("vllm-metal")
        assert mac_driver is not None
        other_driver = type("OtherDriver", (mac_driver,), {"label": "Test driver", "entry_points": {}})
        monkeypatch.setattr(registry, "_drivers", registry._drivers.copy())
        registry.register("a-force-test", other_driver)
    else:
        monkeypatch.delitem(registry._drivers, "vllm-metal")

    plane = await make_control_plane(client)
    env = await make_environment(client, plane["id"])
    model = await make_model(dbsession)
    deployment = await client.post(
        f"{API}/deployments",
        json={
            "environment_id": env["id"],
            "model_id": str(model),
            "name": "force-delete",
            "spec": good_spec(),
        },
    )
    assert deployment.status_code == 201, deployment.text
    response = await client.delete(f"{API}/deployments/{deployment.json()['id']}", params={"force": "true"})
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": detail}


async def _deploy(
    client: AsyncClient, dbsession: AsyncSession, environment_id: str, name: str, **spec: object,
) -> Response:
    """Ask for a deployment of a new model, whatever the answer."""
    return await client.post(
        f"{API}/deployments",
        json={
            "environment_id": environment_id,
            "model_id": str(await make_model(dbsession)),
            "name": name,
            "spec": good_spec(**spec),
        },
    )


@pytest.mark.parametrize(
    "managers", [{}, {"environment_manager": None, "deployment_manager": None}], ids=["absent", "none"],
)
async def test_a_driver_without_managers_accepts_and_cannot_force_a_delete(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
    managers: dict,
) -> None:
    driver = type("NoManagersDriver", (), {"key": "no-managers", "label": "No managers", **managers})
    monkeypatch.setattr(registry, "_drivers", registry._drivers.copy())
    registry.register("no-managers", driver)
    plane = await make_control_plane(client, driver="no-managers")
    env = await make_environment(client, plane["id"])
    assert env["config"] == {"ray_tls": False}, "stored as sent"
    member = await client.post(
        f"{API}/environments/{env['id']}/nodes", json={"node_id": str(await make_node(dbsession)), "role": "head"},
    )
    assert member.status_code == 201, member.text
    created = await _deploy(client, dbsession, env["id"], "plain")
    assert created.status_code == 201, created.text

    response = await client.delete(f"{API}/deployments/{created.json()['id']}", params={"force": "true"})
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": "Only a deployment on a Mac (vLLM Metal) environment can be force-deleted.",
    }


async def test_an_update_without_a_config_does_not_ask_the_driver(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "_drivers", registry._drivers.copy())
    registry.register(ConfigDriver.key, ConfigDriver)
    plane = await make_control_plane(client, driver=ConfigDriver.key)
    env = await make_environment(client, plane["id"])

    response = await client.patch(f"{API}/environments/{env['id']}", json={"description": "only this"})
    assert response.status_code == 200, response.text
    assert response.json()["config"] == {"prepared_for": "create", "ray_tls": False}
    cleared = await EnvironmentService(dbsession).update(uuid.UUID(env["id"]), config=None)
    assert cleared.config_json is None


async def test_a_ray_update_is_checked_against_the_cluster_and_stored_as_sent(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    """A host the cluster already has stays allowed, a member's address is allowed, and no default is added."""
    plane = await make_control_plane(client)
    env = InferenceEnvironment(
        control_plane_id=uuid.UUID(plane["id"]), name="older", config_json={"serve_http_host": "203.0.113.9"},
    )
    node = InfraNode(agent_id="member", host="192.0.2.21", status="healthy", capabilities_json={})
    dbsession.add_all([env, node])
    await dbsession.flush()
    dbsession.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head"))
    await dbsession.flush()

    config = {"serve_http_host": "203.0.113.9", "dashboard_host": "192.0.2.21"}
    response = await client.patch(f"{API}/environments/{env.id}", json={"config": config})
    assert response.status_code == 200, response.text
    assert response.json()["config"] == config


async def test_the_ray_tls_check_is_about_the_machine_that_joins(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    plane = await make_control_plane(client)
    head = InfraNode(agent_id="current", host="192.0.2.31", status="healthy", capabilities_json=dict(GB10))
    joining = InfraNode(agent_id="old", host="192.0.2.32", status="healthy", capabilities_json={**GB10, "ray_tls": 1})
    dbsession.add_all([head, joining])
    await dbsession.flush()
    env = InferenceEnvironment(
        control_plane_id=uuid.UUID(plane["id"]), name="tls", head_node_id=head.id, config_json={"ray_tls": True},
    )
    dbsession.add(env)
    await dbsession.flush()

    url = f"{API}/environments/{env.id}/nodes"
    first = await client.post(url, json={"node_id": str(head.id), "role": "head"})
    assert first.status_code == 201, first.text
    second = await client.post(url, json={"node_id": str(joining.id), "role": "worker"})
    assert second.status_code == 409, second.text
    assert second.json() == {
        "detail": "Ray TLS needs agent 0.1.18 or later on every machine of the cluster; update 192.0.2.32 "
                  "(re-run the install line), or switch Ray TLS off for this cluster.",
    }


async def test_a_stored_config_that_cannot_be_read_is_an_error_not_a_refusal(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    """Only a driver's own refusal is a 409 with its text; any other error stays one."""
    plane = await make_control_plane(client)
    env = await client.post(
        f"{API}/environments",
        json={"control_plane_id": plane["id"], "name": "unreadable", "config": {"head_port": "not a port"}},
    )
    assert env.status_code == 201, env.text
    with pytest.raises(ValidationError):
        await client.post(
            f"{API}/environments/{env.json()['id']}/nodes",
            json={"node_id": str(await make_node(dbsession)), "role": "head"},
        )


async def test_a_mac_names_the_first_thing_that_stands_in_the_way(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    plane = await make_control_plane(client, driver="vllm-metal")
    env = await make_environment(client, plane["id"])
    mac = InfraNode(agent_id="studio", host="192.0.2.41", status="healthy",
                    capabilities_json={**MAC, "metal": {"unified_memory_bytes": 64 * 2**30}})
    dbsession.add(mac)
    await dbsession.flush()
    joined = await client.post(f"{API}/environments/{env['id']}/nodes", json={"node_id": str(mac.id), "role": "head"})
    assert joined.status_code == 201, joined.text

    # A flag is refused only because the engine settings name it too.
    both = await _deploy(
        client, dbsession, env["id"], "both", engine={"name": "vllm", "config": {"max_num_seqs": 4}},
        extensions={"vllm-metal": {"extra_args": ["--max-num-seqs", "9"]}},
    )
    assert both.status_code == 409, both.text
    assert both.json()["detail"] == (
        "studio cannot run this: extra_args: --max-num-seqs is set from the memory plan and the Mac allowlist; "
        "change it in the engine settings instead."
    )

    serving = await _deploy(client, dbsession, env["id"], "serving")
    assert serving.status_code == 201, serving.text
    too_big = await _deploy(
        client, dbsession, env["id"], "too-big", engine={"name": "vllm", "config": {"gpu_memory_utilization": 0.95}},
    )
    assert too_big.status_code == 409, too_big.text
    assert too_big.json()["detail"].startswith("The model asks for "), "the memory comes before the model it serves"

    forced = await client.delete(f"{API}/deployments/{serving.json()['id']}", params={"force": "true"})
    assert forced.status_code == 409, forced.text
    assert forced.json() == {
        "detail": "Delete it first; force only finishes a delete its machine has not answered.",
    }


async def test_a_mac_in_a_cluster_hears_of_the_cluster_before_its_agent(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    plane = await make_control_plane(client)
    env = await make_environment(client, plane["id"], name="pair")
    mac = InfraNode(agent_id="old-mac", host="192.0.2.42", status="healthy",
                    capabilities_json={**MAC, "native_runtime": 0})
    dbsession.add(mac)
    await dbsession.flush()
    dbsession.add(InferenceEnvironmentNode(environment_id=uuid.UUID(env["id"]), node_id=mac.id, role="head"))
    await dbsession.flush()

    response = await client.post(f"{API}/environments/standalone", json={"node_id": str(mac.id)})
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": "This machine is already a member of pair. Remove it from there first: "
                  "a Mac serves either on its own or in a cluster, not both.",
    }


async def test_a_mac_does_not_join_a_control_plane_that_is_switched_off(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    off = await client.post(f"{API}/control-planes", json={"name": "off", "driver": "vllm-metal", "enabled": False})
    assert off.status_code == 201, off.text
    mac = InfraNode(agent_id="new-mac", host="192.0.2.43", status="healthy", capabilities_json=dict(MAC))
    dbsession.add(mac)
    await dbsession.flush()

    created = await client.post(f"{API}/environments/standalone", json={"node_id": str(mac.id)})
    assert created.status_code == 201, created.text
    plane = await client.get(f"{API}/control-planes/{created.json()['control_plane_id']}")
    assert plane.json()["id"] != off.json()["id"]
    assert (plane.json()["name"], plane.json()["enabled"]) == ("standalone", True)


async def test_an_accepted_force_delete_is_queued_and_wakes_the_reconciler(
    authed_fapp: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    plane = await make_control_plane(client, driver="vllm-metal")
    env = await make_environment(client, plane["id"])
    mac = InfraNode(agent_id="gone", host="192.0.2.44", status="healthy", capabilities_json=dict(MAC))
    dbsession.add(mac)
    await dbsession.flush()
    joined = await client.post(f"{API}/environments/{env['id']}/nodes", json={"node_id": str(mac.id), "role": "head"})
    assert joined.status_code == 201, joined.text
    created = await _deploy(client, dbsession, env["id"], "stuck")
    assert created.status_code == 201, created.text
    url = f"{API}/deployments/{created.json()['id']}"
    assert (await client.delete(url)).status_code == 204

    # The reconciler has seen the delete, and nothing is left to wake it.
    deployment = await dbsession.get(InferenceDeployment, uuid.UUID(created.json()["id"]))
    assert deployment is not None
    deployment.observed_generation = deployment.generation
    mac.status = "offline"
    await dbsession.commit()
    await wakeup.wait_for_work(0.05)

    assert (await client.delete(url, params={"force": "true"})).status_code == 204
    await dbsession.commit()
    assert await wakeup.wait_for_work(1) is True
    assert deployment.observed_generation < deployment.generation
