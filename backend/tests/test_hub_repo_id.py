"""A model download takes a Hugging Face repository id, ``owner/name``, and nothing else.

Checked when the request arrives, before a model record or a download job
exists, and again in the service every download path goes through
(ASVS 5.0 V2.2.1).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.llm import LLMModel
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.llm.gateway_sync import GatewaySyncService
from faden_backend.services.llm.hub_repo import is_hub_repo_id
from faden_backend.services.llm.service import LLMService
from faden_backend.web.api.llm.dependencies import get_llm_service

FINE = [
    "Qwen/Qwen3-8B",
    "Qwen/Qwen3-Embedding-0.6B",
    "nvidia/Qwen3.8-Flash-Next-NVFP4",
    "Tongyi-MAI/Z-Image-Turbo",
    "openai-community/gpt2",
    "some_org/_private_name_",
    "a/b",
]
REFUSED = [
    "",
    "gpt2",
    "s3://bucket/model",
    "gs://bucket/model",
    "https://huggingface.co/Qwen/Qwen3-8B",
    "hf://Qwen/Qwen3-8B",
    "/srv/models/qwen",
    "../../etc",
    "Qwen/../x",
    "Qwen/..",
    "./x",
    "Qwen/Qwen3-8B/extra",
    "Qwen\\Qwen3-8B",
    "Qwen/Qwen3--8B",
    "Qwen/Qwen3-8B.git",
    "Qwen/-x",
    "Qwen/x-",
    "Qwen/.x",
    "Qwen/Qwen3 8B",
    "Qwen/Qwen3-8B\n",
    "Qwen/Qwén3",
    "Qwen/" + "x" * 97,
    None,
    42,
]


@pytest.mark.parametrize("repo", FINE)
def test_hub_repo_ids_pass(repo: str) -> None:
    assert is_hub_repo_id(repo)


@pytest.mark.parametrize("repo", REFUSED)
def test_anything_else_is_refused(repo: object) -> None:
    assert not is_hub_repo_id(repo)


async def test_the_service_refuses_before_anything_is_recorded() -> None:
    class _Nothing:
        async def find_by_repo(self, *_a: object, **_k: object) -> None:
            raise AssertionError("looked up a refused id")

        async def create(self, *_a: object, **_k: object) -> None:
            raise AssertionError("recorded a refused id")

    with pytest.raises(ValueError, match="owner/name"):
        await LLMService(docker=None).start_download(  # type: ignore[arg-type]
            _Nothing(), _Nothing(), hf_repo_id="s3://bucket/model",  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("repo", ["s3://bucket/model", "../../etc", "gpt2", "Qwen/Qwen3-8B/extra"])
async def test_the_download_route_refuses_before_a_record_exists(
    repo: str, client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession,
) -> None:
    superuser = User(
        id=uuid.uuid4(), email=f"su-{uuid.uuid4().hex}@test.local", hashed_password="x",  # noqa: S106 - a test user that never signs in
        is_active=True, is_verified=True, is_superuser=True,
    )
    dbsession.add(superuser)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    service = LLMService(SimpleNamespace(), gateway_sync=GatewaySyncService(None))  # type: ignore[arg-type]
    fastapi_app.dependency_overrides[get_llm_service] = lambda: service
    before = await dbsession.scalar(select(func.count()).select_from(LLMModel))

    resp = await client.post("/api/llm/models/download", json={"hf_repo_id": repo})

    assert resp.status_code == 422, resp.text
    assert "owner/name" in resp.text
    assert await dbsession.scalar(select(func.count()).select_from(LLMModel)) == before
