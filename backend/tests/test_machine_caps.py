"""The server's host's cap: how much of its accelerator memory a cluster's models may take together.

On the DGX Spark the models share the machine's only memory with everything
else on it, the Fadenstack server included when it is the server's host. Only
that machine is capped, by the share ``faden tune`` keeps for models there.
The cap is refused past on a first save, a share change, a scale-up and a
start; a step down always passes. Other machines are not checked.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import InferenceDeployment, InferenceEnvironment
from faden_backend.services.inference.contracts import AdmissionRefused
from faden_backend.services.inference.drivers.ray import machine_caps
from faden_backend.services.inference.drivers.ray.compiler import compile_deployment
from faden_backend.services.inference.drivers.ray.schemas import RayEnvironmentConfig
from faden_backend.services.inference.service import ConflictError, DeploymentService
from faden_backend.services.marketplace.hardware import cluster_hardware
from faden_backend.services.nodes.this_host import MARK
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


async def test_the_machine_that_joined_as_the_servers_own_is_capped_without_a_pick(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    """A fresh one-box install.

    faden deploy --local-node joined the machine with a token made for the server's own host.
    """
    reserve(0.7)
    env, _dep, node = await _one_box(dbsession, deployment_env)
    node.labels_json = {**(node.labels_json or {}), MARK: True}
    await dbsession.flush()
    admit = _ray_driver().deployment_manager.admit

    await admit(dbsession, env, _spec(0.10))  # 0.45 + 0.10 = 55 %
    with pytest.raises(AdmissionRefused, match=r"70 %.*faden tune"):
        await admit(dbsession, env, _spec(0.30))  # 0.45 + 0.30 = 75 %
    spec = _whole()
    await admit(dbsession, env, spec)
    assert _asked(spec) == pytest.approx(0.25)  # the room left beside the server, with no step in the console
    assert "server_host_machine" not in (env.config_json or {})  # read on each check, never stored


async def test_an_empty_pick_turns_the_automatic_pick_off(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    """The operator unticked the machine that joined as the server's own, and saved: no machine is checked."""
    reserve(0.7)
    env, _dep, node = await _one_box(dbsession, deployment_env)
    node.labels_json = {**(node.labels_json or {}), MARK: True}
    await dbsession.flush()
    driver = _ray_driver()

    saved = await driver.environment_manager.prepare_config(dbsession, env, {"server_host_machine": ""})
    assert saved == {"server_host_machine": ""}
    env.config_json = {**(env.config_json or {}), **saved}
    await dbsession.flush()
    await driver.deployment_manager.admit(dbsession, env, _spec(0.50))  # 0.45 + 0.50 = 95 %: not checked
    spec = _whole()
    await driver.deployment_manager.admit(dbsession, env, spec)
    assert _asked(spec) is None  # no room left to give: the compiler's default holds
    assert machine_caps.server_machine([node], RayEnvironmentConfig(server_host_machine="")) is None


@pytest.mark.parametrize(("mark", "capped"), [(True, True), ("true", False), (1, False)])
async def test_only_the_mark_the_server_writes_picks_the_machine(
    deployment_env, dbsession: AsyncSession, reserve, mark: Any, capped: bool,
) -> None:
    reserve(0.7)
    env, _dep, node = await _one_box(dbsession, deployment_env)
    node.labels_json = {**(node.labels_json or {}), MARK: mark}
    await dbsession.flush()
    admitted = _ray_driver().deployment_manager.admit(dbsession, env, _spec(0.50))  # 0.45 + 0.50 = 95 %

    if capped:
        with pytest.raises(AdmissionRefused, match="70 %"):
            await admitted
    else:
        await admitted


async def test_an_operators_pick_wins_over_the_mark(probe_env, dbsession: AsyncSession) -> None:
    _cp, _env, nodes = probe_env
    nodes[0].labels_json = {**(nodes[0].labels_json or {}), MARK: True}
    picked = RayEnvironmentConfig(server_host_machine=str(nodes[1].id))

    assert machine_caps.server_machine(nodes, RayEnvironmentConfig()) is nodes[0]
    assert machine_caps.server_machine(nodes, picked) is nodes[1]
    assert machine_caps.with_server_machine(picked, nodes) is picked
    found = machine_caps.with_server_machine(RayEnvironmentConfig(), nodes)
    assert found.server_host_machine == str(nodes[0].id)


async def test_no_machine_is_picked_when_none_or_two_carry_the_mark(
    probe_env, dbsession: AsyncSession,
) -> None:
    _cp, _env, nodes = probe_env
    unpicked = RayEnvironmentConfig()

    assert machine_caps.server_machine(nodes, unpicked) is None
    for node in nodes:
        node.labels_json = {**(node.labels_json or {}), MARK: True}
    assert machine_caps.server_machine(nodes, unpicked) is None
    assert machine_caps.with_server_machine(unpicked, nodes) is unpicked


async def test_a_stored_cap_for_a_machine_is_not_applied(deployment_env, dbsession: AsyncSession, reserve) -> None:
    reserve(0.7)
    host = str(node_id(deployment_env))
    env, _dep, _node = await _one_box(
        dbsession, deployment_env, server_host_machine=host, machine_caps={host: 0.5},
    )

    await _ray_driver().deployment_manager.admit(dbsession, env, _spec(0.10))  # 55 %: only tune's 70 % counts


def node_id(deployment_env) -> uuid.UUID:  # noqa: ANN001
    return deployment_env[1].id


# ---------------------------------------------------------------------------
# Changes: a share, a scale-up, a start
# ---------------------------------------------------------------------------


async def test_a_share_change_past_the_cap_is_refused(deployment_env, dbsession: AsyncSession, reserve) -> None:
    reserve(0.7)
    host = str(node_id(deployment_env))
    _env, dep, node = await _one_box(dbsession, deployment_env, server_host_machine=host)
    await _add(dbsession, dep, _spec(0.20))
    service = DeploymentService(dbsession)

    with pytest.raises(ConflictError, match=f"{node.agent_id} lets this cluster's models take 70 %"):
        await service.update(dep.id, spec=_spec(0.55))  # 0.20 + 0.55 = 75 %
    await service.update(dep.id, spec=_spec(0.50))  # 70 %, at the cap

    assert dep.spec_json["resources"]["replica"]["gpus"] == 0.50


async def test_a_scale_up_past_the_cap_is_refused(deployment_env, dbsession: AsyncSession, reserve) -> None:
    reserve(0.7)
    host = str(node_id(deployment_env))
    _env, dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=host)
    dep.spec_json = _spec(0.30)
    service = DeploymentService(dbsession)

    with pytest.raises(ConflictError, match="would take 90 %"):
        await service.update(dep.id, spec=_spec(0.30, 3))
    await service.update(dep.id, spec=_spec(0.30, 2))


async def test_a_start_is_refused_when_the_others_took_the_room(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.7)
    host = str(node_id(deployment_env))
    _env, dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=host)
    dep.desired_state = "stopped"
    await _add(dbsession, dep, _spec(0.40))
    service = DeploymentService(dbsession)

    with pytest.raises(ConflictError, match="already take 40 %"):
        await service.update(dep.id, desired_state="active")


async def test_a_step_down_passes_on_a_machine_over_its_cap(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.3)
    host = str(node_id(deployment_env))
    _env, dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=host)

    # 0.45 is over a cap lowered by faden tune after it was saved; less of it is still allowed.
    await DeploymentService(dbsession).update(dep.id, spec=_spec(0.40))
    await DeploymentService(dbsession).update(dep.id, desired_state="stopped")


# ---------------------------------------------------------------------------
# Several machines
# ---------------------------------------------------------------------------


async def test_copies_ray_places_freely_are_not_counted_against_one_machine(
    probe_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.3)
    _cp, env, nodes = probe_env
    env.config_json = {"server_host_machine": str(nodes[0].id)}
    admit = _ray_driver().deployment_manager.admit

    await admit(dbsession, env, _spec(0.45))
    with pytest.raises(AdmissionRefused, match=nodes[0].agent_id):
        await admit(dbsession, env, _spec(0.45, machine=nodes[0].agent_id))


async def test_with_the_head_out_of_ray_the_other_machine_carries_every_copy(
    probe_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.5)
    _cp, env, nodes = probe_env
    env.config_json = {"head_runs_models": False, "server_host_machine": str(nodes[1].id)}

    with pytest.raises(AdmissionRefused, match=nodes[1].agent_id):
        await _ray_driver().deployment_manager.admit(dbsession, env, _spec(0.60))


async def test_machines_other_than_the_servers_host_are_not_checked(
    probe_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.3)
    _cp, env, nodes = probe_env
    # A cap stored for the other machine by an earlier build no longer counts.
    env.config_json = {"server_host_machine": str(nodes[0].id), "machine_caps": {str(nodes[1].id): 0.3}}
    spec = _whole()
    spec["resources"]["replica"]["machine"] = nodes[1].agent_id

    await _ray_driver().deployment_manager.admit(dbsession, env, _spec(0.95, machine=nodes[1].agent_id))
    await _ray_driver().deployment_manager.admit(dbsession, env, spec)
    assert _asked(spec) is None  # the compiler's default stays on a machine without a cap
    assert _gpus(spec) == 1.0


# ---------------------------------------------------------------------------
# The settings themselves
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "refusal"),
    [
        ({"machine_caps": {"HEAD": 0.7}}, "machine_caps is not available"),
        ({"machine_caps": "70 %"}, "machine_caps is not available"),
        ({"server_host_machine": str(uuid.UUID(int=7))}, "not a machine of this cluster"),
    ],
)
async def test_only_the_servers_host_can_be_set_and_only_to_a_machine_of_the_cluster(
    probe_env, dbsession: AsyncSession, config: dict[str, Any], refusal: str,
) -> None:
    _cp, env, nodes = probe_env
    config = {
        k: ({str(nodes[0].id) if n == "HEAD" else n: s for n, s in v.items()} if isinstance(v, dict) else v)
        for k, v in config.items()
    }

    with pytest.raises(AdmissionRefused, match=refusal):
        await _ray_driver().environment_manager.prepare_config(dbsession, env, config)


async def test_the_server_host_can_be_set_on_the_clusters_machines(probe_env, dbsession: AsyncSession) -> None:
    _cp, env, nodes = probe_env
    config = {"server_host_machine": str(nodes[0].id)}

    assert await _ray_driver().environment_manager.prepare_config(dbsession, env, config) == config


async def test_a_cap_the_cluster_already_holds_does_not_block_other_settings(
    probe_env, dbsession: AsyncSession,
) -> None:
    _cp, env, nodes = probe_env
    env.config_json = {"machine_caps": {str(nodes[1].id): 0.6}}
    config = {"machine_caps": {str(nodes[1].id): 0.6}, "server_host_machine": str(nodes[0].id)}

    assert await _ray_driver().environment_manager.prepare_config(dbsession, env, config) == config


# ---------------------------------------------------------------------------
# A new deployment that asks for no share gets the room that is left
# ---------------------------------------------------------------------------


def _whole(copies: int = 1, **engine: Any) -> dict[str, Any]:
    spec = _deployment_spec(replicas=copies)  # one whole accelerator per copy, no share asked for
    spec["engine"]["config"].update(engine)
    return spec


def _asked(spec: dict[str, Any]) -> Any:
    return spec["engine"]["config"].get("gpu_memory_utilization")


def _gpus(spec: dict[str, Any]) -> Any:
    """What each copy asks Ray for: accelerators, or a share of one."""
    return spec["resources"]["replica"].get("gpus")


async def test_the_server_host_gives_a_new_model_the_room_it_has_left(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.7)
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))
    spec = _whole()

    await _ray_driver().deployment_manager.admit(dbsession, env, spec)  # 0.80 would be refused

    assert _asked(spec) == 0.25  # 0.70 less the 0.45 the other model takes
    assert _gpus(spec) == 0.25  # a whole accelerator never fits where the other model holds 0.45 of it


async def test_the_default_is_never_more_than_the_compilers(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(1.0)
    host = str(node_id(deployment_env))
    env, dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=host)
    dep.desired_state = "stopped"
    spec = _whole()

    await _ray_driver().deployment_manager.admit(dbsession, env, spec)

    assert _asked(spec) == 0.80
    assert _gpus(spec) == 0.80


async def test_copies_share_the_room_rounded_down(deployment_env, dbsession: AsyncSession, reserve) -> None:
    reserve(0.7)
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))
    spec = _whole(copies=2)

    await _ray_driver().deployment_manager.admit(dbsession, env, spec)

    assert _asked(spec) == 0.12  # 0.25 for two copies
    assert _gpus(spec) == 0.12


async def test_an_explicit_share_is_kept_and_checked(deployment_env, dbsession: AsyncSession, reserve) -> None:
    reserve(0.7)
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))
    spec = _whole(gpu_memory_utilization=0.5)

    with pytest.raises(AdmissionRefused, match="would take 50 %"):
        await _ray_driver().deployment_manager.admit(dbsession, env, spec)
    assert _asked(spec) == 0.5
    assert _gpus(spec) == 1.0


async def test_with_too_little_room_nothing_is_filled_in_and_the_check_refuses(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.5)
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))
    spec = _whole()

    with pytest.raises(AdmissionRefused, match="would take 80 %"):
        await _ray_driver().deployment_manager.admit(dbsession, env, spec)  # 0.05 left: under 0.10
    assert _asked(spec) is None
    assert _gpus(spec) == 1.0


async def test_without_a_cap_or_with_a_shared_accelerator_nothing_is_filled_in(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.9)
    host = str(node_id(deployment_env))
    env, _dep, _node = await _one_box(dbsession, deployment_env)
    spec = _whole()
    await _ray_driver().deployment_manager.admit(dbsession, env, spec)
    assert _asked(spec) is None
    assert _gpus(spec) == 1.0

    env.config_json = {**(env.config_json or {}), "server_host_machine": host}
    shared = _spec(0.2)
    await _ray_driver().deployment_manager.admit(dbsession, env, shared)
    assert "gpu_memory_utilization" not in shared["engine"]["config"]
    assert _gpus(shared) == 0.2


async def test_the_saved_deployment_carries_the_filled_in_share(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.7)
    env, dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))

    created = await DeploymentService(dbsession).create(
        environment_id=env.id, model_id=dep.model_id, name=f"dep-{uuid.uuid4().hex[:12]}", spec=_whole(),
    )

    assert created.spec_json["engine"]["config"]["gpu_memory_utilization"] == 0.25


async def test_a_copy_of_several_accelerators_keeps_asking_for_whole_ones(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.7)
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))
    spec = _whole()
    spec["topology"] = {"tensor_parallel_size": 2}
    spec["resources"]["replica"]["gpus"] = 2.0

    await _ray_driver().deployment_manager.admit(dbsession, env, spec)

    assert _asked(spec) == 0.12  # 0.25 over two accelerators
    assert _gpus(spec) == 2.0


async def test_a_copy_given_the_room_compiles_to_that_share_of_one_accelerator(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.7)
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))
    spec = _whole()
    await _ray_driver().deployment_manager.admit(dbsession, env, spec)

    doc = compile_deployment(spec_data=spec, model_display_name="Qwen/Qwen2.5-0.5B", model_source="remote")

    llm = doc["llm_configs"][0]
    assert llm["placement_group_config"]["bundle_per_worker"] == {"GPU": 0.25}  # not {"GPU": 1}
    assert llm["engine_kwargs"]["gpu_memory_utilization"] == 0.25


async def test_the_form_reads_the_room_the_server_host_has_left(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.7)
    host = str(node_id(deployment_env))
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=host)

    room = await machine_caps.room_beside_server(dbsession, env)

    assert room == {"machine": host, "room": pytest.approx(0.25), "default_share": 0.80, "min_share": 0.10}
    listed = [c for c in await cluster_hardware(dbsession) if c.environment_id == str(env.id)]
    assert listed[0].to_dict()["beside_server"] == room


async def test_the_form_reads_no_room_without_a_cap_or_a_pick(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    host = str(node_id(deployment_env))
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=host)
    reserve(0)
    assert await machine_caps.room_beside_server(dbsession, env) is None  # faden tune keeps no share

    reserve(0.7)
    env.config_json = {**(env.config_json or {}), "server_host_machine": ""}
    assert await machine_caps.room_beside_server(dbsession, env) is None  # the operator unticked it


async def test_the_form_reads_no_room_where_ray_picks_the_machine(
    probe_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.7)
    _cp, env, nodes = probe_env
    env.config_json = {"server_host_machine": str(nodes[0].id)}  # two machines run models

    assert await machine_caps.room_beside_server(dbsession, env) is None


async def test_the_form_reads_no_less_than_no_room(deployment_env, dbsession: AsyncSession, reserve) -> None:
    reserve(0.3)
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))

    room = await machine_caps.room_beside_server(dbsession, env)

    assert room is not None and room["room"] == 0.0  # the other model already takes 0.45 of 0.30


async def test_a_spec_the_room_cannot_be_read_from_does_not_hide_the_cluster(
    deployment_env, dbsession: AsyncSession, reserve,
) -> None:
    reserve(0.7)
    env, dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))
    dep.spec_json = {**dep.spec_json, "scale": {"replicas": "many"}}  # an old or odd stored value
    await dbsession.flush()

    listed = [c for c in await cluster_hardware(dbsession) if c.environment_id == str(env.id)]

    assert len(listed) == 1
    assert listed[0].beside_server is None


async def test_a_failed_database_read_for_the_room_leaves_the_session_usable(
    deployment_env, dbsession: AsyncSession, reserve, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import text  # noqa: PLC0415

    reserve(0.7)
    env, _dep, _node = await _one_box(dbsession, deployment_env, server_host_machine=str(node_id(deployment_env)))

    async def failing(session: AsyncSession, environment: InferenceEnvironment) -> None:
        await session.execute(text("SELECT * FROM no_such_table_for_the_room"))

    monkeypatch.setattr(machine_caps, "room_beside_server", failing)

    listed = [c for c in await cluster_hardware(dbsession) if c.environment_id == str(env.id)]

    assert listed[0].beside_server is None
    assert (await dbsession.execute(text("SELECT 1"))).scalar() == 1  # not "current transaction is aborted"
