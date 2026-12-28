"""The head machine can keep its accelerator out of Ray (``head_runs_models``).

On a cluster whose head is the Fadenstack server's own host, a model on the
head takes the memory the server runs in; on a GPU without memory of its own
(a DGX Spark's) that is the machine's only memory. Switched off, the head
starts with ``--num-gpus 0``: Serve's controller and proxy stay there and the
models run on the other machines.
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import EnvironmentStatus, InferenceEnvironment, InferenceEnvironmentNode
from faden_backend.db.models.node_control import NodeCommandType
from faden_backend.services.inference.contracts import AdmissionRefused
from tests.test_inference_ray import (  # noqa: F401 - fixtures are used by name
    _FakeNodeControl,
    _healthy_probe_result,
    _ray_driver,
    probe_env,
)
from tests.test_inference_resilience import (  # noqa: F401 - fixtures are used by name
    HEAD_IP,
    WORKER_IP,
    _probe,
    _Scripted,
    quick,
)

START = NodeCommandType.START_RAY_HEAD.value
JOIN = NodeCommandType.JOIN_RAY_CLUSTER.value
STOP = NodeCommandType.STOP_RAY.value
LEAVE = NodeCommandType.LEAVE_RAY_CLUSTER.value
LIFECYCLE = (LEAVE, STOP, START, JOIN)


def _came_up(env: InferenceEnvironment, *, head_runs_models: bool | None) -> None:
    """A cluster that came up at its generation, then had a setting changed.

    *head_runs_models* None is a cluster that came up before the setting was
    recorded. The network confirmation the fixture made stays.
    """
    env.status = EnvironmentStatus.READY.value
    env.observed_generation = env.generation
    observed: dict[str, Any] = {
        **(env.observed_status_json or {}),
        "converged_generation": env.generation,
        "cluster": _probe(HEAD_IP, WORKER_IP),
    }
    if head_runs_models is not None:
        observed["head_runs_models"] = head_runs_models
    env.observed_status_json = observed
    env.generation += 1


async def _pass(dbsession: AsyncSession, env: InferenceEnvironment, fake: _FakeNodeControl) -> None:
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)


# ---------------------------------------------------------------------------
# What the head is started with
# ---------------------------------------------------------------------------


async def test_by_default_the_head_offers_its_accelerator(probe_env, dbsession: AsyncSession) -> None:
    _cp, env, _nodes = probe_env
    fake = _FakeNodeControl(result_json=_healthy_probe_result())

    await _pass(dbsession, env, fake)

    assert "num_gpus" not in fake.by_type(START)[0]["payload"]
    assert env.observed_status_json["head_runs_models"] is True


async def test_switched_off_the_head_starts_without_its_accelerator(probe_env, dbsession: AsyncSession) -> None:
    _cp, env, nodes = probe_env
    env.config_json = {"head_runs_models": False}
    fake = _FakeNodeControl(result_json=_healthy_probe_result())

    await _pass(dbsession, env, fake)

    head = fake.by_type(START)[0]
    assert head["node_id"] == nodes[0].id and head["payload"]["num_gpus"] == 0
    # Only the head: the workers keep offering what they have.
    join = fake.by_type(JOIN)[0]
    assert join["node_id"] == nodes[1].id and "num_gpus" not in join["payload"]
    # A first start applies the setting as it is; nothing is stopped first.
    assert fake.by_type(STOP) == [] and fake.by_type(LEAVE) == []
    assert env.observed_status_json["head_runs_models"] is False


# ---------------------------------------------------------------------------
# Switching it on a cluster that is up
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("recorded", [True, None], ids=["recorded", "came-up-before-the-setting"])
async def test_switching_it_off_restarts_the_cluster_from_clean(
    probe_env, dbsession: AsyncSession, quick: None, recorded: bool | None,
) -> None:
    _cp, env, nodes = probe_env
    head, worker = nodes
    _came_up(env, head_runs_models=recorded)
    env.config_json = {"head_runs_models": False}
    fake = _Scripted({NodeCommandType.GET_RAY_STATUS.value: [_probe(HEAD_IP, WORKER_IP)]})

    await _pass(dbsession, env, fake)

    # Ray reads a machine's resources only when it starts, and the agent's
    # start is a no-op on a running head: stop everything, then start clean.
    assert [t for t in fake.types if t in LIFECYCLE] == [LEAVE, STOP, START, JOIN]
    assert fake.by_type(LEAVE)[0]["node_id"] == worker.id
    assert fake.by_type(STOP)[0]["node_id"] == head.id
    assert fake.by_type(START)[0]["payload"]["num_gpus"] == 0
    assert env.status == EnvironmentStatus.READY
    assert env.observed_status_json["converged_generation"] == env.generation
    assert env.observed_status_json["head_runs_models"] is False


async def test_switching_it_back_on_restarts_the_head_with_its_accelerator(
    probe_env, dbsession: AsyncSession, quick: None,
) -> None:
    _cp, env, _nodes = probe_env
    _came_up(env, head_runs_models=False)
    env.config_json = {"head_runs_models": True}
    fake = _Scripted({NodeCommandType.GET_RAY_STATUS.value: [_probe(HEAD_IP, WORKER_IP)]})

    await _pass(dbsession, env, fake)

    assert [t for t in fake.types if t in LIFECYCLE] == [LEAVE, STOP, START, JOIN]
    assert "num_gpus" not in fake.by_type(START)[0]["payload"]
    assert env.observed_status_json["head_runs_models"] is True


async def test_another_setting_change_does_not_restart_over_it(
    probe_env, dbsession: AsyncSession, quick: None,
) -> None:
    _cp, env, _nodes = probe_env
    _came_up(env, head_runs_models=False)
    env.config_json = {"head_runs_models": False, "object_store_memory": 2_000_000_000}
    fake = _Scripted({NodeCommandType.GET_RAY_STATUS.value: [_probe(HEAD_IP, WORKER_IP)]})

    await _pass(dbsession, env, fake)

    assert fake.by_type(STOP) == [] and fake.by_type(LEAVE) == []
    assert fake.by_type(START)[0]["payload"]["num_gpus"] == 0


# ---------------------------------------------------------------------------
# Where it can be switched off
# ---------------------------------------------------------------------------


async def test_it_is_refused_off_on_a_cluster_of_one_machine(probe_env, dbsession: AsyncSession) -> None:
    _cp, env, nodes = probe_env
    await dbsession.execute(
        delete(InferenceEnvironmentNode).where(
            InferenceEnvironmentNode.environment_id == env.id, InferenceEnvironmentNode.node_id == nodes[1].id,
        )
    )

    with pytest.raises(AdmissionRefused, match="two or more machines"):
        await _ray_driver().environment_manager.prepare_config(dbsession, env, {"head_runs_models": False})


async def test_it_is_refused_off_on_a_new_cluster(dbsession: AsyncSession) -> None:
    # A new cluster has no machines yet: its members join after it is made.
    with pytest.raises(AdmissionRefused, match="two or more machines"):
        await _ray_driver().environment_manager.prepare_config(dbsession, None, {"head_runs_models": False})


async def test_it_can_be_switched_off_with_two_machines(probe_env, dbsession: AsyncSession) -> None:
    _cp, env, _nodes = probe_env

    config = await _ray_driver().environment_manager.prepare_config(dbsession, env, {"head_runs_models": False})

    assert config == {"head_runs_models": False}


async def test_a_cluster_that_has_it_off_keeps_saving_after_losing_a_machine(
    probe_env, dbsession: AsyncSession,
) -> None:
    _cp, env, nodes = probe_env
    env.config_json = {"head_runs_models": False}
    await dbsession.execute(
        delete(InferenceEnvironmentNode).where(
            InferenceEnvironmentNode.environment_id == env.id, InferenceEnvironmentNode.node_id == nodes[1].id,
        )
    )

    config = await _ray_driver().environment_manager.prepare_config(
        dbsession, env, {"head_runs_models": False, "object_store_memory": 2_000_000_000},
    )

    assert config["head_runs_models"] is False


# ---------------------------------------------------------------------------
# A copy pinned to the head
# ---------------------------------------------------------------------------


def _pinned(machine: str) -> dict[str, Any]:
    return {"resources": {"replica": {"machine": machine}}}


async def test_a_copy_pinned_to_the_head_is_refused_while_it_runs_no_models(
    probe_env, dbsession: AsyncSession,
) -> None:
    _cp, env, nodes = probe_env
    env.config_json = {"head_runs_models": False}
    admit = _ray_driver().deployment_manager.admit

    # By any name the pin accepts: agent name, host or id.
    for name in (nodes[0].agent_id, nodes[0].host, str(nodes[0].id)):
        with pytest.raises(AdmissionRefused, match="head machine runs no models"):
            await admit(dbsession, env, _pinned(name))
    await admit(dbsession, env, _pinned(nodes[1].agent_id))
    await admit(dbsession, env, {"resources": {"replica": {}}})


async def test_a_copy_pinned_to_the_head_is_accepted_while_it_runs_models(
    probe_env, dbsession: AsyncSession,
) -> None:
    _cp, env, nodes = probe_env

    await _ray_driver().deployment_manager.admit(dbsession, env, _pinned(nodes[0].agent_id))
