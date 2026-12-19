"""A deployment loads its model from the machine's model store or the Hub, never from a store address.

Ray Serve LLM reads a ``model_source`` with a scheme (``s3://``, ``gs://``,
``abfss://``, ``azure://``, or a ``pyarrow-`` one) as a cloud store and
downloads from it with its own clients. Refused for every role, superusers
too, at save and again when the deployment compiles, whatever the source was
resolved from (ASVS 5.0 V13.2.4).
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.inference.drivers.ray import compiler
from tests.test_engine_settings_guard import _cluster
from tests.test_inference_api import API, good_spec, make_model

ADDRESSES = [
    "s3://bucket/model",
    "S3://Bucket/Model",
    "gs://bucket/model",
    "abfss://container@account.dfs.core.windows.net/model",
    "azure://container/model",
    "pyarrow-s3://bucket/model",
    "pyarrow-gs://bucket/model",
    "http://203.0.113.9/model",
    "file:///etc/model",
    " hf://owner/name",
]
FINE = ["Qwen/Qwen3-0.6B", "/srv/models/qwen3", "qwen3"]


def _remote(path: str | None) -> dict:
    return good_spec(artifacts={"source": "remote", "root_path": path})


@pytest.mark.parametrize("address", ADDRESSES)
def test_a_store_address_is_refused_in_the_spec(address: str) -> None:
    assert compiler.is_store_address(address)
    for source in ("remote", "local_path", "sync"):
        spec = compiler.parse_inference_deployment_spec(
            good_spec(artifacts={"source": source, "root_path": address}),
        )
        with pytest.raises(compiler.DeploymentValidationError, match="store address"):
            compiler.validate_spec(spec)


@pytest.mark.parametrize("address", ADDRESSES)
def test_a_store_address_is_refused_from_the_model_record(address: str) -> None:
    """A source resolved from the model's record, not the spec, is checked too."""
    for repo, name in ((address, "m"), (None, address)):
        with pytest.raises(compiler.DeploymentValidationError, match="store address"):
            compiler.compile_deployment(
                spec_data=good_spec(), model_display_name=name, model_source="hf", hf_repo_id=repo,
            )


@pytest.mark.parametrize("source", FINE)
def test_a_hub_repo_or_a_local_path_compiles(source: str) -> None:
    assert not compiler.is_store_address(source)
    doc = compiler.compile_deployment(spec_data=_remote(source), model_display_name="m", model_source="hf")
    assert doc["llm_configs"][0]["model_loading_config"]["model_source"] == source


async def test_a_superuser_cannot_save_a_store_address(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    superuser = User(
        email=f"su-{uuid.uuid4().hex}@test.local", hashed_password="x",  # noqa: S106 - a test user that never signs in
        is_verified=True, is_active=True, is_superuser=True,
    )
    dbsession.add(superuser)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    env = await _cluster(dbsession, f"store-{uuid.uuid4().hex[:8]}")
    model_id = await make_model(dbsession)

    refused = await client.post(f"{API}/deployments", json={
        "environment_id": str(env.id), "model_id": str(model_id), "name": "dep-store",
        "spec": _remote("gs://bucket/model"),
    })
    assert refused.status_code == 409, refused.text
    assert "store address" in refused.text

    created = await client.post(f"{API}/deployments", json={
        "environment_id": str(env.id), "model_id": str(model_id), "name": "dep-hub",
        "spec": _remote("Qwen/Qwen3-0.6B"),
    })
    assert created.status_code == 201, created.text
    patched = await client.patch(
        f"{API}/deployments/{created.json()['id']}", json={"spec": _remote("pyarrow-s3://bucket/model")},
    )
    assert patched.status_code == 409, patched.text
    assert "store address" in patched.text
