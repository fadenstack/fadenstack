"""A failed deployment that an older release left routed is taken out of routing.

Failed deployments are in no reconcile queue, so nothing runs publication for
one again: a row that failed before publication checked the phase kept the
route of a healthy deployment. The reconciler's look at failed deployments
switches such routes off, records an audit event for each, and applies
nothing.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any, Self

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.containers import AuditEvent
from faden_backend.db.models.inference import (
    DeploymentDesiredState,
    DeploymentPhase,
    EndpointStatus,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEndpoint,
    InferenceEnvironment,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.services.inference.publication import UNROUTED_ACTION
from faden_backend.services.llm.gateway_sync import GatewaySyncService
from faden_backend.web import lifespan

pytestmark = pytest.mark.anyio

#: Just enough of the gateway's provider table for switching a route. It lives
#: in the gateway's own database, which the backend's test fixture does not
#: create; Postgres DDL is transactional, so it goes with the test's rollback.
_GATEWAY_SCHEMA = (
    """
    DO $$ BEGIN
        CREATE TYPE gateway_provider_health_status AS ENUM ('healthy', 'unhealthy', 'unknown');
    EXCEPTION WHEN duplicate_object THEN NULL;
    END $$
    """,
    """
    CREATE TABLE IF NOT EXISTS llm_provider_instance (
        id            uuid PRIMARY KEY,
        type          varchar(64) NOT NULL,
        base_url      text NOT NULL,
        enabled       boolean NOT NULL DEFAULT true,
        health_status gateway_provider_health_status NOT NULL DEFAULT 'unknown',
        source_kind   varchar(64),
        source_id     uuid,
        updated_at    timestamptz
    )
    """,
)


class _Shared:
    """The pass's and the gateway's sessions: the test's own, which stays open."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def __call__(self) -> Self:
        return self

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(self, *exc: object) -> bool:
        return False


async def _deployment(
    dbsession: AsyncSession, environment: InferenceEnvironment, model: LLMModel, phase: DeploymentPhase, ready: int,
) -> tuple[InferenceDeployment, uuid.UUID]:
    """A deployment with a published endpoint and a gateway route that is on."""
    dep = InferenceDeployment(
        environment_id=environment.id,
        model_id=model.id,
        name=f"dep-{uuid.uuid4().hex[:12]}",
        spec_json={"service": {"alias": f"tiny-{uuid.uuid4().hex[:6]}"}},
        desired_state=DeploymentDesiredState.ACTIVE.value,
        phase=phase.value,
        phase_message="application DEPLOY_FAILED: Engine core initialization failed"
        if phase == DeploymentPhase.FAILED else None,
        generation=1,
        observed_generation=1,
        ready_replicas=ready,
        total_replicas=2,
    )
    dbsession.add(dep)
    await dbsession.flush()
    address = f"http://192.0.2.49:8000/faden-{dep.id}"
    dbsession.add(InferenceEndpoint(
        deployment_id=dep.id, name="openai", address=address, status=EndpointStatus.PUBLISHED.value,
    ))
    instance = uuid.uuid4()
    await dbsession.execute(
        text(
            "INSERT INTO llm_provider_instance (id, type, base_url, enabled, health_status, source_kind, source_id) "
            "VALUES (:id, 'vllm', :url, true, 'healthy', 'inference_deployment', :dep)"
        ),
        {"id": instance, "url": f"{address}/v1", "dep": dep.id},
    )
    await dbsession.flush()
    return dep, instance


async def _route(dbsession: AsyncSession, instance: uuid.UUID) -> tuple[bool, str]:
    row = (await dbsession.execute(
        text("SELECT enabled, health_status::text AS health FROM llm_provider_instance WHERE id = :id"),
        {"id": instance},
    )).one()
    return row.enabled, row.health


async def _unrouted(dbsession: AsyncSession, dep: InferenceDeployment) -> list[AuditEvent]:
    rows = await dbsession.execute(
        select(AuditEvent).where(AuditEvent.action == UNROUTED_ACTION, AuditEvent.target_id == str(dep.id))
    )
    return list(rows.scalars())


async def test_a_deployment_failed_and_routed_before_the_update_is_taken_out_of_routing(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cp = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:12]}", driver="ray")
    dbsession.add(cp)
    await dbsession.flush()
    environment = InferenceEnvironment(control_plane_id=cp.id, name=f"env-{uuid.uuid4().hex[:12]}")
    dbsession.add(environment)
    model = LLMModel(
        display_name="org/tiny-model", source=ModelSource.HUGGINGFACE, status=ModelStatus.AVAILABLE,
        hf_repo_id="org/tiny-model", hf_revision="main",
    )
    dbsession.add(model)
    await dbsession.flush()
    for statement in _GATEWAY_SCHEMA:
        await dbsession.execute(text(statement))
    # As an older release left it: failed, with the count it had while it served.
    failed, failed_route = await _deployment(dbsession, environment, model, DeploymentPhase.FAILED, ready=2)
    serving, serving_route = await _deployment(dbsession, environment, model, DeploymentPhase.RUNNING, ready=2)

    shared = _Shared(dbsession)
    app = SimpleNamespace(state=SimpleNamespace(
        db_session_factory=shared, llm_service=SimpleNamespace(gateway_sync=GatewaySyncService(shared)),
    ))
    run_pass = lifespan._run_inference_reconcile_pass  # noqa: SLF001 - the pass under test
    reconciled: list[Any] = []

    async def _reconcile(_session: Any, _factory: Any, _gateway: Any, env_ids: list[Any], dep_ids: list[Any]) -> None:
        reconciled.extend(dep_ids)

    async def _elsewhere(*_args: Any) -> None:
        return None

    # What a pass does besides: its own tests cover it, and here it would reach machines.
    monkeypatch.setattr(lifespan, "_reconcile_resources", _reconcile)
    monkeypatch.setattr(lifespan, "_follow_remote_runtimes", _elsewhere)
    monkeypatch.setattr(lifespan, "_follow_found_containers", _elsewhere)
    # The first pass of a process looks, even with the health checks switched off.
    monkeypatch.setattr(lifespan, "_failed_routes_looked_at", False)
    monkeypatch.setattr(lifespan, "_health_check_due", lambda: False)

    await run_pass(app)

    assert await _route(dbsession, failed_route) == (False, "unhealthy")
    events = await _unrouted(dbsession, failed)
    assert len(events) == 1
    assert json.loads(events[0].metadata_json) == {"deployment": failed.name, "instances": 1}
    assert events[0].actor_id is None
    # Routes only: the failed deployment is not applied again.
    assert failed.id not in reconciled
    await dbsession.refresh(failed)
    assert failed.phase == DeploymentPhase.FAILED.value
    # A serving deployment keeps its route, and nothing is recorded for it.
    assert await _route(dbsession, serving_route) == (True, "healthy")
    assert await _unrouted(dbsession, serving) == []

    # Later passes look only on the health interval.
    monkeypatch.setattr(lifespan, "_health_check_due", lambda: False)
    await dbsession.execute(
        text("UPDATE llm_provider_instance SET enabled = true, health_status = 'healthy' WHERE id = :id"),
        {"id": failed_route},
    )
    await run_pass(app)
    assert await _route(dbsession, failed_route) == (True, "healthy")

    # On it, the route is switched off again; one that is off already records nothing.
    monkeypatch.setattr(lifespan, "_health_check_due", lambda: True)
    await run_pass(app)
    assert await _route(dbsession, failed_route) == (False, "unhealthy")
    assert len(await _unrouted(dbsession, failed)) == 2
    await run_pass(app)
    assert len(await _unrouted(dbsession, failed)) == 2
