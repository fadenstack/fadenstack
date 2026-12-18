"""Serve listens on the network only where a cluster allows it (ASVS 5.0 V12.3.1).

Behind the head's model-TLS proxy, Serve binds the loopback address and the
gateway reaches it over mutual TLS. Where the proxy cannot be used, Serve used
to bind every interface in plain HTTP. It now does that only when a superuser
allowed an open listener for the cluster (``serve_open_listener``); otherwise
the deployment fails with the reason, before anything is sent to the machine.
Turning the setting on or off is recorded in the audit log.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import ControlPlaneDAO
from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.containers import AuditEvent
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.inference.drivers.ray import deployment as dep
from tests.test_model_traffic_attention import _cluster_with

API = "/api/inference"

#: One cluster per reason the proxy cannot be used, as ``_resolve`` sees it.
CASES: dict[str, dict[str, Any]] = {
    "switched_off": {"enabled": False, "pinned_host": None, "runtime_bundle": object(), "supported": True},
    "pinned_host": {"enabled": True, "pinned_host": "192.0.2.49", "runtime_bundle": object(), "supported": True},
    "host_path": {"enabled": True, "pinned_host": None, "runtime_bundle": None, "supported": True},
    "agent": {"enabled": True, "pinned_host": None, "runtime_bundle": object(), "supported": False},
}


def _facts(reason: str | None, config: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        environment=SimpleNamespace(config_json={"serve_http_port": 8010, **config}, address="10.100.0.2:6390"),
        head_host="192.0.2.49",
        spec_data={},
        model=SimpleNamespace(display_name="Qwen2.5-0.5B-Instruct"),
        model_tls=reason is None,
        model_tls_off=reason,
        serve_host_refused=False,
    )


def _options(facts: SimpleNamespace) -> dict[str, Any]:
    manager = dep.RayDeploymentManager.__new__(dep.RayDeploymentManager)
    return manager._serve_options(facts)  # noqa: SLF001


@pytest.mark.parametrize("reason", list(CASES))
def test_each_reason_is_named(reason: str) -> None:
    assert dep.model_tls_off_reason(**CASES[reason]) == reason


def test_with_everything_in_place_serve_goes_behind_the_proxy() -> None:
    assert dep.model_tls_off_reason(enabled=True, pinned_host=None, runtime_bundle=object(), supported=True) is None
    options = _options(_facts(None, {}))
    assert options["http_options"] == {"host": "127.0.0.1", "port": 28010}


@pytest.mark.parametrize("reason", list(CASES))
def test_without_the_proxy_serve_stays_off_the_network_unless_allowed(reason: str) -> None:
    config = {"serve_http_host": "192.0.2.49"} if reason == "pinned_host" else {}
    with pytest.raises(dep.ServeListenerRefusedError) as refused:
        _options(_facts(reason, config))
    assert refused.value.reason == reason
    assert "serve_open_listener" in str(refused.value)

    options = _options(_facts(reason, {**config, "serve_open_listener": True}))
    assert options["http_options"]["host"] == config.get("serve_http_host", "0.0.0.0")  # noqa: S104


def test_a_loopback_pin_needs_no_permission() -> None:
    options = _options(_facts("pinned_host", {"serve_http_host": "127.0.0.1"}))
    assert options["http_options"]["host"] == "127.0.0.1"


async def _user(dbsession: AsyncSession, fastapi_app: FastAPI, *, superuser: bool) -> User:
    rbac = RbacDAO(dbsession)
    await rbac.seed_defaults()
    user = User(
        email=f"cluster-{uuid.uuid4().hex}@test.local", hashed_password="x",  # noqa: S106
        is_verified=True, is_active=True, is_superuser=superuser,
    )
    dbsession.add(user)
    await dbsession.flush()
    if not superuser:
        await rbac.assign_role(user.id, (await rbac.get_role_by_name("operator")).id)
    fastapi_app.dependency_overrides[current_active_user] = lambda: user
    return user


async def _events(dbsession: AsyncSession, env_id: str) -> list[AuditEvent]:
    return list((await dbsession.execute(
        select(AuditEvent)
        .where(AuditEvent.action == "inference.serve_open_listener", AuditEvent.target_id == env_id)
        .order_by(AuditEvent.seq)
    )).scalars().all())


async def test_only_a_superuser_allows_an_open_listener(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    await _user(dbsession, fastapi_app, superuser=False)
    cp = await ControlPlaneDAO(dbsession).create(name="cp-open", driver="ray")
    await dbsession.flush()

    refused = await client.post(f"{API}/environments", json={
        "control_plane_id": str(cp.id), "name": "open-1", "config": {"serve_open_listener": True},
    })
    assert refused.status_code == 403, refused.text

    created = await client.post(f"{API}/environments", json={"control_plane_id": str(cp.id), "name": "open-2"})
    assert created.status_code == 201, created.text
    env_id = created.json()["id"]
    refused = await client.patch(f"{API}/environments/{env_id}", json={"config": {"serve_open_listener": True}})
    assert refused.status_code == 403, refused.text
    assert await _events(dbsession, env_id) == []


async def test_turning_it_on_and_off_is_recorded(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    admin = await _user(dbsession, fastapi_app, superuser=True)
    cp = await ControlPlaneDAO(dbsession).create(name="cp-audit", driver="ray")
    await dbsession.flush()
    created = await client.post(f"{API}/environments", json={"control_plane_id": str(cp.id), "name": "audit-1"})
    env_id = created.json()["id"]

    on = await client.patch(f"{API}/environments/{env_id}", json={"config": {"serve_open_listener": True}})
    assert on.status_code == 200, on.text
    same = await client.patch(f"{API}/environments/{env_id}", json={"config": {"serve_open_listener": True}})
    assert same.status_code == 200, same.text
    off = await client.patch(f"{API}/environments/{env_id}", json={"config": {"serve_open_listener": False}})
    assert off.status_code == 200, off.text

    events = await _events(dbsession, env_id)
    assert [json.loads(e.metadata_json)["open_listener"] for e in events] == [True, False]
    assert events[0].severity == "high" and events[0].actor_id == admin.id


async def test_the_cluster_says_how_many_models_answer_without_mutual_tls(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    """A Serve that listened before (or was taken over) is flagged, not restarted."""
    await _user(dbsession, fastapi_app, superuser=False)
    plain = await _cluster_with(dbsession, {"base_url": "http://192.0.2.49:8010/a/v1", "model_tls_pending": True})
    behind = await _cluster_with(dbsession, {"base_url": "https://192.0.2.49:8010/b/v1", "machine_tls": True})

    listed = await client.get(f"{API}/environments")
    assert listed.status_code == 200, listed.text
    counts = {e["id"]: e["open_models"] for e in listed.json()}
    assert counts[str(plain.id)] == 1 and counts[str(behind.id)] == 0
    assert (await client.get(f"{API}/environments/{plain.id}")).json()["open_models"] == 1
