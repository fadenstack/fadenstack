"""A machine's cap: how much of its accelerator memory a cluster's models may take together.

On the DGX Spark the models share the machine's only memory with everything
else on it, the Fadenstack server included when it is the server's host. The
cap is refused past on a first save, a share change, a scale-up and a start;
a step down always passes.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import InferenceDeployment, InferenceEnvironment
from faden_backend.services.inference.contracts import AdmissionRefused
from faden_backend.services.inference.drivers.ray import machine_caps
from faden_backend.services.inference.service import ConflictError, DeploymentService
from faden_backend.settings import settings
from tests.test_inference_ray import (  # noqa: F401 - fixtures are used by name
    _deployment_spec,
    _ray_driver,
    deployment_env,
    probe_env,
)


def _spec(share: float, copies: int = 1, *, machine: str | None = None) -> dict[str, Any]:
    spec = _deployment_spec(replicas=copies)
    spec["resources"]["replica"]["gpus"] = share
    if machine is not None:
        spec["resources"]["replica"]["machine"] = machine
    return spec


async def _add(
    dbsession: AsyncSession, like: InferenceDeployment, spec: dict[str, Any], *, desired_state: str = "active",
) -> InferenceDeployment:
    row = InferenceDeployment(
        environment_id=like.environment_id,
        model_id=like.model_id,
        name=f"dep-{uuid.uuid4().hex[:12]}",
        spec_json=spec,
        desired_state=desired_state,
    )
    dbsession.add(row)
    await dbsession.flush()
    return row


@pytest.fixture()
def reserve(monkeypatch: pytest.MonkeyPatch):
    """Set the share ``faden tune`` keeps for models on the server's host."""

    def set_reserve(value: float) -> None:
        monkeypatch.setattr(settings, "model_reserve_pct", value)

    return set_reserve


async def _one_box(dbsession: AsyncSession, deployment_env, **config: Any):  # noqa: ANN001, ANN202
    """The fixture's one-machine cluster, its deployment at a 0.45 share, *config* added."""
    dep, node = deployment_env
    env = await dbsession.get(InferenceEnvironment, dep.environment_id)
    env.config_json = {**(env.config_json or {}), **config}
    dep.spec_json = _spec(0.45)
    await dbsession.flush()
    return env, dep, node


# ---------------------------------------------------------------------------
# What a copy takes
# ---------------------------------------------------------------------------


def test_a_copy_takes_its_share_or_less_when_the_engine_asks_for_less() -> None:
    assert machine_caps.copy_load(_spec(0.45)) == pytest.approx(0.45)
    lower = _spec(0.45)
    lower["engine"]["config"]["gpu_memory_utilization"] = 0.3
    assert machine_caps.copy_load(lower) == pytest.approx(0.3)


def test_a_copy_with_whole_accelerators_takes_the_engines_share_of_each() -> None:
    whole = _deployment_spec()
    assert machine_caps.copy_load(whole) == pytest.approx(0.80)  # the compiler's default
    whole["resources"]["replica"]["gpus"] = 2.0
    whole["engine"]["config"]["gpu_memory_utilization"] = 0.5
    assert machine_caps.copy_load(whole) == pytest.approx(1.0)


def test_copies_count_at_most_and_none_while_stopped() -> None:
    assert machine_caps.copy_count(_spec(0.1, 3), "active") == 3
    autoscaled = _spec(0.1)
    autoscaled["scale"] = {"autoscale": {"min_replicas": 1, "max_replicas": 4}}
    assert machine_caps.copy_count(autoscaled, "active") == 4
    assert machine_caps.copy_count(_spec(0.1, 3), "stopped") == 0


# ---------------------------------------------------------------------------
# A new deployment on the server's host
# ---------------------------------------------------------------------------


async def test_a_cluster_without_caps_is_not_checked(deployment_env, dbsession: AsyncSession) -> None:
    env, _dep, _node = await _one_box(dbsession, deployment_env)

    await _ray_driver().deployment_manager.admit(dbsession, env, _spec(0.45, 4))


async def test_the_server_host_takes_its_cap_from_tunes_reserve(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.7)
    env, _dep, node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))
    admit = _ray_driver().deployment_manager.admit

    await admit(dbsession, env, _spec(0.10))  # 0.45 + 0.10 = 55 %
    with pytest.raises(AdmissionRefused) as refused:
        await admit(dbsession, env, _spec(0.30))  # 0.45 + 0.30 = 75 %

    message = str(refused.value)
    assert node.agent_id in message
    assert "70 %" in message and "faden tune" in message
    assert "already take 45 %" in message and "would take 30 %" in message


async def test_a_later_tune_holds_without_saving_the_cluster_again(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))
    admit = _ray_driver().deployment_manager.admit

    reserve(0.7)
    with pytest.raises(AdmissionRefused):
        await admit(dbsession, env, _spec(0.30))
    reserve(0.8)
    await admit(dbsession, env, _spec(0.30))


async def test_without_a_stored_reserve_the_server_host_is_not_capped(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.0)
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))

    await _ray_driver().deployment_manager.admit(dbsession, env, _spec(0.50))


async def test_an_operators_cap_wins_over_the_reserve(deployment_env, dbsession: AsyncSession, reserve) -> None:
    reserve(0.7)
    host = str(node_id(deployment_env))
    env, _dep, _node = await _one_box(
        dbsession, deployment_env, server_host_machine=host, machine_caps={host: 0.5},
    )

    with pytest.raises(AdmissionRefused, match="50 %.*the cap set for it on this cluster"):
        await _ray_driver().deployment_manager.admit(dbsession, env, _spec(0.10))


def node_id(deployment_env) -> uuid.UUID:  # noqa: ANN001
    return deployment_env[1].id


# ---------------------------------------------------------------------------
# Changes: a share, a scale-up, a start
# ---------------------------------------------------------------------------


async def test_a_share_change_past_the_cap_is_refused(deployment_env, dbsession: AsyncSession) -> None:
    host = str(node_id(deployment_env))
    _env, dep, node = await _one_box(dbsession, deployment_env, machine_caps={host: 0.7})
    await _add(dbsession, dep, _spec(0.20))
    service = DeploymentService(dbsession)

    with pytest.raises(ConflictError, match=f"{node.agent_id} lets this cluster's models take 70 %"):
        await service.update(dep.id, spec=_spec(0.55))  # 0.20 + 0.55 = 75 %
    await service.update(dep.id, spec=_spec(0.50))  # 70 %, at the cap

    assert dep.spec_json["resources"]["replica"]["gpus"] == 0.50


async def test_a_scale_up_past_the_cap_is_refused(deployment_env, dbsession: AsyncSession) -> None:
    host = str(node_id(deployment_env))
    _env, dep, _node = await _one_box(dbsession, deployment_env, machine_caps={host: 0.7})
    dep.spec_json = _spec(0.30)
    service = DeploymentService(dbsession)

    with pytest.raises(ConflictError, match="would take 90 %"):
        await service.update(dep.id, spec=_spec(0.30, 3))
    await service.update(dep.id, spec=_spec(0.30, 2))


async def test_a_start_is_refused_when_the_others_took_the_room(deployment_env, dbsession: AsyncSession) -> None:
    host = str(node_id(deployment_env))
    _env, dep, _node = await _one_box(dbsession, deployment_env, machine_caps={host: 0.7})
    dep.desired_state = "stopped"
    await _add(dbsession, dep, _spec(0.40))
    service = DeploymentService(dbsession)

    with pytest.raises(ConflictError, match="already take 40 %"):
        await service.update(dep.id, desired_state="active")


async def test_a_step_down_passes_on_a_machine_over_its_cap(deployment_env, dbsession: AsyncSession) -> None:
    host = str(node_id(deployment_env))
    _env, dep, _node = await _one_box(dbsession, deployment_env, machine_caps={host: 0.3})

    # 0.45 is over the cap set after it was saved; less of it is still allowed.
    await DeploymentService(dbsession).update(dep.id, spec=_spec(0.40))
    await DeploymentService(dbsession).update(dep.id, desired_state="stopped")


# ---------------------------------------------------------------------------
# Several machines
# ---------------------------------------------------------------------------


async def test_copies_ray_places_freely_are_not_counted_against_one_machine(
    probe_env, dbsession: AsyncSession,
) -> None:
    _cp, env, nodes = probe_env
    env.config_json = {"machine_caps": {str(nodes[0].id): 0.3}}
    admit = _ray_driver().deployment_manager.admit

    await admit(dbsession, env, _spec(0.45))
    with pytest.raises(AdmissionRefused, match=nodes[0].agent_id):
        await admit(dbsession, env, _spec(0.45, machine=nodes[0].agent_id))


async def test_with_the_head_out_of_ray_the_other_machine_carries_every_copy(
    probe_env, dbsession: AsyncSession,
) -> None:
    _cp, env, nodes = probe_env
    env.config_json = {"head_runs_models": False, "machine_caps": {str(nodes[1].id): 0.5}}

    with pytest.raises(AdmissionRefused, match=nodes[1].agent_id):
        await _ray_driver().deployment_manager.admit(dbsession, env, _spec(0.60))


# ---------------------------------------------------------------------------
# The settings themselves
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "refusal"),
    [
        ({"machine_caps": {"HEAD": 1.5}}, "at most 1"),
        ({"machine_caps": {"HEAD": 0}}, "above 0"),
        ({"machine_caps": {"HEAD": "70 %"}}, "share"),
        ({"machine_caps": {str(uuid.UUID(int=7)): 0.7}}, "not a machine of this cluster"),
        ({"server_host_machine": str(uuid.UUID(int=7))}, "not a machine of this cluster"),
    ],
)
async def test_caps_must_be_shares_of_the_clusters_machines(
    probe_env, dbsession: AsyncSession, config: dict[str, Any], refusal: str,
) -> None:
    _cp, env, nodes = probe_env
    config = {
        k: ({str(nodes[0].id) if n == "HEAD" else n: s for n, s in v.items()} if isinstance(v, dict) else v)
        for k, v in config.items()
    }

    with pytest.raises(AdmissionRefused, match=refusal):
        await _ray_driver().environment_manager.prepare_config(dbsession, env, config)


async def test_a_cap_and_the_server_host_can_be_set_on_the_clusters_machines(
    probe_env, dbsession: AsyncSession,
) -> None:
    _cp, env, nodes = probe_env
    config = {"machine_caps": {str(nodes[1].id): 0.6}, "server_host_machine": str(nodes[0].id)}

    assert await _ray_driver().environment_manager.prepare_config(dbsession, env, config) == config
