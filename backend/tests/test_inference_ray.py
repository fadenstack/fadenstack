"""Phase 2 (managed Ray environment lifecycle) backend tests.

Covers the real Phase 2 seams that ``test_inference_core.py`` only stubbed:

* cluster-status -> environment-status mapping and conditions;
* encrypted cluster-token store/retrieve round-trip against Postgres;
* ``EnvironmentDAO.list_pending_observation`` generation-lag predicate;
* the Ray driver ``GET_RAY_STATUS`` probe via a fake node control service;
* the 8-step environment reconcile loop (head start / worker join / probe /
  capability snapshot / observed-state persistence) and its teardown path;
* the ``GET /api/admin/system/nodes/secrets/{credential_ref}`` delivery
  endpoint (bearer node-credential authn + control-plane membership scoping);
* the reconciler seam dispatching a ``driver="ray"`` control plane to the
  real driver probe instead of the Phase 1 no-op.

All node-side I/O is faked; the only real infrastructure is the Postgres
test database from ``conftest.py``.  ``RayDriver`` is deliberately *not*
imported at module level: importing ``drivers.ray.driver`` registers the
"ray" key in the global driver registry, which would collide with
``test_inference_core``'s same-key re-registration test in a combined run.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import EnvironmentDAO
from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.inference import (
    EnvironmentStatus,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
    InferenceEnvironmentNode,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.db.models.node_control import (
    InfraNode,
    InfraNodeCommand,
    NodeCommandStatus,
    NodeCommandType,
)
from faden_backend.services.inference.drivers.ray.schemas import RayClusterStatus
from faden_backend.services.inference.drivers.ray.secrets import (
    control_plane_id_from_credential_ref,
    generate_cluster_token,
    retrieve_cluster_token,
    store_cluster_token,
)
from faden_backend.services.inference.drivers.ray.status import (
    build_environment_conditions,
    map_cluster_to_environment_status,
)
from faden_backend.services.inference.reconciliation import ReconciliationContext
from faden_backend.services.nodes.auth import hash_with_pepper
from faden_backend.settings import settings
from faden_backend.web.api.admin.system.views import router as system_router
from tests.platform_fixtures import DGX_SPARK_PLATFORM


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _cluster(
    *,
    alive: bool = True,
    num_nodes: int = 1,
    version: str = "2.58.0",
    total_gpus: float = 2.0,
    cluster_address: str = "10.0.0.1:6379",
) -> RayClusterStatus:
    return RayClusterStatus(
        alive=alive,
        version=version,
        num_nodes=num_nodes,
        nodes=[
            {"node_ip": f"10.0.0.{i + 1}", "state": "ALIVE", "is_head": i == 0}
            for i in range(num_nodes)
        ],
        total_gpus=total_gpus,
        available_gpus=total_gpus,
        cluster_address=cluster_address,
    )


def _command_row(
    command_id: uuid.UUID,
    status: str,
    result_json: dict[str, Any] | None = None,
    command_type: str = NodeCommandType.GET_RAY_STATUS.value,
) -> InfraNodeCommand:
    return InfraNodeCommand(
        id=command_id,
        node_id=uuid.uuid4(),
        command_type=command_type,
        status=status,  # type: ignore[arg-type]
        idempotency_key="test",
        result_json=result_json,
    )


def _services_stub() -> dict[str, Any]:
    return {
        "control_planes": SimpleNamespace(reconcile=AsyncMock()),
        "environments": SimpleNamespace(reconcile=AsyncMock()),
        "deployments": SimpleNamespace(reconcile=AsyncMock()),
    }


def _cp_namespace(cp_id: uuid.UUID) -> Any:
    """A control-plane row double; the driver probe only reads ``id``."""
    return SimpleNamespace(id=cp_id, driver="ray")


def _ray_driver():
    from faden_backend.services.inference.drivers.ray.driver import RayDriver

    return RayDriver()


def _healthy_probe_result() -> dict[str, Any]:
    return {
        "alive": True,
        "version": "2.58.0",
        "num_nodes": 2,
        "nodes": [],
        "total_gpus": 2.0,
        "available_gpus": 2.0,
        "cluster_address": "10.0.0.1:6379",
    }


class _FakeNodeControl:
    """Minimal NodeControlService double with a scriptable command lifecycle.

    ``results`` maps command type -> result_json; the single ``result_json``
    argument is the default (used by GET_RAY_STATUS and any type not in
    ``results``).  Per-type scriptable results let a test assert the additive
    GET_RAY_SERVE_STATUS command independently of the cluster probe.
    """

    def __init__(
        self,
        *,
        result_json: dict[str, Any] | None,
        status: str = NodeCommandStatus.SUCCEEDED.value,
        results: dict[str, dict[str, Any] | None] | None = None,
    ) -> None:
        self._result_json = result_json
        self._status = status
        self._results = dict(results or {})
        self.issued: list[dict[str, Any]] = []
        self._rows: dict[uuid.UUID, InfraNodeCommand] = {}

    def _result_for(self, command_type: str) -> dict[str, Any] | None:
        base = self._result_json
        if command_type in self._results:
            return self._results[command_type]
        if command_type == NodeCommandType.ENSURE_RUNTIME_IMAGE.value:
            # Every node resolves to a runtime bundle now -- the image step is
            # no longer conditional on someone having pinned one -- so the
            # default answer is an agent that has the image. A test about the
            # image itself overrides this through ``results``.
            return {"verified": True}
        return base

    async def issue_command(self, **kwargs: Any) -> Any:
        self.issued.append(kwargs)
        row = _command_row(
            uuid.uuid4(),
            self._status,
            self._result_for(kwargs["command_type"])
            if self._status == NodeCommandStatus.SUCCEEDED.value
            else None,
            command_type=kwargs["command_type"],
        )
        if row.id is not None:
            self._rows[row.id] = row
        return row

    async def get_command(self, *, command_id: uuid.UUID) -> InfraNodeCommand:
        if command_id in self._rows:
            return self._rows[command_id]
        # Command we haven't seen (shouldn't happen) — answer as the default.
        return _command_row(command_id, self._status, self._result_json)

    def by_type(self, command_type: str) -> list[dict[str, Any]]:
        return [c for c in self.issued if c["command_type"] == command_type]


# ---------------------------------------------------------------------------
# Status mapping
# ---------------------------------------------------------------------------


def test_map_cluster_not_alive_is_failed() -> None:
    assert map_cluster_to_environment_status(_cluster(alive=False)) is EnvironmentStatus.FAILED


def test_map_cluster_alive_no_nodes_is_preparing() -> None:
    assert map_cluster_to_environment_status(_cluster(num_nodes=0)) is EnvironmentStatus.PREPARING


def test_map_cluster_healthy_is_ready() -> None:
    assert map_cluster_to_environment_status(_cluster(num_nodes=2)) is EnvironmentStatus.READY


def test_map_cluster_dead_worker_is_degraded() -> None:
    """A dead record degrades only when it means an expected member is missing."""
    status = RayClusterStatus(
        alive=True,
        num_nodes=2,
        nodes=[
            {"node_ip": "10.100.0.1", "state": "ALIVE", "is_head": True},
            {"node_ip": "10.100.0.2", "state": "DEAD", "is_head": False},
        ],
    )
    assert status.alive_nodes == 1
    assert map_cluster_to_environment_status(status, 2) is EnvironmentStatus.DEGRADED


def test_stale_dead_record_does_not_degrade_a_complete_cluster() -> None:
    """Ray never drops dead node records, so they cannot gate health.

    After a worker restart the GCS holds the old DEAD record *and* the new
    ALIVE one (verified live on Ray 2.58: a restart-and-rejoin leaves three
    records for two nodes).  Treating any dead record as a degradation pinned
    the environment to DEGRADED until the head's GCS was restarted - and since
    the deployment driver gates on READY, that blocked every deployment after
    the first restart.
    """
    status = RayClusterStatus(
        alive=True,
        # Raw count includes the retained dead record.
        num_nodes=3,
        nodes=[
            {"node_ip": "10.100.0.1", "state": "ALIVE", "alive": True, "is_head": True},
            {"node_ip": "10.100.0.2", "state": "ALIVE", "alive": True, "is_head": False},
            {"node_ip": "10.100.0.2", "state": "DEAD", "alive": False, "is_head": False},
        ],
    )
    assert status.alive_nodes == 2
    assert map_cluster_to_environment_status(status, 2) is EnvironmentStatus.READY

    # ... and the membership condition counts live records, not history.
    by_type = {
        c["type"]: c for c in build_environment_conditions(status, expected_nodes=2)
    }
    assert by_type["WorkersJoined"]["status"] == "True"


def test_workers_joined_is_false_while_a_dead_record_inflates_the_raw_count() -> None:
    """The raw count must not report "all joined" while a member is missing."""
    status = RayClusterStatus(
        alive=True,
        num_nodes=2,
        nodes=[
            {"node_ip": "10.100.0.1", "state": "ALIVE", "alive": True, "is_head": True},
            {"node_ip": "10.100.0.2", "state": "DEAD", "alive": False, "is_head": False},
        ],
    )
    by_type = {
        c["type"]: c for c in build_environment_conditions(status, expected_nodes=2)
    }
    assert by_type["WorkersJoined"]["status"] == "False"
    assert "Only 1 of 2" in by_type["WorkersJoined"]["message"]


def test_conditions_head_and_workers() -> None:
    conditions = build_environment_conditions(_cluster(num_nodes=2), expected_nodes=2)
    by_type = {c["type"]: c for c in conditions}
    assert by_type["HeadActive"]["status"] == "True"
    assert by_type["WorkersJoined"]["status"] == "True"


def test_conditions_partial_workers() -> None:
    # Head + one of three expected nodes: workers condition is "False".
    conditions = build_environment_conditions(_cluster(num_nodes=2), expected_nodes=3)
    by_type = {c["type"]: c for c in conditions}
    assert by_type["HeadActive"]["status"] == "True"
    assert by_type["WorkersJoined"]["status"] == "False"
    # 1 of 2 expected nodes (F31): workers condition is False, not omitted.
    conditions_1_of_2 = build_environment_conditions(_cluster(num_nodes=1), expected_nodes=2)
    by_type_1_of_2 = {c["type"]: c for c in conditions_1_of_2}
    assert by_type_1_of_2["HeadActive"]["status"] == "True"
    assert by_type_1_of_2["WorkersJoined"]["status"] == "False"
    assert by_type_1_of_2["WorkersJoined"]["reason"] == "PartialWorkersJoined"

    # 1 of 3 expected nodes: workers condition is also False.
    conditions_1_of_3 = build_environment_conditions(_cluster(num_nodes=1), expected_nodes=3)
    by_type_1_of_3 = {c["type"]: c for c in conditions_1_of_3}
    assert by_type_1_of_3["WorkersJoined"]["status"] == "False"
    # Legacy results (no serve/metrics tiers reported) carry no tier
    # conditions: health mapping stays stable for older agents.
    by_type_legacy = {c["type"]: c for c in conditions}
    assert "ServeReady" not in by_type_legacy
    assert "MetricsDiscovery" not in by_type_legacy


def _rich_cluster(serve_available: bool = True, metrics_enabled: bool = True) -> RayClusterStatus:
    """An enriched (new-agent) probe result: flat tier + serve + metrics."""
    c = _cluster(num_nodes=2)
    c.total_cpus = 40.0
    c.head_address = "10.0.0.1:6379"
    c.capabilities = {"cluster_sdk": True, "serve": serve_available, "state": False, "metrics": metrics_enabled}
    c.serve = {"available": serve_available, "active": serve_available, "detail": None, "apps": {}}
    c.metrics = {"enabled": metrics_enabled, "targets": []}
    return c


def test_conditions_include_serve_and_metrics_tiers() -> None:
    cond = {c["type"]: c for c in build_environment_conditions(_rich_cluster(), expected_nodes=2)}
    assert cond["ServeReady"]["status"] == "True"
    assert cond["MetricsDiscovery"]["status"] == "True"


def test_conditions_serve_unavailable_is_false() -> None:
    cond = {c["type"]: c for c in build_environment_conditions(_rich_cluster(serve_available=False, metrics_enabled=False), expected_nodes=2)}
    assert cond["ServeReady"]["status"] == "False"
    assert cond["ServeReady"]["reason"] == "ServeNotObserved"
    assert cond["MetricsDiscovery"]["status"] == "False"


def test_conditions_tiers_never_reported_when_dead() -> None:
    dead = _rich_cluster()
    dead.alive = False
    cond = {c["type"] for c in build_environment_conditions(dead, expected_nodes=2)}
    assert "ServeReady" not in cond
    assert "MetricsDiscovery" not in cond
    assert "HeadActive" in cond


# ---------------------------------------------------------------------------
# Enriched GET_RAY_STATUS result parsing (Tier A flat + additive tiers)
# ---------------------------------------------------------------------------


def test_parse_cluster_status_enriched_fields() -> None:
    from faden_backend.services.inference.drivers.ray.client import (
        _parse_cluster_status,
        _parse_serve_status,
    )

    enriched = _rich_cluster().model_dump()
    parsed = _parse_cluster_status(enriched)
    assert parsed.total_cpus == 40.0
    assert parsed.head_address == "10.0.0.1:6379"
    assert parsed.capabilities["cluster_sdk"] is True
    assert parsed.serve is not None and parsed.serve_available is True
    assert parsed.metrics is not None and parsed.metrics_enabled is True
    # Legacy mapping inputs are unchanged by the enrichment.
    assert map_cluster_to_environment_status(parsed) is EnvironmentStatus.READY

    serve = _parse_serve_status({"alive": True, "serve": {"available": True, "apps": {"a": {}}} | {"detail": None}})
    assert serve.alive is True and serve.available is True and "a" in serve.apps


def test_parse_cluster_status_legacy_result_still_parses() -> None:
    from faden_backend.services.inference.drivers.ray.client import _parse_cluster_status

    legacy = _healthy_probe_result()  # flat fields only, no tiers
    parsed = _parse_cluster_status(legacy)
    assert parsed.total_cpus == 0.0
    assert parsed.head_address is None
    assert parsed.capabilities == {}
    assert parsed.serve is None and parsed.serve_available is False
    assert parsed.metrics is None and parsed.metrics_enabled is False
    # Legacy result must not generate tier conditions.
    types = {c["type"] for c in build_environment_conditions(parsed, expected_nodes=2)}
    assert types <= {"HeadActive", "WorkersJoined"}


# ---------------------------------------------------------------------------
# Secrets: encrypted round-trip against Postgres
# ---------------------------------------------------------------------------


async def test_secret_store_retrieve_round_trip(dbsession: AsyncSession) -> None:
    cp_id = uuid.uuid4()
    token = generate_cluster_token()
    ref = await store_cluster_token(dbsession, cp_id, token)
    assert ref == f"cp-{cp_id}"
    assert "mock-encrypted" not in ref  # real ciphertext, no mock values

    got = await retrieve_cluster_token(dbsession, ref)
    assert got == token

    # Unknown refs (or garbage) resolve to None, never raise.
    assert await retrieve_cluster_token(dbsession, "cp-00000000-0000-0000-0000-000000000000") is None
    assert await retrieve_cluster_token(dbsession, "not-a-ref") is None
    assert await retrieve_cluster_token(dbsession, None) is None


def test_secret_ref_inversion() -> None:
    cp_id = uuid.uuid4()
    assert control_plane_id_from_credential_ref(f"cp-{cp_id}") == cp_id
    assert control_plane_id_from_credential_ref("zz-123") is None
    assert control_plane_id_from_credential_ref(None) is None


# ---------------------------------------------------------------------------
# Pending-observation predicate
# ---------------------------------------------------------------------------


async def _seed_environment(
    session: AsyncSession,
    *,
    generation: int = 1,
    observed_generation: int = 0,
    status: str | None = None,
) -> InferenceEnvironment:
    cp = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:12]}", driver="noop")
    session.add(cp)
    await session.flush()
    if status is None:
        status = (
            EnvironmentStatus.READY.value
            if observed_generation >= generation
            else EnvironmentStatus.PENDING.value
        )
    env = InferenceEnvironment(
        control_plane_id=cp.id,
        name=f"env-{uuid.uuid4().hex[:12]}",
        generation=generation,
        observed_generation=observed_generation,
        status=status,
    )
    session.add(env)
    await session.flush()
    return env


async def test_pending_observation_only_lags(dbsession: AsyncSession) -> None:
    pending_env = await _seed_environment(dbsession, generation=1, observed_generation=0)
    observed_env = await _seed_environment(dbsession, generation=2, observed_generation=2)
    failed_env = await _seed_environment(
        dbsession, generation=2, observed_generation=2, status=EnvironmentStatus.FAILED.value
    )
    assert pending_env.id != observed_env.id

    pending = await EnvironmentDAO(dbsession).list_pending_observation()
    ids = {e.id for e in pending}
    assert pending_env.id in ids
    # A non-deleted, fully observed environment must NOT be pending (bug B10).
    assert observed_env.id not in ids
    # A failed environment with desired_state=running must be retried (F05).
    assert failed_env.id in ids


# ---------------------------------------------------------------------------
# Ray driver probe via a fake node control service
# ---------------------------------------------------------------------------


@pytest.fixture()
async def probe_env(
    dbsession: AsyncSession,
) -> tuple[InferenceControlPlane, InferenceEnvironment, list[InfraNode]]:
    """A real Ray control plane + environment with head/worker nodes bound."""
    cp = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:12]}", driver="ray")
    dbsession.add(cp)
    await dbsession.flush()

    nodes = [
        InfraNode(
            agent_id=f"ray-head-{uuid.uuid4().hex[:8]}", host="10.0.0.1", status="healthy",
            capabilities_json=dict(DGX_SPARK_PLATFORM),
        ),
        InfraNode(
            agent_id=f"ray-worker-{uuid.uuid4().hex[:8]}", host="10.0.0.2", status="healthy",
            capabilities_json=dict(DGX_SPARK_PLATFORM),
        ),
    ]
    dbsession.add_all(nodes)
    await dbsession.flush()

    env = InferenceEnvironment(
        control_plane_id=cp.id,
        name=f"env-{uuid.uuid4().hex[:12]}",
        head_node_id=nodes[0].id,
        # Its network confirmed, as applying a plan does: a cluster that never
        # started waits for that before it starts.
        observed_status_json={
            "resolved_fabric": {
                "node_bindings": {str(n.id): {"node_id": str(n.id), "ip": n.host} for n in nodes},
            },
        },
    )
    dbsession.add(env)
    await dbsession.flush()  # env.id must exist before membership rows reference it
    dbsession.add(InferenceEnvironmentNode(environment_id=env.id, node_id=nodes[0].id, role="head"))
    dbsession.add(InferenceEnvironmentNode(environment_id=env.id, node_id=nodes[1].id, role="worker"))
    await dbsession.flush()
    return cp, env, nodes


async def test_driver_probe_without_context_is_honest_noop(probe_env) -> None:
    cp, _env, _nodes = probe_env
    report = await _ray_driver().probe(cp)
    assert report["reconciled"] is False
    assert report["probed"] is False
    assert "reason" in report


async def test_driver_probe_dispatches_get_ray_status(probe_env, dbsession: AsyncSession) -> None:
    cp, _env, nodes = probe_env
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={NodeCommandType.GET_RAY_SERVE_STATUS.value: {"alive": True, "serve": {"available": True, "apps": {}}}},
    )
    report = await _ray_driver().probe(cp, session=dbsession, node_control=fake)

    assert report["reconciled"] is True
    assert report["probed"] is True
    assert report["alive"] is True
    assert report["num_nodes"] == 2
    assert report["cluster_address"] == "10.0.0.1:6379"
    # The enriched cluster tier is carried through verbatim.
    assert report["cluster"]["num_nodes"] == 2
    # One cluster probe + one additive Serve probe, both at the head.
    status_cmds = fake.by_type(NodeCommandType.GET_RAY_STATUS.value)
    assert len(status_cmds) == 1
    issued = status_cmds[0]
    assert issued["node_id"] == nodes[0].id
    assert not (issued["payload"] or {}).get("token")
    # The Serve tier is best-effort and reported under the "serve" key.
    serve = fake.by_type(NodeCommandType.GET_RAY_SERVE_STATUS.value)
    assert len(serve) == 1 and serve[0]["node_id"] == nodes[0].id
    assert report["serve"]["alive"] is True
    assert report["serve"]["available"] is True


async def test_driver_probe_serve_failure_never_fails_report(probe_env, dbsession: AsyncSession) -> None:
    """A failed GET_RAY_SERVE_STATUS must not fail the probe report."""
    cp, _env, _nodes = probe_env

    class _ServeFailingControl(_FakeNodeControl):
        """Succeeds the cluster probe, terminally fails the Serve probe."""

        def __init__(self, **kw: Any) -> None:
            super().__init__(**kw)
            self._serve_ids: set[uuid.UUID] = set()

        async def issue_command(self, **kwargs: Any) -> Any:
            row = await super().issue_command(**kwargs)
            if kwargs["command_type"] == NodeCommandType.GET_RAY_SERVE_STATUS.value:
                self._serve_ids.add(row.id)
            return row

        async def get_command(self, *, command_id: uuid.UUID) -> InfraNodeCommand:
            if command_id in self._serve_ids:
                return _command_row(
                    command_id, NodeCommandStatus.FAILED.value, None,
                    command_type=NodeCommandType.GET_RAY_SERVE_STATUS.value,
                )
            return await super().get_command(command_id=command_id)

    fake = _ServeFailingControl(
        result_json=_healthy_probe_result(),
        results={NodeCommandType.GET_RAY_SERVE_STATUS.value: {"alive": True, "serve": {"available": True, "apps": {}}}},
    )
    report = await _ray_driver().probe(cp, session=dbsession, node_control=fake)
    assert report["reconciled"] is True
    assert report["probed"] is True
    assert report["alive"] is True  # cluster health is unaffected
    assert report["serve"]["alive"] is False
    assert report["serve"]["available"] is False


async def test_driver_probe_failed_command_reports_not_alive(probe_env, dbsession: AsyncSession) -> None:
    cp, _env, _nodes = probe_env
    fake = _FakeNodeControl(result_json=None, status=NodeCommandStatus.FAILED.value)
    report = await _ray_driver().probe(cp, session=dbsession, node_control=fake)
    # A terminal failure is a real probe, reporting not alive — never a
    # fabricated healthy status.
    assert report["probed"] is True
    assert report["alive"] is False


# ---------------------------------------------------------------------------
# Environment 8-step reconcile loop (fake node control, real manager)
# ---------------------------------------------------------------------------


async def test_environment_loop_runs_all_steps(probe_env, dbsession: AsyncSession) -> None:
    _cp, env, nodes = probe_env
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)

    # Step 2: ensure the Ray runtime on every member (head + worker).
    ensures = fake.by_type(NodeCommandType.ENSURE_RAY_RUNTIME.value)
    assert {c["node_id"] for c in ensures} == {nodes[0].id, nodes[1].id}

    # Step 3/4: head start carries a credential_ref (opaque, no raw token).
    heads = fake.by_type(NodeCommandType.START_RAY_HEAD.value)
    assert len(heads) == 1 and heads[0]["node_id"] == nodes[0].id
    assert heads[0]["payload"]["credential_ref"].startswith("cp-")
    assert heads[0]["payload"]["version"] == "2.58.0"

    # Step 5: the worker joins the *real* head address resolved from the
    # InfraNode host — never the 127.0.0.1 mock.
    joins = fake.by_type(NodeCommandType.JOIN_RAY_CLUSTER.value)
    assert len(joins) == 1 and joins[0]["node_id"] == nodes[1].id
    assert joins[0]["payload"]["head_address"] == "10.0.0.1:6379"
    assert joins[0]["payload"]["credential_ref"].startswith("cp-")

    # Step 7: capability snapshot persisted onto the environment.
    assert env.capabilities_json.get("driver") == "ray"
    # Step 8: observed state persisted at the current generation.
    assert env.status is EnvironmentStatus.READY
    assert env.observed_generation == env.generation
    assert env.observed_status_json["observation"]["reconciled"] is True
    assert env.observed_status_json["cluster"]["num_nodes"] == 2


async def test_no_ray_process_reports_its_usage(probe_env, dbsession: AsyncSession) -> None:
    """Ray's usage reports are off on the head and the workers, and a cluster's own settings cannot switch them on.

    ``ray start`` gets the setting on every machine, also on one without a runtime container. The dashboard, a child
    of the head's ``ray start``, is what sends the reports. The names are the server's alone
    (``runtime_env_names.SERVER_SET``): a cluster saved with them starts without them.
    """
    _cp, env, _nodes = probe_env
    # Off also means no message that says so: the report address is none.
    off = ("0", "off")
    for own, expected in (
        ({}, off),
        ({"RAY_USAGE_STATS_ENABLED": "1"}, off),
        ({"RAY_USAGE_STATS_REPORT_URL": "https://example.org/"}, off),
    ):
        env.config_json = {**(env.config_json or {}), "node_env_vars": own}
        env.generation += 1
        await dbsession.flush()
        fake = _FakeNodeControl(result_json=_healthy_probe_result())
        await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)
        started = [
            command["payload"]
            for step in (NodeCommandType.START_RAY_HEAD, NodeCommandType.JOIN_RAY_CLUSTER)
            for command in fake.by_type(step.value)
        ]
        assert len(started) == 2
        for payload in started:
            env_vars = payload["env"]
            assert (env_vars["RAY_USAGE_STATS_ENABLED"], env_vars.get("RAY_USAGE_STATS_REPORT_URL")) == expected


async def test_ray_tls_is_said_to_every_member_at_every_step(probe_env, dbsession: AsyncSession) -> None:
    _cp, env, nodes = probe_env
    for node in nodes:
        node.capabilities_json = {**node.capabilities_json, "ray_tls": 2}
    env.config_json = {**(env.config_json or {}), "ray_tls": True}
    await dbsession.flush()
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={NodeCommandType.ENSURE_RAY_RUNTIME.value: {"installed": True, "version": "2.58.0", "ray_tls": True}},
    )
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)

    wanted = {"environment_id": str(env.id)}
    for step in (NodeCommandType.ENSURE_RAY_RUNTIME, NodeCommandType.START_RAY_HEAD, NodeCommandType.JOIN_RAY_CLUSTER):
        issued = fake.by_type(step.value)
        assert issued and all(c["payload"]["ray_tls"] == wanted for c in issued), step
    assert env.status is EnvironmentStatus.READY
    # What each machine said its container runs is kept, and is what the console shows.
    assert env.observed_status_json["ray_tls"] == {str(n.id): True for n in nodes}
    from faden_backend.services.inference import ray_tls  # noqa: PLC0415

    state = await ray_tls.environment_status(dbsession, env.id)
    assert state["applied"] is True and set(state["running"].values()) == {True}


async def test_ray_tls_off_is_said_too(probe_env, dbsession: AsyncSession) -> None:
    """An agent recreates a container started with TLS when the cluster no longer wants it."""
    _cp, env, _nodes = probe_env
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)
    for step in (NodeCommandType.ENSURE_RAY_RUNTIME, NodeCommandType.START_RAY_HEAD, NodeCommandType.JOIN_RAY_CLUSTER):
        assert all(c["payload"]["ray_tls"] is False for c in fake.by_type(step.value)), step


async def test_ray_tls_refused_before_anything_starts_when_an_agent_is_too_old(
    probe_env, dbsession: AsyncSession,
) -> None:
    _cp, env, nodes = probe_env
    nodes[0].capabilities_json = {**nodes[0].capabilities_json, "ray_tls": 2}
    env.config_json = {**(env.config_json or {}), "ray_tls": True}
    await dbsession.flush()
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)

    assert fake.issued == []
    assert env.status is EnvironmentStatus.FAILED
    reason = env.observed_status_json["observation"]["reason"]
    assert "Ray TLS" in reason and nodes[1].host in reason and nodes[0].host not in reason


async def test_ray_tls_refuses_a_machine_that_would_run_ray_on_the_host(
    probe_env, dbsession: AsyncSession,
) -> None:
    """No runtime bundle covers it, so its Ray would start without the certificates."""
    _cp, env, nodes = probe_env
    for node in nodes:
        node.capabilities_json = {**node.capabilities_json, "ray_tls": 2}
    nodes[1].capabilities_json = {k: v for k, v in nodes[1].capabilities_json.items() if k != "machine"}
    env.config_json = {**(env.config_json or {}), "ray_tls": True}
    await dbsession.flush()
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)

    assert fake.issued == []
    assert env.status is EnvironmentStatus.FAILED
    reason = env.observed_status_json["observation"]["reason"]
    assert nodes[1].host in reason and nodes[0].host not in reason
    assert "runtime container" in reason and "switch Ray TLS off" in reason


async def test_ray_tls_off_accepts_a_machine_that_would_run_ray_on_the_host(
    probe_env, dbsession: AsyncSession,
) -> None:
    from faden_backend.services.inference import ray_tls  # noqa: PLC0415

    _cp, env, nodes = probe_env
    nodes[1].capabilities_json = {k: v for k, v in nodes[1].capabilities_json.items() if k != "machine"}
    await dbsession.flush()
    assert await ray_tls.member_refusal(dbsession, env, nodes[1]) is not None  # were TLS on
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)
    # Refused for its missing runtime, as before, but not for TLS.
    reason = (env.observed_status_json.get("observation") or {}).get("reason") or ""
    assert "Ray TLS" not in reason


async def test_a_new_cluster_waits_for_its_network_before_starting(probe_env, dbsession: AsyncSession) -> None:
    """Found in an end-to-end run: the console creates the cluster, then asks which network to use.

    The pass in between started Ray on the machine's own address, so an abandoned wizard left a
    cluster that started itself (and failed there, on a port Redis held).
    """
    _cp, env, _nodes = probe_env
    env.observed_status_json = {}
    await dbsession.flush()
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)

    assert fake.by_type(NodeCommandType.ENSURE_RAY_RUNTIME.value) == []
    assert fake.by_type(NodeCommandType.START_RAY_HEAD.value) == []
    assert env.status is EnvironmentStatus.PENDING
    assert "network" in env.observed_status_json["observation"]["reason"]


async def test_environment_loop_stopped_state_tears_down(probe_env, dbsession: AsyncSession) -> None:
    _cp, env, nodes = probe_env
    env.desired_state = "stopped"
    fake = _FakeNodeControl(result_json=None)
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)

    stops = fake.by_type(NodeCommandType.STOP_RAY.value)
    leaves = fake.by_type(NodeCommandType.LEAVE_RAY_CLUSTER.value)
    assert len(stops) == 1 and stops[0]["node_id"] == nodes[0].id
    assert len(leaves) == 1 and leaves[0]["node_id"] == nodes[1].id
    # F23: Confirmation that workers leave first, head stops last
    issued_types = [c["command_type"] for c in fake.issued]
    assert issued_types == [NodeCommandType.LEAVE_RAY_CLUSTER.value, NodeCommandType.STOP_RAY.value]
    # No lifecycle start/join work for a stopped environment.
    assert fake.by_type(NodeCommandType.START_RAY_HEAD.value) == []
    assert fake.by_type(NodeCommandType.JOIN_RAY_CLUSTER.value) == []
    assert env.status is EnvironmentStatus.STOPPED


async def test_environment_loop_ensure_runtime_failure_marks_failed(probe_env, dbsession: AsyncSession) -> None:
    _cp, env, nodes = probe_env
    # Fake node control where ENSURE_RAY_RUNTIME reports installed: False
    fake = _FakeNodeControl(
        result_json={"alive": True, "num_nodes": 2},
        results={
            NodeCommandType.ENSURE_RAY_RUNTIME.value: {"installed": False, "version": "2.58.0"},
        },
    )
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)

    # Failed ENSURE stops the pass immediately with FAILED status and reason
    assert env.status is EnvironmentStatus.FAILED
    assert "not installed" in env.observed_status_json["observation"]["reason"]
    # No START_RAY_HEAD or JOIN_RAY_CLUSTER was attempted
    assert fake.by_type(NodeCommandType.START_RAY_HEAD.value) == []
    assert fake.by_type(NodeCommandType.JOIN_RAY_CLUSTER.value) == []


async def test_environment_loop_without_node_control_is_honest(probe_env, dbsession: AsyncSession) -> None:
    _cp, env, _nodes = probe_env
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env)  # node_control=None
    assert env.status is EnvironmentStatus.FAILED
    assert "node control" in env.observed_status_json["observation"]["reason"]


# ---------------------------------------------------------------------------
# Reconciler seam: driver="ray" goes to the real driver probe, not the
# Phase 1 no-op.
# ---------------------------------------------------------------------------


async def test_reconcile_control_plane_ray_dispatches_real_probe(
    probe_env, dbsession: AsyncSession
) -> None:
    from faden_backend.services.inference.reconciliation import reconcile_control_plane

    cp, env, _nodes = probe_env
    context = ReconciliationContext(session=dbsession, **_services_stub())
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    context._node_control = fake  # noqa: SLF001 - inject the fake service
    report = await reconcile_control_plane(context, cp)

    assert report["reconciled"] is True
    assert report["driver"] == "ray"
    # One cluster probe (+ one additive Serve probe, since the cluster is alive).
    assert len(fake.issued) == 2
    assert fake.issued[0]["command_type"] == NodeCommandType.GET_RAY_STATUS.value
    assert fake.issued[1]["command_type"] == NodeCommandType.GET_RAY_SERVE_STATUS.value
    # A successful live probe must NOT fall back to the domain-service no-op.
    context.control_planes.reconcile.assert_not_awaited()
    # The probe report is stamped as observed at the current generation.
    assert cp.observed_generation == cp.generation


# ---------------------------------------------------------------------------
# Secret delivery endpoint: authn + membership scoping
# ---------------------------------------------------------------------------


@pytest.fixture()
async def secret_app(
    dbsession: AsyncSession,
) -> tuple[AsyncClient, dict[str, Any]]:
    """A minimal app hosting the system router, wired to the test session."""
    app = FastAPI()
    app.include_router(system_router, prefix="/api/admin/system")
    app.dependency_overrides[get_db_session] = lambda: dbsession

    # Enrolled node with a credential the endpoint can verify.
    node = InfraNode(
        agent_id=f"agent-{uuid.uuid4().hex[:8]}", host="10.0.0.9", status="healthy",
        capabilities_json=dict(DGX_SPARK_PLATFORM),
    )
    dbsession.add(node)
    await dbsession.flush()
    cred_id = uuid.uuid4()
    secret = "super-secret-plain"
    dao = NodeControlDAO(dbsession)
    await dao.create_credential(
        node_id=node.id,
        credential_id=cred_id,
        secret_hash=hash_with_pepper(secret, pepper=settings.machine_pepper),
    )
    await dbsession.commit()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, {"session": dbsession, "node": node, "credential": f"{cred_id}.{secret}"}


async def _make_ray_env(
    session: AsyncSession, node: InfraNode, *, include_node: bool = True
) -> str:
    """Create a Ray control plane + environment; returns its credential_ref."""
    cp = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:12]}", driver="ray")
    session.add(cp)
    await session.flush()  # cp.id must exist before the environment references it
    env = InferenceEnvironment(control_plane_id=cp.id, name=f"env-{uuid.uuid4().hex[:12]}")
    session.add(env)
    await session.flush()
    if include_node:
        session.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head"))
    ref = await store_cluster_token(session, cp.id, "ray-cluster-token-abc123")
    await session.commit()
    return ref


def _secret_url(ref: str) -> str:
    return f"/api/admin/system/nodes/secrets/{ref}"


async def test_secret_endpoint_serves_token_to_member(secret_app) -> None:
    client, ctx = secret_app
    ref = await _make_ray_env(ctx["session"], ctx["node"], include_node=True)
    resp = await client.get(_secret_url(ref), headers={"Authorization": f"Bearer {ctx['credential']}"})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"token": "ray-cluster-token-abc123"}


async def test_secret_endpoint_rejects_missing_credential(secret_app) -> None:
    client, ctx = secret_app
    ref = await _make_ray_env(ctx["session"], ctx["node"], include_node=True)
    resp = await client.get(_secret_url(ref))
    assert resp.status_code == 401


async def test_secret_endpoint_rejects_bad_credential(secret_app) -> None:
    client, ctx = secret_app
    ref = await _make_ray_env(ctx["session"], ctx["node"], include_node=True)
    bogus = "00000000-0000-0000-0000-000000000001.wrong-secret"
    resp = await client.get(_secret_url(ref), headers={"Authorization": f"Bearer {bogus}"})
    assert resp.status_code == 401


async def test_secret_endpoint_rejects_non_member_node(secret_app) -> None:
    client, ctx = secret_app
    # Valid credentials, but the node is NOT a member of any environment of
    # this control plane -> no token (same 404 as unknown refs to avoid
    # leaking existence).
    ref = await _make_ray_env(ctx["session"], ctx["node"], include_node=False)
    resp = await client.get(_secret_url(ref), headers={"Authorization": f"Bearer {ctx['credential']}"})
    assert resp.status_code == 404


async def test_secret_endpoint_rejects_unknown_ref_format(secret_app) -> None:
    client, ctx = secret_app
    ref = str(uuid.uuid4())  # not a cp-<uuid> ref
    resp = await client.get(_secret_url(ref), headers={"Authorization": f"Bearer {ctx['credential']}"})
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Phase 3: Ray deployment orchestrator (run -> readiness -> publish; delete)
# ---------------------------------------------------------------------------


def _deployment_spec(*, replicas: int = 1, path: str = "/v1") -> dict[str, Any]:
    """A minimal valid v1alpha1 spec the compiler accepts end-to-end."""
    return {
        "api_version": "inference.fadenstack.com/v1alpha1",
        "engine": {"name": "vllm", "config": {}},
        "scale": {"replicas": replicas},
        "resources": {"replica": {"gpus": 1.0}},
        "service": {"path": path},
    }


def _run_serve_result(app_name: str) -> dict[str, Any]:
    return {"deleted": False, "ran": True, "app_name": app_name, "status": "ok"}


def _serve_status(app_name: str, *, app_status: str = "RUNNING", message: str | None = None) -> dict[str, Any]:
    """A GET_RAY_SERVE_STATUS result shaped like Ray 2.58's.

    ``build_openai_app`` creates an ``LLMServer:<model>`` deployment and an
    ``OpenAiIngress`` deployment; a healthy deployment reports ``HEALTHY``
    and serving replicas are in state ``RUNNING``.
    """
    return {
        "alive": True,
        "serve": {
            "available": True,
            "active": app_status == "RUNNING",
            "detail": None,
            "apps": {
                app_name: {
                    "name": app_name,
                    "status": app_status,
                    "message": message,
                    "deployments": {
                        "LLMServer:tiny-model": {
                            "name": "LLMServer:tiny-model",
                            "status": "HEALTHY",
                            "num_replicas_ready": 1,
                            "num_replicas_pending": 0,
                            "message": "",
                        },
                        "OpenAiIngress": {
                            "name": "OpenAiIngress",
                            "status": "HEALTHY",
                            "num_replicas_ready": 1,
                            "num_replicas_pending": 0,
                            "message": "",
                        },
                    },
                }
            },
        },
    }


def _serve_status_without_apps() -> dict[str, Any]:
    """Serve is up but the app is gone (e.g. the cluster restarted)."""
    return {"alive": True, "serve": {"available": True, "active": False, "detail": None, "apps": {}}}


@pytest.fixture()
async def deployment_env(dbsession: AsyncSession) -> tuple[InferenceDeployment, InfraNode]:
    """A Ray control plane + environment + head node + model + active deployment."""
    cp = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:12]}", driver="ray")
    dbsession.add(cp)
    await dbsession.flush()
    node = InfraNode(
        agent_id=f"ray-head-{uuid.uuid4().hex[:8]}", host="10.0.0.1", status="healthy",
        capabilities_json=dict(DGX_SPARK_PLATFORM),
    )
    dbsession.add(node)
    await dbsession.flush()
    env = InferenceEnvironment(
        control_plane_id=cp.id,
        name=f"env-{uuid.uuid4().hex[:12]}",
        head_node_id=node.id,
        # Deployments only act on a ready environment (F40).
        status=EnvironmentStatus.READY.value,
        # The model has no copy on this server, and these tests are about
        # running it, not fetching it: let the engine download it, so the
        # preparation gate does not start a server download first.
        # The head's agent cannot run the model-TLS proxy here: the cluster
        # allows an open listener, as these tests are about running the model
        # (``test_a_cluster_without_the_proxy_or_permission_starts_nothing``).
        config_json={"artifacts": {"allow_remote_fetch": True}, "serve_open_listener": True},
    )
    dbsession.add(env)
    await dbsession.flush()  # env.id must exist before membership rows reference it
    dbsession.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="head"))
    model = LLMModel(
        display_name="org/tiny-model",
        source=ModelSource.HUGGINGFACE,
        status=ModelStatus.AVAILABLE,
        hf_repo_id="org/tiny-model",
        hf_revision="main",
    )
    dbsession.add(model)
    await dbsession.flush()
    dep = InferenceDeployment(
        environment_id=env.id,
        model_id=model.id,
        name=f"dep-{uuid.uuid4().hex[:12]}",
        spec_json=_deployment_spec(),
    )
    dbsession.add(dep)
    await dbsession.flush()
    return dep, node


async def test_deployment_active_runs_and_publishes(deployment_env, dbsession: AsyncSession) -> None:
    """Desired active compiles the spec, runs the named app, waits for
    readiness, marks RUNNING, and publishes the OpenAI endpoint."""
    from faden_backend.db.dao.inference_dao import EndpointDAO

    dep, node = deployment_env
    app = f"faden-{dep.id}"
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app),
        },
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    assert dep.phase == "running"
    assert dep.ready_replicas == 1
    assert dep.total_replicas == 1
    assert dep.observed_generation == dep.generation
    obs = dep.observed_status_json["observation"]
    assert obs["reconciled"] is True
    assert obs["app"] == app

    # The named-app run went to the head node with the per-(dep,generation)
    # idempotency key and a compiled LLMServingArgs document.
    runs = fake.by_type(NodeCommandType.RUN_SERVE_APP.value)
    assert len(runs) == 1
    assert runs[0]["node_id"] == node.id
    assert runs[0]["payload"]["app_name"] == app
    assert runs[0]["payload"]["llm_serving_args"]
    assert runs[0]["idempotency_key"].startswith(f"inference-dep:run:{dep.id}:{dep.generation}")
    # F13: the Serve proxy is placed on the head.  It binds the wildcard, not
    # the head's address -- this assertion used to require "10.0.0.1" and was
    # pinning a real defect: the backend does not choose which node Ray puts a
    # proxy on, and a proxy that lands elsewhere cannot bind an address that
    # machine does not have.  On the DGX pair that produced an endless
    # EADDRNOTAVAIL crash-loop reported only as "Failed to update the
    # deployments".  Ray's own default of 127.0.0.1 stays wrong for the
    # opposite reason (unreachable off-node), hence an explicit wildcard.
    assert runs[0]["payload"]["proxy_location"] == "HeadOnly"
    assert runs[0]["payload"]["http_options"] == {"host": "0.0.0.0", "port": 8000}

    # Readiness was observed through the Serve tier (best-effort probe).
    serves = fake.by_type(NodeCommandType.GET_RAY_SERVE_STATUS.value)
    assert len(serves) == 1 and serves[0]["node_id"] == node.id

    # A logical OpenAI endpoint is published for the running app.
    endpoints = await EndpointDAO(dbsession).list_for_deployment(dep.id)
    assert len(endpoints) == 1
    assert endpoints[0].name == "openai"
    assert endpoints[0].status == "published"
    # Reachable URL: scheme + head IP + Serve port + the app's route prefix.
    assert endpoints[0].address == f"http://10.0.0.1:8000/{app}"
    assert endpoints[0].published_json["base_url"] == f"http://10.0.0.1:8000/{app}/v1"


async def test_deployment_delete_converges_and_retires(deployment_env, dbsession: AsyncSession) -> None:
    """Desired deleted removes the named app and retires its endpoints."""
    from faden_backend.db.dao.inference_dao import EndpointDAO

    dep, node = deployment_env
    # Seed a published endpoint so the delete has something to retire.
    ep_dao = EndpointDAO(dbsession)
    await ep_dao.create(dep.id, name="openai", address="10.0.0.1/x", path="/v1")
    dep.desired_state = "deleted"
    app = f"faden-{dep.id}"

    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={NodeCommandType.DELETE_SERVE_APP.value: {"deleted": True, "app_name": app}},
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    assert dep.phase == "deleted"
    deletions = fake.by_type(NodeCommandType.DELETE_SERVE_APP.value)
    assert len(deletions) == 1
    assert deletions[0]["node_id"] == node.id
    assert deletions[0]["payload"]["app_name"] == app
    # No lifecycle run is issued for a delete.
    assert fake.by_type(NodeCommandType.RUN_SERVE_APP.value) == []
    endpoints = await EndpointDAO(dbsession).list_for_deployment(dep.id)
    assert len(endpoints) == 1
    assert endpoints[0].status == "retired"
    assert dep.observed_status_json["observation"]["action"] == "delete"


async def test_a_delete_reaches_the_head_though_the_row_never_recorded_an_apply(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The orphan found on the DGX pair: hosted, then deleted within the second.

    The row still read "pending" -- the reconciler's pass was sending the
    apply at that moment -- so the delete removed the row and never asked the
    head. The application came up with no deployment to own it. The delete is
    now always the head's to carry out, after any apply already sent to it,
    and it needs nothing a teardown does not use: not the model, not the spec.
    """
    dep, node = deployment_env
    assert dep.phase == "pending" and not (dep.observed_status_json or {}).get("applied_config_hash")
    dep.desired_state = "deleted"
    dep.generation += 1
    manager = _ray_driver().deployment_manager

    async def _no_resolve(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a teardown must not resolve the model or the spec")

    monkeypatch.setattr(manager, "_resolve", _no_resolve)
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={NodeCommandType.DELETE_SERVE_APP.value: {"deleted": True}},
    )
    await manager.reconcile_deployment(dbsession, dep, node_control=fake)

    deletions = fake.by_type(NodeCommandType.DELETE_SERVE_APP.value)
    assert [d["payload"]["app_name"] for d in deletions] == [f"faden-{dep.id}"]
    assert deletions[0]["node_id"] == node.id
    assert dep.phase == "deleted"
    assert dep.observed_generation == dep.generation


async def test_a_delete_does_not_wait_for_a_head_that_is_away(
    deployment_env, dbsession: AsyncSession,
) -> None:
    """A command to an absent machine waits its whole budget, and every other cluster's pass with it.

    The deployment converges at once; an application the machine still runs
    when it is back has no owner, and the cluster page lists it.
    """
    dep, node = deployment_env
    node.status = "offline"
    dep.desired_state = "deleted"
    dep.generation += 1
    await dbsession.flush()
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    assert fake.issued == []
    assert dep.phase == "deleted"
    assert "away" in dep.phase_message


async def test_a_slow_stop_is_stopping_not_failed(deployment_env, dbsession: AsyncSession) -> None:
    """Serve still removing the application is "stopping", asked again next pass -- then stopped.

    A big model's copies take longer to stop than the machine's helper waits
    for (a minute), which reports "not deleted". That was a failed stop, out
    of the reconciler's queue: the page read Failed although the application
    was gone a pass later.
    """
    from faden_backend.db.dao.inference_dao import DeploymentDAO

    dep, _node = deployment_env
    dep.desired_state = "stopped"
    dep.generation += 1
    app = f"faden-{dep.id}"
    slow = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.DELETE_SERVE_APP.value: {
                "deleted": False, "app_name": app, "error": "no result from helper",
            },
        },
    )
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=slow)

    assert dep.phase == "stopping"
    assert "no result from helper" in dep.phase_message
    assert dep.observed_generation != dep.generation
    await dbsession.flush()
    assert dep.id in {d.id for d in await DeploymentDAO(dbsession).list_pending_observation()}

    done = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={NodeCommandType.DELETE_SERVE_APP.value: {"deleted": True, "app_name": app}},
    )
    await manager.reconcile_deployment(dbsession, dep, node_control=done)
    assert dep.phase == "stopped"
    assert dep.observed_generation == dep.generation
    assert "stopping_since" not in dep.observed_status_json


async def test_a_stop_that_never_finishes_fails_after_the_deadline(
    deployment_env, dbsession: AsyncSession,
) -> None:
    """Past the deadline the stop is failed, with the reason, and a new stop starts a new wait."""
    from datetime import UTC, datetime, timedelta

    from faden_backend.services.inference.drivers.ray.deployment import STOP_DEADLINE_SEC

    dep, _node = deployment_env
    dep.desired_state = "stopped"
    dep.generation += 1
    app = f"faden-{dep.id}"
    dep.observed_status_json = {
        "stopping_since": (datetime.now(tz=UTC) - timedelta(seconds=STOP_DEADLINE_SEC + 1)).isoformat(),
        "stopping_generation": dep.generation,
    }
    stuck = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.DELETE_SERVE_APP.value: {
                "deleted": False, "app_name": app, "error": "Cannot attach to Ray",
            },
        },
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=stuck)

    assert dep.phase == "failed"
    assert "Cannot attach to Ray" in dep.phase_message
    assert "stopping_since" not in dep.observed_status_json


async def test_a_delete_that_never_finishes_still_deletes_after_the_deadline(
    deployment_env, dbsession: AsyncSession,
) -> None:
    """A failed delete was never purged: its row sat hidden, its name taken. It converges instead."""
    from datetime import UTC, datetime, timedelta

    from faden_backend.services.inference.drivers.ray.deployment import STOP_DEADLINE_SEC

    dep, _node = deployment_env
    dep.desired_state = "deleted"
    dep.generation += 1
    app = f"faden-{dep.id}"
    dep.observed_status_json = {
        "stopping_since": (datetime.now(tz=UTC) - timedelta(seconds=STOP_DEADLINE_SEC + 1)).isoformat(),
        "stopping_generation": dep.generation,
    }
    stuck = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={NodeCommandType.DELETE_SERVE_APP.value: {"deleted": False, "error": "Cannot attach to Ray"}},
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=stuck)

    assert dep.phase == "deleted", "the reconciler purges it next"
    assert dep.observed_generation == dep.generation
    assert "cluster's page" in dep.phase_message
    assert app in dep.phase_message


@pytest.mark.parametrize("desired", ["deleted", "stopped"])
async def test_on_a_stopped_cluster_nothing_is_asked_of_the_head(
    deployment_env, dbsession: AsyncSession, desired: str,
) -> None:
    """Ray is down there, and every application with it; its helper would only time out."""
    dep, _node = deployment_env
    env = await dbsession.get(InferenceEnvironment, dep.environment_id)
    env.desired_state = "stopped"
    dep.desired_state = desired
    dep.generation += 1
    await dbsession.flush()
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    assert fake.issued == []
    assert dep.phase == desired
    assert "stopped" in dep.phase_message


async def test_a_stop_request_reads_stopping_at_once(deployment_env, dbsession: AsyncSession) -> None:
    """The stop is the reconciler's; the deployment says "stopping" from the moment it is asked."""
    from faden_backend.services.inference.service import DeploymentService

    dep, _node = deployment_env
    dep.phase = "running"
    await dbsession.flush()
    updated = await DeploymentService(dbsession).update(dep.id, desired_state="stopped")

    assert updated.phase == "stopping"
    assert updated.desired_state == "stopped"


async def test_deployment_without_node_control_is_honest(deployment_env, dbsession: AsyncSession) -> None:
    """Without a node control service the row stays pending and honest - no
    live action is taken and it is NOT marked observed."""
    dep, _node = deployment_env
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep)  # node_control=None
    assert dep.phase == "pending"
    assert "node control" in dep.observed_status_json["observation"]["reason"]
    assert dep.observed_generation != dep.generation  # stays in the pending queue


async def test_deployment_missing_model_is_failed(deployment_env, dbsession: AsyncSession) -> None:
    """A deployment whose model row is gone is a terminal (non-transient)
    FAILED phase; no live action is taken."""
    dep, _node = deployment_env
    dep.model_id = uuid.uuid4()  # not present in llm_models
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)
    assert dep.phase == "failed"
    assert fake.issued == []  # no node command was dispatched


async def test_reconcile_deployment_ray_dispatches_real_manager(deployment_env, dbsession: AsyncSession) -> None:
    """The reconciler seam drives a driver="ray" deployment through the real
    RayDeploymentManager instead of the Phase 1 no-op."""
    from faden_backend.services.inference.reconciliation import reconcile_deployment

    dep, _node = deployment_env
    context = ReconciliationContext(session=dbsession, **_services_stub())
    app = f"faden-{dep.id}"
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app),
        },
    )
    context._node_control = fake  # noqa: SLF001 - inject the fake service
    report = await reconcile_deployment(context, dep)

    assert report["reconciled"] is True
    assert report["reason"] == "dispatched to driver"
    # The real manager ran the app and converged to RUNNING.
    # The domain-service no-op was never invoked for a live dispatch.
    context.deployments.reconcile.assert_not_awaited()


async def test_reconcile_deployment_no_driver_is_domain_noop(
    deployment_env, dbsession: AsyncSession
) -> None:
    """A deployment whose control plane uses an unregistered driver falls
    through to the domain service no-op (the Phase 1 behavior)."""
    from faden_backend.services.inference.reconciliation import reconcile_deployment

    dep, _node = deployment_env
    # Reparent the deployment's environment to an unregistered (noop) control
    # plane so the registry lookup returns None.
    cp = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:12]}", driver="noop")
    dbsession.add(cp)
    await dbsession.flush()
    env = InferenceEnvironment(control_plane_id=cp.id, name=f"env-{uuid.uuid4().hex[:12]}")
    dbsession.add(env)
    await dbsession.flush()
    dep.environment_id = env.id
    await dbsession.flush()

    dep_reconcile = AsyncMock()
    context = ReconciliationContext(
        session=dbsession,
        control_planes=SimpleNamespace(reconcile=AsyncMock()),
        environments=SimpleNamespace(reconcile=AsyncMock()),
        deployments=SimpleNamespace(reconcile=dep_reconcile),
    )
    report = await reconcile_deployment(context, dep)
    assert report["reconciled"] is False
    assert report["reason"] == "no driver registered"
    dep_reconcile.assert_awaited_once_with(dep.id)


# ---------------------------------------------------------------------------
# Real-path regressions (2026-09-19 implementation review).  Each test pins a
# defect the earlier suite could not see because its fakes bypassed the
# production wiring.
# ---------------------------------------------------------------------------


async def test_probes_never_resume_an_earlier_in_flight_probe(probe_env) -> None:
    """A probe stuck on a dead agent must not capture every later probe."""
    from faden_backend.services.inference.drivers.ray.client import RayClusterClient

    _cp, _env, nodes = probe_env
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    client = RayClusterClient(fake)
    await client.probe_cluster(head_node_id=nodes[0].id)
    await client.probe_cluster(head_node_id=nodes[0].id)
    keys = [c["idempotency_key"] for c in fake.by_type(NodeCommandType.GET_RAY_STATUS.value)]
    assert len(keys) == 2 and keys[0] != keys[1]


def test_ray_command_error_is_raisable() -> None:
    """Raising the error must not itself fail (``self`` was keyword-only)."""
    from faden_backend.services.inference.drivers.ray.client import RayCommandError

    with pytest.raises(RayCommandError) as info:
        raise RayCommandError(
            command_type="run_serve_app", node_id=None, error_code="x", error_message="boom"
        )
    assert info.value.detail == "boom"
    assert info.value.error_code == "x"


async def test_environment_loop_accepts_command_gateway(probe_env, dbsession: AsyncSession) -> None:
    """The reconciler hands managers a NodeCommandGateway, not a NodeControlService."""
    from faden_backend.services.inference.drivers.ray.commands import NodeCommandGateway

    _cp, env, _nodes = probe_env
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().environment_manager.reconcile_environment(
        dbsession, env, node_control=NodeCommandGateway(fake)
    )
    assert env.status is EnvironmentStatus.READY
    assert fake.by_type(NodeCommandType.START_RAY_HEAD.value)


async def test_environment_missing_runtime_fails_with_reason(probe_env, dbsession: AsyncSession) -> None:
    """ENSURE results are awaited and checked: a missing runtime fails the env."""
    _cp, env, _nodes = probe_env
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={NodeCommandType.ENSURE_RAY_RUNTIME.value: {"installed": False}},
    )
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)
    assert env.status is EnvironmentStatus.FAILED
    assert "not installed" in env.observed_status_json["observation"]["reason"]
    assert not fake.by_type(NodeCommandType.START_RAY_HEAD.value)


async def test_environment_teardown_not_confirmed_is_not_stopped(
    probe_env, dbsession: AsyncSession
) -> None:
    """STOPPED is recorded only after the stop commands succeed."""
    _cp, env, _nodes = probe_env
    env.desired_state = "stopped"
    env.generation += 1
    await dbsession.flush()
    before = env.observed_generation
    fake = _FakeNodeControl(result_json=None, status=NodeCommandStatus.FAILED.value)
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)
    assert env.status != EnvironmentStatus.STOPPED
    assert env.observed_generation == before  # still queued for a retry
    assert "teardown not confirmed" in env.observed_status_json["observation"]["reason"]


async def test_deployment_waits_for_ready_environment(deployment_env, dbsession: AsyncSession) -> None:
    """F40: no RUN against an environment that is not ready."""
    dep, _node = deployment_env
    env = await dbsession.get(InferenceEnvironment, dep.environment_id)
    env.status = EnvironmentStatus.PREPARING.value
    await dbsession.flush()
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)
    assert dep.phase == "pending"
    assert dep.observed_generation != dep.generation
    assert not fake.by_type(NodeCommandType.RUN_SERVE_APP.value)


def _fast_readiness(monkeypatch: pytest.MonkeyPatch) -> None:
    from faden_backend.services.inference.drivers.ray import deployment as deployment_mod

    monkeypatch.setattr(deployment_mod, "_READINESS_PASS_BUDGET_SEC", 0.0)
    monkeypatch.setattr(deployment_mod, "_READINESS_POLL_SEC", 0.0)


async def test_deployment_observes_only_then_reapplies_when_app_lost(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unchanged config + app present -> no RUN (a RUN restarts replicas);
    app missing after a cluster restart -> re-apply."""
    _fast_readiness(monkeypatch)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"

    def _fake(serve_result: dict[str, Any]) -> _FakeNodeControl:
        return _FakeNodeControl(
            result_json=_healthy_probe_result(),
            results={
                NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
                NodeCommandType.GET_RAY_SERVE_STATUS.value: serve_result,
            },
        )

    first = _fake(_serve_status(app))
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=first)
    assert dep.phase == "running"
    assert len(first.by_type(NodeCommandType.RUN_SERVE_APP.value)) == 1

    again = _fake(_serve_status(app))
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=again)
    assert again.by_type(NodeCommandType.RUN_SERVE_APP.value) == []
    assert dep.phase == "running"

    lost = _fake(_serve_status_without_apps())
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=lost)
    assert len(lost.by_type(NodeCommandType.RUN_SERVE_APP.value)) == 1


async def test_deployment_deploy_failed_surfaces_ray_message(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fast_readiness(monkeypatch)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    status = _serve_status(app, app_status="DEPLOY_FAILED", message="Engine core initialization failed")
    # No copy serves: with one that does, it is degraded (below).
    status["serve"]["apps"][app]["deployments"]["LLMServer:tiny-model"].update(
        status="DEPLOY_FAILED", num_replicas_ready=0,
    )
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: status,
        },
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)
    assert dep.phase == "failed"
    assert "Engine core initialization failed" in dep.phase_message


async def test_a_model_that_fails_while_serving_is_no_longer_routed(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serving, then Serve gives up on it: the gateway stops routing to it.

    It used to turn failed with the copy count it had while serving, and
    publication went by that count, so the pass that failed it published it
    again as healthy. A failed model is not looked at again, so requests
    went on to an app with no copies until someone stopped it.
    """
    from faden_backend.services.inference.reconciliation import reconcile_deployment

    _fast_readiness(monkeypatch)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    gateway = SimpleNamespace(
        enabled=True,
        publish_inference_endpoint=AsyncMock(),
        set_source_health=AsyncMock(),
        deactivate_source=AsyncMock(),
        retire_source=AsyncMock(),
    )
    context = ReconciliationContext(session=dbsession, gateway_sync=gateway, **_services_stub())

    def _fake(serve_result: dict[str, Any]) -> _FakeNodeControl:
        return _FakeNodeControl(
            result_json=_healthy_probe_result(),
            results={
                NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
                NodeCommandType.GET_RAY_SERVE_STATUS.value: serve_result,
            },
        )

    context._node_control = _fake(_serve_status(app))  # noqa: SLF001 - inject the fake service
    await reconcile_deployment(context, dep)
    assert dep.phase == "running"
    assert dep.ready_replicas == 1
    assert gateway.publish_inference_endpoint.await_args.kwargs["health_status"] == "healthy"

    # Its copies are gone and Serve gives up starting new ones.
    gave_up = _serve_status(app, app_status="DEPLOY_FAILED", message="Engine core initialization failed")
    gave_up["serve"]["apps"][app]["deployments"]["LLMServer:tiny-model"].update(
        status="DEPLOY_FAILED", num_replicas_ready=0,
    )
    gateway.publish_inference_endpoint.reset_mock()
    context._node_control = _fake(gave_up)  # noqa: SLF001 - inject the fake service
    await reconcile_deployment(context, dep)

    assert dep.phase == "failed"
    assert "Engine core initialization failed" in dep.phase_message
    assert dep.ready_replicas == 0
    gateway.publish_inference_endpoint.assert_not_awaited()
    gateway.set_source_health.assert_awaited_once_with(
        source_kind="inference_deployment", source_id=dep.id, health_status="unhealthy", enabled=False,
    )


def _serve_starting(app_name: str) -> dict[str, Any]:
    """Serve still starting the first copy: DEPLOYING, none ready."""
    status = _serve_status(app_name, app_status="DEPLOYING")
    for entry in status["serve"]["apps"][app_name]["deployments"].values():
        entry.update(status="UPDATING", num_replicas_ready=0, num_replicas_pending=1)
    return status


@pytest.mark.parametrize(
    ("cause", "stops"),
    [
        ("ValueError: There is no module or parameter named 'ngram_embedding.weight_scale' (on 192.0.2.49)", True),
        ("ValueError: Free memory on device cuda:0 (1.6/121.69 GiB) on startup is less than desired (on 192.0.2.71)",
         False),
    ],
    ids=["comes-back-every-time", "can-pass"],
)
async def test_a_failed_start_is_said_at_once_and_stopped_when_it_would_recur(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, cause: str, stops: bool,
) -> None:
    """Serve tries three times, each loading the whole model, and says why only after the third."""
    from faden_backend.services.inference.drivers.ray import deployment as deployment_mod
    from faden_backend.services.inference.drivers.ray.logs import EngineFailure

    _fast_readiness(monkeypatch)

    async def failed(app_name: str, *, after: Any = None) -> EngineFailure:
        assert after is not None, "only this run's output counts"
        return EngineFailure(cause=cause, start_failed=True)

    monkeypatch.setattr(deployment_mod, "engine_root_cause", failed)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_starting(app),
            NodeCommandType.DELETE_SERVE_APP.value: {"deleted": True},
        },
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    deleted = fake.by_type(NodeCommandType.DELETE_SERVE_APP.value)
    if stops:
        assert dep.phase == "failed" and len(deleted) == 1
        assert dep.phase_message.startswith("Start failed: ValueError: There is no module")
        assert "Not tried again" in dep.phase_message
    else:
        assert dep.phase == "applying" and deleted == []
        assert dep.phase_message.startswith("A start failed: ValueError: Free memory")
        assert "trying again" in dep.phase_message


async def test_the_old_version_s_copies_are_not_the_new_one_serving(
    deployment_env: Any, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While Serve rolls out a new version (DEPLOYING), the old version's copies count as ready.

    They are no copy of the new version serving: when they are gone and the
    new version's start fails the same way every time, it is stopped.
    """
    from faden_backend.services.inference.drivers.ray import deployment as deployment_mod
    from faden_backend.services.inference.drivers.ray.logs import EngineFailure

    _fast_readiness(monkeypatch)

    async def failed(app_name: str, *, after: Any = None) -> EngineFailure:
        return EngineFailure(
            cause="ValueError: There is no module or parameter named 'ngram_embedding.weight_scale' (on 192.0.2.49)",
            start_failed=True,
        )

    monkeypatch.setattr(deployment_mod, "engine_root_cause", failed)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"

    def _fake(serve_result: dict[str, Any]) -> _FakeNodeControl:
        return _FakeNodeControl(
            result_json=_healthy_probe_result(),
            results={
                NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
                NodeCommandType.GET_RAY_SERVE_STATUS.value: serve_result,
                NodeCommandType.DELETE_SERVE_APP.value: {"deleted": True},
            },
        )

    rolling = _fake(_serve_status(app, app_status="DEPLOYING"))
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=rolling)
    assert "served_at" not in (dep.observed_status_json or {})

    gone = _fake(_serve_starting(app))
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=gone)
    assert dep.phase == "failed" and len(gone.by_type(NodeCommandType.DELETE_SERVE_APP.value)) == 1


async def test_a_version_that_has_served_is_never_stopped_as_a_failed_start(
    deployment_env: Any, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lab cluster, 23 Dec 2026: a drain left no copy up, and the app was deleted as a failed start.

    The "cause" was a chat's error. A version that served is restarted by
    Serve when its copies fail; it is not stopped.
    """
    from faden_backend.services.inference.drivers.ray import deployment as deployment_mod
    from faden_backend.services.inference.drivers.ray.logs import EngineFailure

    _fast_readiness(monkeypatch)

    async def failed(app_name: str, *, after: Any = None) -> EngineFailure:
        return EngineFailure(cause="ValueError: comes back every time (on 192.0.2.49)", start_failed=True)

    monkeypatch.setattr(deployment_mod, "engine_root_cause", failed)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"

    def _fake(serve_result: dict[str, Any]) -> _FakeNodeControl:
        return _FakeNodeControl(
            result_json=_healthy_probe_result(),
            results={
                NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
                NodeCommandType.GET_RAY_SERVE_STATUS.value: serve_result,
                NodeCommandType.DELETE_SERVE_APP.value: {"deleted": True},
            },
        )

    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=_fake(_serve_status(app)))
    assert dep.phase == "running" and dep.observed_status_json["served_at"] >= dep.observed_status_json["applied_at"]

    lost = _fake(_serve_starting(app))
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=lost)
    assert lost.by_type(NodeCommandType.DELETE_SERVE_APP.value) == []
    assert lost.by_type(NodeCommandType.RUN_SERVE_APP.value) == [], "Serve starts the copies; nothing is redeployed"
    assert dep.phase == "applying" and "trying again" in dep.phase_message


async def test_a_cause_that_is_not_the_start_s_own_never_stops_it(
    deployment_env: Any, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The engine's last error may be a request's; it is not named as the reason a start failed."""
    from faden_backend.services.inference.drivers.ray import deployment as deployment_mod
    from faden_backend.services.inference.drivers.ray.logs import EngineFailure

    _fast_readiness(monkeypatch)

    async def hint(app_name: str, *, after: Any = None) -> EngineFailure:
        return EngineFailure(
            cause="vllm.exceptions.VLLMValidationError: System message must be at the beginning. (on 192.0.2.49)",
            start_failed=True, own_cause=False,
        )

    monkeypatch.setattr(deployment_mod, "engine_root_cause", hint)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_starting(app),
            NodeCommandType.DELETE_SERVE_APP.value: {"deleted": True},
        },
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    assert fake.by_type(NodeCommandType.DELETE_SERVE_APP.value) == []
    assert dep.phase == "applying" and dep.phase_message == "A start failed. Ray is trying again."


_SETUP_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/usr/local/lib/python3.12/dist-packages/ray/llm/_internal/serve/core/server/llm_server.py", '
    "line 212, in start\n"
    "RuntimeError: Failed to create vLLM engine config: 'str' object has no attribute 'items'"
)


def _copy_died_while_set_up(app_name: str, *, summary: bool = False) -> dict[str, Any]:
    """Serve retrying a copy that died in its constructor, as it says from the first failure on."""
    status = _serve_starting(app_name)
    error = (
        "Traceback (most recent call last):\nRuntimeError: Engine core initialization failed. See root cause above."
        if summary else _SETUP_TRACEBACK
    )
    status["serve"]["apps"][app_name]["deployments"]["LLMServer:tiny-model"]["message"] = (
        f"A replica failed to start with exception. Retrying 2 more time(s). Error:\n{error}"
    )
    return status


@pytest.mark.parametrize("summary", [False, True], ids=["setup-error", "engine-summary-only"])
async def test_a_copy_that_dies_while_it_is_set_up_is_stopped_at_once(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, summary: bool,
) -> None:
    """A setting vLLM cannot take never reaches the engine: its log has nothing, Serve says it (.61, 2026-10-01).

    Serve's own summary of an engine failure ("Engine core initialization
    failed") is not a cause: that one waits for the engine's log.
    """
    from faden_backend.services.inference.drivers.ray import deployment as deployment_mod

    _fast_readiness(monkeypatch)

    async def nothing_yet(app_name: str, *, after: Any = None) -> None:
        return None

    monkeypatch.setattr(deployment_mod, "engine_root_cause", nothing_yet)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _copy_died_while_set_up(app, summary=summary),
            NodeCommandType.DELETE_SERVE_APP.value: {"deleted": True},
        },
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    deleted = fake.by_type(NodeCommandType.DELETE_SERVE_APP.value)
    if summary:
        assert dep.phase == "applying" and deleted == []
        assert "A start failed" not in (dep.phase_message or "")
    else:
        assert dep.phase == "failed" and len(deleted) == 1
        assert dep.phase_message.startswith(
            "Start failed: RuntimeError: Failed to create vLLM engine config: 'str' object has no attribute 'items'",
        )


async def test_copies_that_still_serve_make_a_failed_update_degraded_not_failed(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2 of 3 copies served the version that worked; the deployment read "failed" (.61, 2026-10-01)."""
    _fast_readiness(monkeypatch)
    dep, _node = deployment_env
    dep.spec_json = {**dep.spec_json, "scale": {"replicas": 3}}
    app = f"faden-{dep.id}"
    status = _serve_status(app, app_status="DEPLOY_FAILED")
    server = status["serve"]["apps"][app]["deployments"]["LLMServer:tiny-model"]
    server.update(
        status="DEPLOY_FAILED", num_replicas_ready=2, num_replicas_pending=0,
        message=f"The deployment failed to start 9 times in a row. Error:\n{_SETUP_TRACEBACK}",
    )
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: status,
        },
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    assert dep.phase == "degraded"
    assert (dep.ready_replicas, dep.total_replicas) == (2, 3)
    assert dep.phase_message.startswith("2 of 3 copies serve; the others failed to start:")
    assert "Failed to create vLLM engine config" in dep.phase_message


async def test_a_cluster_without_the_proxy_or_permission_starts_nothing(
    deployment_env, dbsession: AsyncSession
) -> None:
    """Fail closed: no open listener allowed, no proxy -- nothing is sent, and the deployment says why."""
    dep, _node = deployment_env
    env = await dbsession.get(InferenceEnvironment, dep.environment_id)
    env.config_json = {**env.config_json, "serve_open_listener": False}
    await dbsession.flush()
    app = f"faden-{dep.id}"
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app)},
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    assert dep.phase == "failed"
    assert "serve_open_listener" in dep.phase_message
    assert fake.by_type(NodeCommandType.RUN_SERVE_APP.value) == []
    assert (dep.observed_status_json or {}).get("observation", {}).get("listener") in {"agent", "host_path"}


async def test_a_serving_deployment_keeps_serving_when_its_change_is_refused(
    deployment_env, dbsession: AsyncSession
) -> None:
    """No forced stop: copies that serve stay routable; the change waits, and the row says why."""
    dep, _node = deployment_env
    env = await dbsession.get(InferenceEnvironment, dep.environment_id)
    env.config_json = {**env.config_json, "serve_open_listener": False}
    dep.ready_replicas, dep.total_replicas = 1, 1
    await dbsession.flush()
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    assert dep.phase == "degraded"
    assert dep.ready_replicas == 1
    assert dep.phase_message.startswith("The running copies keep serving; this change is not applied.")
    assert fake.by_type(NodeCommandType.RUN_SERVE_APP.value) == []


async def test_deployment_run_timeout_stays_applying(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command timeout is 'outcome unknown', never FAILED."""
    from faden_backend.services.inference.drivers.ray.client import (
        RayClusterClient,
        RayCommandError,
    )

    async def _timeout(self: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RayCommandError(
            command_type="run_serve_app", node_id=None,
            error_code="command_timeout", error_message="no result",
        )

    monkeypatch.setattr(RayClusterClient, "run_serve_app", _timeout)
    dep, _node = deployment_env
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)
    assert dep.phase == "applying"
    assert dep.observed_generation != dep.generation


_NO_RESULT = "run_serve_app failed in container (exit 0): no result from helper"


def _described(
    app_name: str, *, status: str = "RUNNING", equal: bool = True, present: bool = True,
    verify_error: str | None = None,
) -> dict[str, Any]:
    """A DESCRIBE_RAY_CLUSTER result (``agent/faden_agent/ray/inspect.py``) with the app's check."""
    verdict: dict[str, Any] = {"equal": equal, "diff": [] if equal else [
        {"path": "llm_configs.0.engine_kwargs.max_model_len", "running": 4096, "candidate": 8192},
    ]}
    if verify_error:
        verdict = {"equal": False, "error": verify_error}
    app = {
        "name": app_name, "route_prefix": f"/{app_name}", "status": status, "message": "",
        "deployments": [], "llm_configs": [], "external_scaler": True, "verify": verdict,
    }
    return {
        "running": True, "attached": True, "errors": [], "nodes": [],
        "serve": {"running": True, "http_options": {"host": "0.0.0.0", "port": 8000}},  # noqa: S104 - as Serve reports it
        "apps": [app] if present else [],
    }


def _not_described() -> dict[str, Any]:
    """The head could not say: the inspection printed nothing (as after a reboot on 23 Dec 2026)."""
    return {"running": True, "attached": False, "error": "inspection produced no result (exit 0): "}


def _runs(monkeypatch: pytest.MonkeyPatch, *answers: Exception | None) -> list[dict[str, Any]]:
    """RUN_SERVE_APP answering in turn: an exception is raised, ``None`` is a run that took."""
    from faden_backend.services.inference.drivers.ray.client import RayClusterClient

    calls: list[dict[str, Any]] = []

    async def run(self: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        answer = answers[min(len(calls), len(answers)) - 1]
        if answer is not None:
            raise answer
        return {"app": kwargs["app_name"], "deployed": True, "route_prefix": f"/{kwargs['app_name']}"}

    monkeypatch.setattr(RayClusterClient, "run_serve_app", run)
    return calls


def _no_result() -> Exception:
    from faden_backend.services.inference.drivers.ray.client import RayCommandError

    return RayCommandError(
        command_type="run_serve_app", node_id=None, error_code="internal_error", error_message=_NO_RESULT,
    )


def _pass(app: str, describe: dict[str, Any] | None) -> _FakeNodeControl:
    results: dict[str, Any] = {NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app)}
    if describe is not None:
        results[NodeCommandType.DESCRIBE_RAY_CLUSTER.value] = describe
    return _FakeNodeControl(result_json=_healthy_probe_result(), results=results)


async def test_an_apply_whose_answer_never_came_back_waits_then_takes_over_what_runs(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 27B after a reboot (23 Dec 2026): the helper said nothing, and Ray served the copy six minutes later.

    It read Failed 0/1 and was not routed; Check now then replaced the copy that served.
    """
    from faden_backend.services.inference.drivers.ray.deployment import shape_hash
    from faden_backend.services.provenance import watermark

    calls = _runs(monkeypatch, _no_result())
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager

    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    assert dep.phase == "applying", dep.phase_message
    assert dep.observed_generation != dep.generation, "checked again on the next pass"
    assert dep.phase_message.startswith("The model was sent to the cluster and its answer did not come back.")
    pending = dep.observed_status_json["unconfirmed_apply"]
    assert pending["generation"] == dep.generation and pending["config_hash"]
    assert len(calls) == 1

    # The head cannot say yet: it goes on waiting, and sends nothing again.
    silent = _pass(app, _not_described())
    await manager.reconcile_deployment(dbsession, dep, node_control=silent)
    assert dep.phase == "applying" and dep.observed_generation != dep.generation
    assert len(calls) == 1, "not sent again while the cluster cannot say what runs"
    (asked,) = silent.by_type(NodeCommandType.DESCRIBE_RAY_CLUSTER.value)
    assert asked["payload"]["verify"] == {app: calls[0]["llm_serving_args"]}, "checked against what was sent"

    # Serve runs it as sent: taken over, not deployed again.
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, _described(app)))
    assert len(calls) == 1
    assert dep.phase == "running", dep.phase_message
    assert dep.ready_replicas == 1 and dep.observed_generation == dep.generation
    observed = dep.observed_status_json
    assert observed["applied_config_hash"] == pending["config_hash"]
    assert "unconfirmed_apply" not in observed
    assert observed["applied_at"] == pending["at"], "the copies are those of the apply nobody saw end"
    assert observed["last_run"]["taken_over"] is True
    assert observed["last_run"]["external_scaler"] is True, "its count still changes in place"
    assert observed["last_run"]["route_prefix"] == f"/{app}"
    assert observed["applied_shape_hash"] == shape_hash(calls[0]["llm_serving_args"])
    assert observed["applied_watermark"] == watermark.published(
        calls[0]["llm_serving_args"], watermark.installed_keys(), tokenizer="org/tiny-model",
    ), "the AI mark's record is that of what Serve runs"


async def test_a_copy_still_starting_is_taken_over_and_waited_for(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Taken over while Serve still starts it: later passes wait for it, and send nothing."""
    _fast_readiness(monkeypatch)
    calls = _runs(monkeypatch, _no_result())
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))

    starting = _FakeNodeControl(result_json=_healthy_probe_result(), results={
        NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_starting(app),
        NodeCommandType.DESCRIBE_RAY_CLUSTER.value: _described(app, status="DEPLOYING"),
    })
    await manager.reconcile_deployment(dbsession, dep, node_control=starting)
    assert dep.phase == "applying" and dep.observed_generation != dep.generation
    assert dep.observed_status_json["last_run"]["taken_over"] is True

    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    assert len(calls) == 1, "never sent again"
    assert dep.phase == "running", dep.phase_message


def _backdate(dep: InferenceDeployment, **minutes: int) -> None:
    """Move the unconfirmed apply's times back by so many minutes."""
    from datetime import UTC, datetime, timedelta

    observed = dict(dep.observed_status_json)
    pending = dict(observed["unconfirmed_apply"])
    for field, ago in minutes.items():
        pending[field] = (datetime.now(tz=UTC) - timedelta(minutes=ago)).isoformat()
    observed["unconfirmed_apply"] = pending
    dep.observed_status_json = observed


@pytest.mark.parametrize("describe", [{"present": False}, {"equal": False}], ids=["absent", "other-settings"])
async def test_an_apply_whose_answer_never_came_back_is_sent_again_when_nothing_runs_it(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, describe: dict[str, Any],
) -> None:
    calls = _runs(monkeypatch, _no_result(), None)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    assert len(calls) == 1
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, _described(app, **describe)))
    assert len(calls) == 2
    assert dep.phase == "running", dep.phase_message
    assert "unconfirmed_apply" not in dep.observed_status_json
    assert "taken_over" not in dep.observed_status_json["last_run"]


async def test_an_apply_the_cluster_cannot_confirm_for_twenty_minutes_fails_and_is_not_sent_again(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It may serve: sending it again would replace it, so it reads Failed as before, and Check now decides."""
    from faden_backend.services.inference.service import DeploymentService

    calls = _runs(monkeypatch, _no_result(), None)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    _backdate(dep, at=21, since=21)
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, _not_described()))
    assert len(calls) == 1
    assert dep.phase == "failed"
    assert "could not say within 20 minutes" in dep.phase_message
    assert dep.observed_generation == dep.generation and dep.ready_replicas == 0
    assert "unconfirmed_apply" not in dep.observed_status_json

    # Check now: asked again first, and taken over now that the head can say.
    await DeploymentService(dbsession).request_reconcile(dep.id)
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, _described(app)))
    assert len(calls) == 1
    assert dep.phase == "running", dep.phase_message


async def test_an_apply_sent_again_and_again_without_an_answer_fails_after_twenty_minutes(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app stays missing and every answer is lost: it is not sent again without end."""
    calls = _runs(monkeypatch, _no_result())
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    absent = _described(app, present=False)
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, absent))
    assert len(calls) == 2 and dep.phase == "applying"
    first = dep.observed_status_json["unconfirmed_apply"]
    assert first["since"] < first["at"], "the first lost answer is kept"

    _backdate(dep, since=21)
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, absent))
    assert len(calls) == 3
    assert dep.phase == "failed"
    assert dep.phase_message.endswith(_NO_RESULT)
    assert "unconfirmed_apply" not in dep.observed_status_json


@pytest.mark.parametrize("status", ["DEPLOY_FAILED", "UNHEALTHY"])
async def test_an_apply_whose_answer_never_came_back_is_judged_as_one_that_answered(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    """Serve took it and the start went wrong: readiness says so, as after an answer, and nothing is sent again."""
    calls = _runs(monkeypatch, _no_result())
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, _described(app, status=status)))
    assert len(calls) == 1
    assert dep.observed_status_json["last_run"]["taken_over"] is True
    assert "unconfirmed_apply" not in dep.observed_status_json


async def test_an_apply_whose_answer_never_came_back_is_settled_even_when_its_config_was_recorded(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed start recorded the configuration: the next pass still asks, and readiness never reads the old run.

    Readiness reads the engine's output since ``applied_at``. Left at the
    failed start's time, it took that start's error for the new copy's and
    stopped it (``_stop_failed_start``).
    """
    from faden_backend.services.inference.service import DeploymentService

    _fast_readiness(monkeypatch)
    calls = _runs(monkeypatch, None, _no_result())
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    assert dep.phase == "running"
    observed = dict(dep.observed_status_json)
    observed["applied_at"] = "2026-12-23T10:00:00+00:00"
    dep.observed_status_json = observed
    dep.phase = "failed"
    await DeploymentService(dbsession).request_reconcile(dep.id)

    # Check now: the app is gone, so it is sent, and the answer is lost.
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, _described(app, present=False)))
    assert len(calls) == 2 and dep.phase == "applying"
    pending = dep.observed_status_json["unconfirmed_apply"]
    assert pending["config_hash"] == dep.observed_status_json["applied_config_hash"]

    starting = _FakeNodeControl(result_json=_healthy_probe_result(), results={
        NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_starting(app),
        NodeCommandType.DESCRIBE_RAY_CLUSTER.value: _described(app, status="DEPLOYING"),
    })
    await manager.reconcile_deployment(dbsession, dep, node_control=starting)
    assert len(starting.by_type(NodeCommandType.DESCRIBE_RAY_CLUSTER.value)) == 1, "asked, not left to readiness"
    assert len(calls) == 2
    assert dep.observed_status_json["applied_at"] == pending["at"]
    assert dep.observed_status_json["last_run"]["taken_over"] is True


async def test_an_apply_after_a_head_restart_whose_answer_never_came_back_counts_no_copies(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As after an apply that answered: a new head runs none of the copies counted before, so none is routed."""
    calls = _runs(monkeypatch, None, _no_result())
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    env = await dbsession.get(InferenceEnvironment, dep.environment_id)
    assert env is not None

    def head(node_id: str) -> None:
        env.observed_status_json = {
            "cluster": {"alive": True, "nodes": [{"is_head": True, "node_id": node_id, "state": "ALIVE"}]},
        }

    head("the-head-before")
    await dbsession.flush()
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    assert dep.phase == "running" and dep.ready_replicas == 1
    assert dep.observed_status_json["applied_head"] == "the-head-before"
    head("the-head-started-since")
    await dbsession.flush()

    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    assert len(calls) == 2
    assert dep.phase == "applying" and "unconfirmed_apply" in dep.observed_status_json
    assert dep.ready_replicas == 0


async def test_a_picture_model_whose_answer_never_came_back_failed_as_before(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head checks only Serve LLM's configurations: a picture model's would always read the same."""
    from faden_backend.services.inference.drivers.ray.deployment import RayDeploymentManager
    from faden_backend.services.inference.service import DeploymentService

    compile_llm = RayDeploymentManager._compile  # noqa: SLF001 - wrapped to compile a picture model's document

    def as_picture(self: Any, facts: Any, **kwargs: Any) -> dict[str, Any]:
        args = dict(compile_llm(self, facts, **kwargs))
        args["image_configs"] = args.pop("llm_configs")
        return args

    monkeypatch.setattr(RayDeploymentManager, "_compile", as_picture)
    calls = _runs(monkeypatch, _no_result(), None)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    first = _pass(app, _described(app))
    await manager.reconcile_deployment(dbsession, dep, node_control=first)
    assert dep.phase == "failed" and dep.phase_message.endswith(_NO_RESULT)

    # Check now applies it again without asking the head.
    await DeploymentService(dbsession).request_reconcile(dep.id)
    again = _pass(app, _described(app))
    await manager.reconcile_deployment(dbsession, dep, node_control=again)
    assert len(calls) == 2
    assert first.by_type(NodeCommandType.DESCRIBE_RAY_CLUSTER.value) == []
    assert again.by_type(NodeCommandType.DESCRIBE_RAY_CLUSTER.value) == []


@pytest.mark.parametrize(
    "message",
    [
        "run_serve_app failed in container (exit 1): no result from helper",
        "run_serve_app failed in container (exit 0): ValueError: max_model_len is too large",
    ],
    ids=["helper-crashed", "helper-said-why"],
)
async def test_an_apply_that_failed_is_still_failed(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, message: str,
) -> None:
    from faden_backend.services.inference.drivers.ray.client import RayCommandError

    _runs(monkeypatch, RayCommandError(
        command_type="run_serve_app", node_id=None, error_code="internal_error", error_message=message,
    ))
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    assert dep.phase == "failed"
    assert dep.observed_generation == dep.generation
    assert "unconfirmed_apply" not in (dep.observed_status_json or {})


def _failed(dep: InferenceDeployment) -> None:
    """A deployment whose last apply failed, as Check now leaves it (``request_reconcile``)."""
    dep.phase = "failed"
    dep.phase_message = f"serve.run(faden-{dep.id}) failed: {_NO_RESULT}"
    dep.observed_generation = dep.generation - 1
    dep.observed_status_json = {"applied_config_hash": "an-earlier-config", "observation": {"reason": "apply"}}


async def test_check_now_takes_over_a_failed_deployment_that_serves_as_set(
    deployment_env, dbsession: AsyncSession
) -> None:
    """Check now applied a failed deployment again, and Ray replaced the copy that served (six more minutes)."""
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    _failed(dep)
    await dbsession.flush()
    fake = _pass(app, _described(app))
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    assert fake.by_type(NodeCommandType.RUN_SERVE_APP.value) == []
    assert dep.phase == "running", dep.phase_message
    assert dep.ready_replicas == 1
    assert dep.observed_status_json["applied_config_hash"] != "an-earlier-config"
    assert dep.observed_status_json["last_run"]["taken_over"] is True
    (asked,) = fake.by_type(NodeCommandType.DESCRIBE_RAY_CLUSTER.value)
    assert list(asked["payload"]["verify"]) == [app]


@pytest.mark.parametrize(
    "describe",
    [
        {"status": "DEPLOY_FAILED"},
        {"status": "UNHEALTHY"},
        {"equal": False},
        {"present": False},
        {"verify_error": "verify: 1 validation error for LLMConfig"},
        None,
    ],
    ids=["deploy-failed", "unhealthy", "other-settings", "absent", "check-failed", "no-answer"],
)
async def test_check_now_applies_a_failed_deployment_again_unless_it_serves_as_set(
    deployment_env, dbsession: AsyncSession, describe: dict[str, Any] | None,
) -> None:
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    _failed(dep)
    await dbsession.flush()
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app),
            NodeCommandType.DESCRIBE_RAY_CLUSTER.value: _described(app, **describe) if describe else _not_described(),
        },
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)

    (run,) = fake.by_type(NodeCommandType.RUN_SERVE_APP.value)
    (asked,) = fake.by_type(NodeCommandType.DESCRIBE_RAY_CLUSTER.value)
    assert asked["payload"]["verify"] == {app: run["payload"]["llm_serving_args"]}
    assert "taken_over" not in dep.observed_status_json["last_run"]


async def test_a_change_is_applied_without_asking_what_runs(deployment_env, dbsession: AsyncSession) -> None:
    """Only a failed deployment, or an apply nobody saw end, is checked first: a change goes straight on."""
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app),
            NodeCommandType.DESCRIBE_RAY_CLUSTER.value: _described(app),
        },
    )
    await _ray_driver().deployment_manager.reconcile_deployment(dbsession, dep, node_control=fake)
    assert len(fake.by_type(NodeCommandType.RUN_SERVE_APP.value)) == 1
    assert fake.by_type(NodeCommandType.DESCRIBE_RAY_CLUSTER.value) == []


async def test_request_reconcile_preserves_driver_bookkeeping(
    deployment_env, dbsession: AsyncSession
) -> None:
    """The API's reconcile request must not erase the applied config hash."""
    from faden_backend.services.inference.service import DeploymentService

    dep, _node = deployment_env
    dep.observed_generation = dep.generation
    dep.observed_status_json = {"applied_config_hash": "abc", "observation": {"reconciled": True}}
    await dbsession.flush()
    await DeploymentService(dbsession).request_reconcile(dep.id)
    assert dep.observed_generation == dep.generation - 1
    assert dep.observed_status_json["applied_config_hash"] == "abc"


async def test_reconcile_pass_hands_context_the_session_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop must give the context its session factory so node commands are
    committed in their own transactions (visible to the stream handler)."""
    from faden_backend.db.dao import inference_dao
    from faden_backend.services.inference import reconciliation
    from faden_backend.web import lifespan

    row = SimpleNamespace(id=uuid.uuid4())

    class _Session:
        async def __aenter__(self) -> "_Session":
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

        async def get(self, _model: Any, _id: Any) -> Any:
            return row

        async def commit(self) -> None:
            return None

        async def rollback(self) -> None:
            return None

    def factory() -> _Session:
        return _Session()

    seen: dict[str, Any] = {}

    def _for_session(session: Any, session_factory: Any = None) -> Any:
        seen["factory"] = session_factory
        return SimpleNamespace()

    async def _pending(self: Any) -> list[Any]:
        return [row]

    reconciled: list[Any] = []

    async def _reconcile(_context: Any, obj: Any) -> None:
        reconciled.append(obj)

    monkeypatch.setattr(reconciliation.ReconciliationContext, "for_session", staticmethod(_for_session))
    monkeypatch.setattr(inference_dao.EnvironmentDAO, "list_pending_observation", _pending)
    monkeypatch.setattr(inference_dao.DeploymentDAO, "list_pending_observation", _pending)
    monkeypatch.setattr(reconciliation, "reconcile_environment", _reconcile)
    monkeypatch.setattr(reconciliation, "reconcile_deployment", _reconcile)
    # The first pass after startup also queues health checks; not this test's subject.
    monkeypatch.setattr(lifespan, "_health_check_due", lambda: False)

    app = SimpleNamespace(state=SimpleNamespace(db_session_factory=factory))
    await lifespan._run_inference_reconcile_pass(app)
    assert seen["factory"] is factory
    assert len(reconciled) == 2


async def test_a_windows_machine_gets_pinned_memory_for_vllm(probe_env, dbsession: AsyncSession) -> None:
    """Found serving the first model on a WSL2 node: every engine died with "UVA is not available"."""
    _cp, env, nodes = probe_env
    nodes[0].capabilities_json = {
        **nodes[0].capabilities_json, "os": "Linux-6.18.33.2-microsoft-standard-WSL2-x86_64-with-glibc2.41",
    }
    await dbsession.flush()
    fake = _FakeNodeControl(result_json=_healthy_probe_result())
    await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)

    head = fake.by_type(NodeCommandType.START_RAY_HEAD.value)[0]
    assert head["payload"]["env"]["VLLM_WSL2_ENABLE_PIN_MEMORY"] == "1"
    worker = fake.by_type(NodeCommandType.JOIN_RAY_CLUSTER.value)[0]
    assert "VLLM_WSL2_ENABLE_PIN_MEMORY" not in (worker["payload"].get("env") or {}), "a Linux machine is left alone"


def test_an_old_wsl_kernel_and_an_operator_choice_are_respected() -> None:
    from faden_backend.services.inference.drivers.ray.environment import RayEnvironmentManager

    old = SimpleNamespace(capabilities_json={"os": "Linux-4.19.84-microsoft-standard-x86_64-with-glibc2.31"})
    assert RayEnvironmentManager._machine_env(old) == {}  # noqa: SLF001
    linux = SimpleNamespace(capabilities_json={"os": "Linux-6.8.0-1017-nvidia-aarch64-with-glibc2.39"})
    assert RayEnvironmentManager._machine_env(linux) == {}  # noqa: SLF001


async def test_a_chat_model_starts_with_the_watermark_and_keeps_its_key_version_until_applied_again(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The current watermark key when applied; a key rotated since restarts nothing; the next apply takes it."""
    from faden_backend.db.dao.inference_dao import EndpointDAO
    from faden_backend.services.provenance import watermark

    _fast_readiness(monkeypatch)
    monkeypatch.setattr(watermark, "runtime_has_it", lambda version: True)
    monkeypatch.setattr(settings, "provenance_enabled", True)
    monkeypatch.setattr(settings, "provenance_watermark_keys", "1:7340917253")
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    fake = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app),
        },
    )
    manager = _ray_driver().deployment_manager

    def keys_run() -> list[dict[str, Any]]:
        runs = fake.by_type(NodeCommandType.RUN_SERVE_APP.value)
        return [r["payload"]["llm_serving_args"]["llm_configs"][0]["engine_kwargs"]["watermark_config"] for r in runs]

    await manager.reconcile_deployment(dbsession, dep, node_control=fake)
    assert dep.phase == "running"
    assert keys_run() == [{"algorithm": "gumbel", "context_width": 4, "key": 7340917253}]
    mark = {"algorithm": "gumbel", "key_version": 1, "context_width": 4, "tokenizer": "org/tiny-model"}
    assert dep.observed_status_json["applied_watermark"] == mark
    endpoint = (await EndpointDAO(dbsession).list_for_deployment(dep.id))[0]
    assert endpoint.published_json["watermark"] == mark, "for the gateway's receipts; never the key"
    assert "7340917253" not in str(endpoint.published_json)

    # faden secrets rotate: a version 2. A saved change that compiles the same applies nothing.
    monkeypatch.setattr(settings, "provenance_watermark_keys", "1:7340917253,2:7340917254")
    dep.generation += 1
    await manager.reconcile_deployment(dbsession, dep, node_control=fake)
    assert len(keys_run()) == 1, "the model was not restarted for the new key"

    # A change that is applied takes the current key.
    dep.spec_json = {**dep.spec_json, "engine": {"name": "vllm", "config": {"max_model_len": 4096}}}
    dep.generation += 1
    await manager.reconcile_deployment(dbsession, dep, node_control=fake)
    assert keys_run()[-1]["key"] == 7340917254
    assert dep.observed_status_json["applied_watermark"]["key_version"] == 2


# ---------------------------------------------------------------------------
# A change to a serving model: Serve replaces its copies (one-box test, 23 Dec 2026)
# ---------------------------------------------------------------------------


def _restart_context(dbsession: AsyncSession) -> tuple[Any, SimpleNamespace]:
    gateway = SimpleNamespace(
        enabled=True,
        publish_inference_endpoint=AsyncMock(),
        set_source_health=AsyncMock(),
        deactivate_source=AsyncMock(),
        retire_source=AsyncMock(),
    )
    return ReconciliationContext(session=dbsession, gateway_sync=gateway, **_services_stub()), gateway


def _restart_fake(app: str, serve_result: dict[str, Any]) -> _FakeNodeControl:
    return _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.RUN_SERVE_APP.value: _run_serve_result(app),
            NodeCommandType.GET_RAY_SERVE_STATUS.value: serve_result,
        },
    )


def _no_engine_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from faden_backend.services.inference.drivers.ray import deployment as deployment_mod

    async def none(app_name: str, *, after: Any = None) -> None:
        return None

    monkeypatch.setattr(deployment_mod, "engine_root_cause", none)


@pytest.mark.parametrize("first_look", ["RUNNING", "DEPLOYING"], ids=["not-taken-up-yet", "rolling"])
async def test_a_restart_after_a_change_says_so_and_counts_only_the_copies_that_answer(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, first_look: str,
) -> None:
    """After Save and restart the page read "Serving 1/1" for four minutes while no engine ran.

    The copy that answered right after the apply was the earlier version's,
    and once Serve had stopped it the row kept its count: the page read 1 of
    1 and the gateway went on routing to a model with no copy. Now it says
    the copies restart while one answers, counts 0 and is not routed while
    none does, and serves as set once Serve runs the new version.
    """
    from faden_backend.services.inference.reconciliation import reconcile_deployment

    _fast_readiness(monkeypatch)
    _no_engine_failure(monkeypatch)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    context, gateway = _restart_context(dbsession)

    context._node_control = _restart_fake(app, _serve_status(app))  # noqa: SLF001 - inject the fake service
    await reconcile_deployment(context, dep)
    assert dep.phase == "running" and dep.ready_replicas == 1
    assert "restart" not in dep.observed_status_json, "a first start replaces nothing"

    dep.spec_json = {**dep.spec_json, "engine": {"name": "vllm", "config": {"max_num_seqs": 32}}}
    dep.generation += 1
    applying = _restart_fake(app, _serve_status(app, app_status=first_look))
    context._node_control = applying  # noqa: SLF001 - inject the fake service
    gateway.publish_inference_endpoint.reset_mock()
    await reconcile_deployment(context, dep)
    assert len(applying.by_type(NodeCommandType.RUN_SERVE_APP.value)) == 1
    assert dep.phase == "running"
    assert dep.phase_message == "Serving on 1 copy while the copies restart with the new settings."
    assert dep.observed_generation < dep.generation, "queued: the next pass looks again"
    assert dep.observed_status_json["restart"]["generation"] == dep.generation
    assert dep.ready_replicas == 1
    assert gateway.publish_inference_endpoint.await_args.kwargs["health_status"] == "healthy"
    served = dep.observed_status_json.get("served_at")
    assert served is None or served < dep.observed_status_json["applied_at"], (
        "the earlier version's copy is no sign that the new one serves"
    )

    # Serve has stopped the earlier copy; the new one loads.
    gateway.publish_inference_endpoint.reset_mock()
    loading = _restart_fake(app, _serve_starting(app))
    context._node_control = loading  # noqa: SLF001 - inject the fake service
    await reconcile_deployment(context, dep)
    assert loading.by_type(NodeCommandType.RUN_SERVE_APP.value) == []
    assert dep.phase == "applying"
    assert dep.ready_replicas == 0
    gateway.publish_inference_endpoint.assert_not_awaited()
    gateway.set_source_health.assert_awaited_with(
        source_kind="inference_deployment", source_id=dep.id, health_status="unhealthy", enabled=False,
    )

    # The new version runs.
    done = _restart_fake(app, _serve_status(app))
    context._node_control = done  # noqa: SLF001 - inject the fake service
    await reconcile_deployment(context, dep)
    assert done.by_type(NodeCommandType.RUN_SERVE_APP.value) == []
    assert dep.phase == "running"
    assert dep.phase_message == "Serving on 1 copy."
    assert dep.ready_replicas == 1
    assert dep.observed_generation == dep.generation
    assert "restart" not in dep.observed_status_json
    assert dep.observed_status_json["served_at"] >= dep.observed_status_json["applied_at"]
    assert gateway.publish_inference_endpoint.await_args.kwargs["health_status"] == "healthy"


async def test_a_restart_serve_gives_up_on_leaves_the_earlier_copies_serving(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Serve keeps the earlier version when the new one fails: degraded, and the restart is over."""
    _fast_readiness(monkeypatch)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_restart_fake(app, _serve_status(app)))
    assert dep.phase == "running"

    dep.spec_json = {**dep.spec_json, "engine": {"name": "vllm", "config": {"max_num_seqs": 32}}}
    dep.generation += 1
    await manager.reconcile_deployment(
        dbsession, dep, node_control=_restart_fake(app, _serve_status(app, app_status="DEPLOYING")),
    )
    assert "restart" in dep.observed_status_json

    gave_up = _serve_status(app, app_status="DEPLOY_FAILED", message="Engine core initialization failed")
    await manager.reconcile_deployment(dbsession, dep, node_control=_restart_fake(app, gave_up))
    assert dep.phase == "degraded"
    assert dep.ready_replicas == 1
    assert "restart" not in dep.observed_status_json

    # Later passes look: the same settings again would restart the copy that serves too.
    for _ in range(2):
        look = _restart_fake(app, gave_up)
        await manager.reconcile_deployment(dbsession, dep, node_control=look)
        assert look.by_type(NodeCommandType.RUN_SERVE_APP.value) == []
        assert dep.phase == "degraded" and dep.ready_replicas == 1

    # Once no copy answers, it is applied again.
    none_left = _serve_status(app, app_status="DEPLOY_FAILED", message="Engine core initialization failed")
    for entry in none_left["serve"]["apps"][app]["deployments"].values():
        entry["num_replicas_ready"] = 0
    again = _restart_fake(app, none_left)
    await manager.reconcile_deployment(dbsession, dep, node_control=again)
    assert len(again.by_type(NodeCommandType.RUN_SERVE_APP.value)) == 1


async def test_a_copy_that_died_counts_0_and_an_old_restart_mark_counts_for_nothing(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a change: a copy Serve starts again is no restart, and while none answers it counts 0.

    A mark left from an earlier change (another generation) does not make a
    later look read as a restart.
    """
    from faden_backend.services.inference.reconciliation import reconcile_deployment

    _fast_readiness(monkeypatch)
    _no_engine_failure(monkeypatch)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    context, gateway = _restart_context(dbsession)
    context._node_control = _restart_fake(app, _serve_status(app))  # noqa: SLF001 - inject the fake service
    await reconcile_deployment(context, dep)
    assert dep.phase == "running"
    dep.observed_status_json = {**dep.observed_status_json, "restart": {"generation": dep.generation - 1}}

    adding = _restart_fake(app, _serve_status(app, app_status="DEPLOYING"))
    context._node_control = adding  # noqa: SLF001 - inject the fake service
    await reconcile_deployment(context, dep)
    assert adding.by_type(NodeCommandType.RUN_SERVE_APP.value) == []
    assert dep.phase_message == "Serving on 1 copy; finishing the change."

    context._node_control = _restart_fake(app, _serve_starting(app))  # noqa: SLF001 - inject the fake service
    await reconcile_deployment(context, dep)
    assert dep.phase == "applying"
    assert dep.ready_replicas == 0
    gateway.set_source_health.assert_awaited_with(
        source_kind="inference_deployment", source_id=dep.id, health_status="unhealthy", enabled=False,
    )


def _restart_row(**mark: Any) -> SimpleNamespace:
    applied_at = mark.pop("applied_at", datetime.now(tz=UTC))
    return SimpleNamespace(
        generation=2,
        observed_status_json={"restart": {"generation": 2, **mark}, "applied_at": applied_at.isoformat()},
    )


@pytest.mark.parametrize(
    ("row", "status", "ready", "still"),
    [
        ({}, "RUNNING", 1, True),
        ({"rolling": True}, "RUNNING", 1, False),
        ({"applied_at": datetime.now(tz=UTC) - timedelta(minutes=2)}, "RUNNING", 1, False),
        ({}, "DEPLOYING", 1, True),
        ({}, "UNHEALTHY", 1, True),
        ({}, "RUNNING", 0, False),
        ({}, "DEPLOY_FAILED", 1, True),
        ({"rolling": True}, "DEPLOY_FAILED", 1, False),
    ],
    ids=[
        "running-soon-after", "running-after-the-rollout", "running-a-while-after", "rolling", "unhealthy",
        "running-with-no-copy-up", "failed-soon-after", "failed-after-the-rollout",
    ],
)
def test_a_restart_ends_once_serve_has_taken_up_the_new_version(
    row: dict[str, Any], status: str, ready: int, still: bool,
) -> None:
    """A "RUNNING" or "DEPLOY_FAILED" right after the apply may be the earlier version's.

    Any pass may follow at once (a change elsewhere wakes the reconciler).
    Either ends the restart once Serve was seen rolling it out (another
    status, or no copy up), or a minute after the apply.
    """
    from faden_backend.services.inference.drivers.ray.deployment import _follow_restart

    deployment = _restart_row(**row)
    assert _follow_restart(deployment, ready, status) is still
    assert ("restart" in deployment.observed_status_json) is still
    if status in ("DEPLOYING", "UNHEALTHY"):
        assert deployment.observed_status_json["restart"]["rolling"] is True


async def test_a_lost_apply_of_a_change_taken_over_while_serve_rolls_it_out_is_a_restart(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The apply nobody saw end replaced the copies too: taken over mid-rollout, the page says they restart."""
    _fast_readiness(monkeypatch)
    calls = _runs(monkeypatch, None, _no_result())
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    assert dep.phase == "running" and dep.ready_replicas == 1

    dep.spec_json = {**dep.spec_json, "engine": {"name": "vllm", "config": {"max_num_seqs": 32}}}
    dep.generation += 1
    await manager.reconcile_deployment(dbsession, dep, node_control=_pass(app, None))
    assert dep.phase == "applying" and dep.ready_replicas == 1
    assert "unconfirmed_apply" in dep.observed_status_json

    rolling = _FakeNodeControl(
        result_json=_healthy_probe_result(),
        results={
            NodeCommandType.GET_RAY_SERVE_STATUS.value: _serve_status(app, app_status="DEPLOYING"),
            NodeCommandType.DESCRIBE_RAY_CLUSTER.value: _described(app, status="DEPLOYING"),
        },
    )
    await manager.reconcile_deployment(dbsession, dep, node_control=rolling)
    assert len(calls) == 2, "taken over, not sent again"
    assert dep.observed_status_json["last_run"]["taken_over"] is True
    assert dep.observed_status_json["restart"]["generation"] == dep.generation
    assert dep.phase == "running"
    assert dep.phase_message == "Serving on 1 copy while the copies restart with the new settings."


async def test_a_restart_after_an_apply_with_no_answer_is_still_a_restart(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An apply that timed out leaves a serving model on Applying; its next try still replaces copies that serve."""
    from faden_backend.services.inference.drivers.ray.client import RayCommandError

    _fast_readiness(monkeypatch)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_restart_fake(app, _serve_status(app)))
    assert dep.phase == "running" and dep.ready_replicas == 1

    dep.spec_json = {**dep.spec_json, "engine": {"name": "vllm", "config": {"max_num_seqs": 32}}}
    dep.generation += 1
    timeout = RayCommandError(
        command_type="run_serve_app", node_id=None, error_code="command_timeout", error_message="no result",
    )
    calls = _runs(monkeypatch, timeout, None)
    rolling = _restart_fake(app, _serve_status(app, app_status="DEPLOYING"))
    await manager.reconcile_deployment(dbsession, dep, node_control=rolling)
    assert dep.phase == "applying" and dep.ready_replicas == 1

    noted: list[tuple[str, str]] = []

    async def note(session: Any) -> None:
        noted.append((dep.phase, dep.phase_message))

    monkeypatch.setattr(type(manager), "_commit_progress", staticmethod(note))
    dep.phase = "pending"  # read so for another reason meanwhile (a cluster that was not ready)
    await manager.reconcile_deployment(dbsession, dep, node_control=rolling)
    assert len(calls) == 2
    assert noted[0] == ("applying", "Applied; the copies restart with the new settings."), (
        "a serving phase, or Applying: never one it had for another reason"
    )
    assert dep.observed_status_json["restart"]["generation"] == dep.generation
    assert dep.phase_message == "Serving on 1 copy while the copies restart with the new settings."


async def test_a_restart_stays_queued_when_serve_does_not_answer_a_look(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A look Serve did not answer leaves a restart to the next pass, not to the health check."""
    _fast_readiness(monkeypatch)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_restart_fake(app, _serve_status(app)))
    dep.spec_json = {**dep.spec_json, "engine": {"name": "vllm", "config": {"max_num_seqs": 32}}}
    dep.generation += 1
    await manager.reconcile_deployment(
        dbsession, dep, node_control=_restart_fake(app, _serve_status(app, app_status="DEPLOYING")),
    )
    assert dep.observed_generation < dep.generation

    silent = _restart_fake(app, {"alive": False, "serve": None, "detail": "no answer"})
    await manager.reconcile_deployment(dbsession, dep, node_control=silent)
    assert silent.by_type(NodeCommandType.RUN_SERVE_APP.value) == []
    assert "restart" in dep.observed_status_json
    assert dep.phase_message == "Could not check the model just now; it is looked at again within a minute."
    assert dep.observed_generation < dep.generation, "still queued: the next pass follows the restart"


async def test_a_change_on_a_new_head_or_while_stopping_is_no_restart(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new head runs no copy to replace, and a stopping model's count is not of copies that serve."""
    _fast_readiness(monkeypatch)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    env = await dbsession.get(InferenceEnvironment, dep.environment_id)
    assert env is not None

    def head(node_id: str) -> None:
        env.observed_status_json = {
            "cluster": {"alive": True, "nodes": [{"is_head": True, "node_id": node_id, "state": "ALIVE"}]},
        }

    head("the-head-before")
    await dbsession.flush()
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_restart_fake(app, _serve_status(app)))
    assert dep.phase == "running" and dep.ready_replicas == 1

    head("the-head-started-since")
    await dbsession.flush()
    dep.spec_json = {**dep.spec_json, "engine": {"name": "vllm", "config": {"max_num_seqs": 32}}}
    dep.generation += 1
    starting = _restart_fake(app, _serve_starting(app))
    await manager.reconcile_deployment(dbsession, dep, node_control=starting)
    assert len(starting.by_type(NodeCommandType.RUN_SERVE_APP.value)) == 1
    assert "restart" not in dep.observed_status_json
    assert dep.phase == "applying" and dep.ready_replicas == 0

    await manager.reconcile_deployment(dbsession, dep, node_control=_restart_fake(app, _serve_status(app)))
    assert dep.phase == "running" and dep.ready_replicas == 1
    dep.phase = "stopping"  # started again before its stop was done: it still counts its copy
    dep.spec_json = {**dep.spec_json, "engine": {"name": "vllm", "config": {"max_num_seqs": 16}}}
    dep.generation += 1
    again = _restart_fake(app, _serve_starting(app))
    await manager.reconcile_deployment(dbsession, dep, node_control=again)
    assert len(again.by_type(NodeCommandType.RUN_SERVE_APP.value)) == 1
    assert "restart" not in dep.observed_status_json


async def test_an_apply_of_a_lost_app_is_no_restart(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Applied again because Serve lost the app, with the same settings: no copy is replaced."""
    _fast_readiness(monkeypatch)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_restart_fake(app, _serve_status(app)))
    assert dep.phase == "running" and dep.ready_replicas == 1

    lost = _restart_fake(app, _serve_status_without_apps())
    await manager.reconcile_deployment(dbsession, dep, node_control=lost)
    assert len(lost.by_type(NodeCommandType.RUN_SERVE_APP.value)) == 1
    assert "restart" not in dep.observed_status_json
    assert "restart" not in (dep.phase_message or "")


async def test_a_restart_short_of_its_count_says_how_far_it_is(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changed and given another copy: while short of the count, the count says more than "restart".

    Copies that cannot be placed keep Serve rolling out with no end; the page
    must go on saying so, not that the copies restart.
    """
    _fast_readiness(monkeypatch)
    _no_engine_failure(monkeypatch)
    dep, _node = deployment_env
    app = f"faden-{dep.id}"
    manager = _ray_driver().deployment_manager
    await manager.reconcile_deployment(dbsession, dep, node_control=_restart_fake(app, _serve_status(app)))
    assert dep.phase == "running"

    dep.spec_json = {
        **dep.spec_json, "engine": {"name": "vllm", "config": {"max_num_seqs": 32}}, "scale": {"replicas": 2},
    }
    dep.generation += 1
    await manager.reconcile_deployment(
        dbsession, dep, node_control=_restart_fake(app, _serve_status(app, app_status="DEPLOYING")),
    )
    assert dep.observed_status_json["restart"]["generation"] == dep.generation
    assert dep.phase == "running"
    assert dep.phase_message == "Serving on 1 of 2 copies; 1 more starting."
    assert (dep.ready_replicas, dep.total_replicas) == (1, 2)


async def test_a_model_that_may_scale_to_zero_stays_routed_at_0_copies(
    deployment_env, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Autoscaled with a minimum of 0: idle, Serve runs no copy, and the next request is what starts one."""
    from faden_backend.services.inference.reconciliation import reconcile_deployment

    _fast_readiness(monkeypatch)
    _no_engine_failure(monkeypatch)
    dep, _node = deployment_env
    dep.spec_json = {**dep.spec_json, "scale": {"autoscale": {"min_replicas": 0, "max_replicas": 2}}}
    app = f"faden-{dep.id}"
    context, gateway = _restart_context(dbsession)
    context._node_control = _restart_fake(app, _serve_status(app))  # noqa: SLF001 - inject the fake service
    await reconcile_deployment(context, dep)
    assert dep.phase == "running" and dep.ready_replicas == 1

    idle = _serve_status(app)
    idle["serve"]["apps"][app]["deployments"]["LLMServer:tiny-model"]["num_replicas_ready"] = 0
    gateway.set_source_health.reset_mock()
    context._node_control = _restart_fake(app, idle)  # noqa: SLF001 - inject the fake service
    await reconcile_deployment(context, dep)
    assert dep.ready_replicas == 1
    assert all(call.kwargs.get("enabled") is not False for call in gateway.set_source_health.await_args_list)
