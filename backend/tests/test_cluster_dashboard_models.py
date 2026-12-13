"""A Ray cluster's dashboard and cards show each model on its own.

A cluster runs several models, and three things treated it as one:

  * **The model list.** The dashboard listed the ``model_name`` values of the
    generation counter. Ray creates a counter only when it first goes up, so a
    model that had not served yet was not offered at all (.22, ``dgx-pair``:
    four models running, two listed).
  * **The panels.** No expression grouped by model, so with **All** chosen the
    27B's and the 14B's tokens per second were one line. The zero-guard's
    witness had no model filter either: while one model served, another's
    guarded figures read 0 rather than "No data".
  * **The deployment page's cards** asked for the whole cluster, where the
    providers page already asked for the provider's own model.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import EndpointDAO
from faden_backend.db.models.inference import (
    DeploymentDesiredState,
    DeploymentPhase,
    EndpointStatus,
    InferenceControlPlane,
    InferenceDeployment,
    InferenceEnvironment,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.services.inference import reconciliation
from faden_backend.services.inference.served_models import cluster_served_models
from faden_backend.services.llm import monitoring
from faden_backend.services.llm.monitoring import (
    MonitoringProvisioner,
    dashboard_uid_for,
)
from faden_backend.settings import settings

pytestmark = pytest.mark.anyio()

BIG = "Qwen3.8-27B-FP8"  # the dot must survive: Ray's deployment name turns it into "_"
SMALL = "Qwen3-4B"  # has never served: no vLLM counter exists for it yet

#: Every aggregation, with its ``by (...)`` clause if it has one.
_AGGREGATION = re.compile(r"\b(sum|avg)\s*(?:by\s*\(([^)]*)\)\s*)?\(")
#: The zero-guard's witness, as ``_zero_when_idle`` and the template write it
#: (not the "0 *" inside "100 *").
_WITNESS = re.compile(
    r"(?<![0-9])0 \* sum(?: by \([^)]*\) )?\(rate\("
    r'\{__name__=~"vllm:generation_tokens_total\|ray_vllm_generation_tokens_total"[^}]*\}\[5m\]\)\)'
)
_ZERO = re.compile(r"(?<![0-9])0 \* ")


def _prov(tmp_path: Path) -> MonitoringProvisioner:
    (tmp_path / "targets.json").write_text("[]", encoding="utf-8")
    (tmp_path / "dash").mkdir(exist_ok=True)
    return MonitoringProvisioner(
        targets_file=str(tmp_path / "targets.json"), dashboard_dir=str(tmp_path / "dash")
    )


def _dashboard(tmp_path: Path, uid_of: uuid.UUID) -> dict[str, Any]:
    path = tmp_path / "dash" / f"{dashboard_uid_for(uid_of)}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _variable(dashboard: dict[str, Any], name: str) -> dict[str, Any]:
    return next(v for v in dashboard["templating"]["list"] if v["name"] == name)


def _targets(dashboard: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return [(p, t) for p in dashboard["panels"] for t in (p.get("targets") or [])]


async def _cluster_dashboard(tmp_path: Path, models: list[str] | None) -> dict[str, Any]:
    env_id = uuid.uuid4()
    await _prov(tmp_path).provision_environment(
        environment_id=env_id, environment_name="dgx-pair", models=models
    )
    return _dashboard(tmp_path, env_id)


# ── the dashboard ────────────────────────────────────────────────────────


async def test_a_cluster_dashboard_offers_every_model_core_runs(tmp_path: Path) -> None:
    model = _variable(await _cluster_dashboard(tmp_path, [BIG, SMALL]), "model")

    assert model["type"] == "custom", "the list comes from core, not from the counters"
    assert model["query"] == f"{SMALL},{BIG}", "sorted, the dot unchanged"
    assert [o["value"] for o in model["options"]] == ["$__all", SMALL, BIG]
    assert model["includeAll"] is True
    assert model["multi"] is True
    assert model["allValue"] == ".*", "All must not filter on a list that may lag"


async def test_a_comma_in_a_name_stays_one_name(tmp_path: Path) -> None:
    model = _variable(await _cluster_dashboard(tmp_path, ["a,b", "c"]), "model")

    assert model["query"] == "a\\,b,c"
    assert [o["value"] for o in model["options"]] == ["$__all", "a,b", "c"]


async def test_every_panel_draws_one_line_per_model(tmp_path: Path) -> None:
    dashboard = await _cluster_dashboard(tmp_path, [BIG, SMALL])
    per_model = [(p, t) for p, t in _targets(dashboard) if "$model" in t["expr"]]

    assert len(per_model) == 44
    for panel, target in per_model:
        aggregations = _AGGREGATION.findall(target["expr"])
        assert aggregations, target["expr"]
        for _, by in aggregations:
            assert "model_name" in by, f"{panel['title']}: {target['expr']}"
        assert "{{model_name}}" in target["legendFormat"], panel["title"]


async def test_only_the_cluster_wide_panels_ignore_the_model(tmp_path: Path) -> None:
    """Ray counts HTTP requests and replicas without a model name."""
    dashboard = await _cluster_dashboard(tmp_path, [BIG, SMALL])

    assert {p["title"] for p, t in _targets(dashboard) if "$model" not in t["expr"]} == {
        "Request & HTTP rate",
        "Replicas",
    }


async def test_the_zero_guard_answers_for_each_model_on_its_own(tmp_path: Path) -> None:
    """Zero only for a model whose own engine is publishing."""
    dashboard = await _cluster_dashboard(tmp_path, [BIG, SMALL])

    guarded = 0
    for panel, target in _targets(dashboard):
        if "$model" not in target["expr"]:
            continue
        witnesses = _WITNESS.findall(target["expr"])
        assert len(witnesses) == len(_ZERO.findall(target["expr"])), target["expr"]
        for witness in witnesses:
            guarded += 1
            assert witness.startswith("0 * sum by (model_name) ("), panel["title"]
            assert 'model_name=~"$model",engine=~"$engine"' in witness, panel["title"]
    assert guarded == 17


async def test_a_model_that_has_not_served_shows_under_replicas(tmp_path: Path) -> None:
    dashboard = await _cluster_dashboard(tmp_path, [BIG, SMALL])
    replicas = next(p for p in dashboard["panels"] if p["title"] == "Replicas")

    (target,) = replicas["targets"]
    assert target["expr"] == (
        "sum by (deployment) (ray_serve_deployment_replica_healthy"
        '{runtime_name="dgx-pair",deployment=~"LLMServer:.*"})'
    )
    assert target["legendFormat"] == "{{deployment}}"


async def test_a_cluster_whose_list_cannot_be_read_keeps_the_templates(tmp_path: Path) -> None:
    dashboard = await _cluster_dashboard(tmp_path, None)

    assert _variable(dashboard, "model")["type"] == "query"
    assert any(p["title"] == "Replicas" for p in dashboard["panels"])


async def test_a_single_runtime_keeps_its_own_list_and_has_no_replicas(tmp_path: Path) -> None:
    """One container, one model that serves: the counter lists it."""
    _, dashboard = _prov(tmp_path)._render_dashboard(
        runtime_id=uuid.uuid4(), title="vLLM", runtime_name="qwen", instance="host:8000"
    )

    model = _variable(dashboard, "model")
    assert model["type"] == "query"
    assert "label_values(" in model["query"]
    assert all(p["title"] != "Replicas" for p in dashboard["panels"])
    assert "__RUNTIME_NAME__" not in json.dumps(dashboard)


# ── the cluster's models, from core ──────────────────────────────────────


async def _cluster(session: AsyncSession, **env: Any) -> InferenceEnvironment:
    control_plane = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:8]}", driver="ray")
    session.add(control_plane)
    await session.flush()
    environment = InferenceEnvironment(
        control_plane_id=control_plane.id,
        name=f"env-{uuid.uuid4().hex[:8]}",
        desired_state="running",
        **env,
    )
    session.add(environment)
    await session.flush()
    return environment


async def _deploy(
    session: AsyncSession,
    environment: InferenceEnvironment,
    served: str | None,
    *,
    desired: str = DeploymentDesiredState.ACTIVE.value,
    endpoints: tuple[str, ...] = ("openai",),
) -> InferenceDeployment:
    model = LLMModel(
        display_name=served or "unpublished",
        source=ModelSource.HUGGINGFACE,
        status=ModelStatus.AVAILABLE,
        hf_repo_id=f"org/{uuid.uuid4().hex[:8]}",
        hf_revision="main",
    )
    session.add(model)
    await session.flush()
    deployment = InferenceDeployment(
        environment_id=environment.id,
        model_id=model.id,
        name=f"dep-{uuid.uuid4().hex[:8]}",
        spec_json={},
        phase=DeploymentPhase.RUNNING.value,
        desired_state=desired,
        ready_replicas=1,
        total_replicas=1,
    )
    session.add(deployment)
    await session.flush()
    for name in endpoints:
        endpoint = await EndpointDAO(session).create(
            deployment.id,
            name=name,
            address="http://192.0.2.71:8000/faden-app",
            path="/v1",
            status=EndpointStatus.PUBLISHED,
        )
        # The gateway's endpoint names the model; another one may not agree.
        endpoint.published_json = {"model": served if name == "openai" else "not-this-one"}
    await session.flush()
    return deployment


async def test_the_list_is_the_models_the_cluster_should_run(dbsession: AsyncSession) -> None:
    cluster = await _cluster(dbsession)
    await _deploy(dbsession, cluster, BIG)
    await _deploy(dbsession, cluster, SMALL, endpoints=("metrics", "openai"))
    await _deploy(dbsession, cluster, "Qwen3-8B", desired=DeploymentDesiredState.STOPPED.value)
    await _deploy(dbsession, cluster, "Qwen3-1.7B", desired=DeploymentDesiredState.DELETED.value)
    await _deploy(dbsession, cluster, None, endpoints=())  # not published yet
    await _deploy(dbsession, await _cluster(dbsession), "Qwen3-14B")  # another cluster's

    assert await cluster_served_models(dbsession, cluster.id) == [SMALL, BIG]


async def test_a_reconcile_follows_the_deployments(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    rendered: list[list[str] | None] = []

    class _Provisioner:
        async def sync_ray_targets(self, **_: Any) -> int:
            return 1

        async def provision_environment(self, **kwargs: Any) -> str:
            rendered.append(kwargs.get("models"))
            return "/grafana/d/x"

    class _Driver:
        async def _scrape_targets(self, *_: Any) -> list[SimpleNamespace]:
            return [SimpleNamespace(address="10.0.0.1", port=1)]

    monkeypatch.setattr(monitoring, "get_monitoring_provisioner", _Provisioner)
    monkeypatch.setattr(reconciliation.registry, "get", lambda _name: _Driver)
    cluster = await _cluster(
        dbsession,
        status="ready",
        observed_status_json={"cluster": {"metrics": {"targets": [{"address": "x", "port": 1}]}}},
    )
    context = SimpleNamespace(session=dbsession)

    big = await _deploy(dbsession, cluster, BIG)
    await reconciliation._sync_prometheus_targets(context, cluster)
    await _deploy(dbsession, cluster, SMALL)
    await reconciliation._sync_prometheus_targets(context, cluster)
    big.desired_state = DeploymentDesiredState.DELETED.value
    await dbsession.flush()
    await reconciliation._sync_prometheus_targets(context, cluster)

    assert rendered == [[BIG], [SMALL, BIG], [SMALL]]


async def test_a_restart_renders_the_clusters_list_too(dbsession: AsyncSession, tmp_path: Path) -> None:
    cluster = await _cluster(dbsession)
    await _deploy(dbsession, cluster, BIG)
    await _deploy(dbsession, cluster, SMALL)

    await _prov(tmp_path).rebuild_all(dbsession)

    model = _variable(_dashboard(tmp_path, cluster.id), "model")
    assert model["query"] == f"{SMALL},{BIG}"


# ── the deployment page's cards ──────────────────────────────────────────


async def _sign_in(dbsession: AsyncSession, fastapi_app: Any) -> None:
    from faden_backend.db.dao.rbac_dao import RbacDAO
    from faden_backend.db.models.users import User, current_active_user

    rbac = RbacDAO(dbsession)
    await rbac.seed_defaults()
    admin = User(
        email=f"admin-{uuid.uuid4().hex}@test.local",
        hashed_password="x",
        is_verified=True,
        is_active=True,
        is_superuser=False,
    )
    dbsession.add(admin)
    await dbsession.flush()
    await rbac.assign_role(admin.id, (await rbac.get_role_by_name("admin")).id)
    fastapi_app.dependency_overrides[current_active_user] = lambda: admin


async def test_the_deployment_cards_are_that_deployments_model(
    client: Any, fastapi_app: Any, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "llm_monitoring_enabled", True)  # off by default
    await _sign_in(dbsession, fastapi_app)
    cluster = await _cluster(dbsession)
    await _deploy(dbsession, cluster, BIG)
    small = await _deploy(dbsession, cluster, SMALL)
    await dbsession.commit()

    asked: list[str] = []

    async def fake_prometheus(self: MonitoringProvisioner, expr: str) -> float:
        asked.append(expr)
        return 1.0

    monkeypatch.setattr(MonitoringProvisioner, "_prom_query", fake_prometheus)

    response = await client.get(f"/api/inference/deployments/{small.id}/monitoring-stats")

    assert response.status_code == 200
    body = response.json()
    assert body["stale"] is False
    assert f"var-model={SMALL}" in body["dashboard_url"]
    assert dashboard_uid_for(cluster.id) in body["dashboard_url"]
    assert asked
    for expr in asked:
        assert f'runtime_name="{cluster.name}",model_name="{SMALL}"' in expr, expr
        assert BIG not in expr
