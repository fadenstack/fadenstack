"""An enrollment token enrols one machine, also when two joins race with it.

The token used to be read (``used_at IS NULL``) and marked used only after the
machine was provisioned, so two joins with one token could both pass the read
and both enrol. It is now claimed in one conditional update before anything is
provisioned (``NodeControlDAO.claim_enrollment_token``): a second join waits
for the first and is then refused. A join that fails gives the token back.
ASVS 5.0 V15.4.2.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.node_control import InfraNode, InfraNodeEnrollmentToken
from faden_backend.db.models.system_settings import InfraAgent
from faden_backend.services.nodes.service import NodeControlService
from faden_backend.settings import settings

pytestmark = pytest.mark.anyio()


def _service(session: AsyncSession) -> NodeControlService:
    return NodeControlService(
        NodeControlDAO(session),
        pepper=settings.machine_pepper,
        enrollment_ttl_minutes=60,
        default_command_timeout_sec=60,
    )


async def _enrol(session: AsyncSession, token: str, agent_id: str) -> dict[str, Any]:
    return await _service(session).enroll_node(
        enrollment_token=token,
        agent_id=agent_id,
        host="192.0.2.30",
        capabilities={"machine": "x86_64", "gpu_count": 0},
        version="0.3.0",
    )


def _agents() -> list[str]:
    return [f"once-{uuid.uuid4().hex[:8]}" for _ in range(2)]


async def test_a_token_enrols_one_machine(dbsession: AsyncSession) -> None:
    token = await _service(dbsession).create_enrollment_token(issued_by=None, note=None)
    first, second = _agents()
    enrolled = await _enrol(dbsession, token["token"], first)
    with pytest.raises(PermissionError):
        await _enrol(dbsession, token["token"], second)

    row = await dbsession.get(InfraNodeEnrollmentToken, uuid.UUID(token["id"]))
    assert row is not None
    await dbsession.refresh(row)
    assert row.used_at is not None
    assert str(row.used_by_node_id) == enrolled["node_id"]
    assert (await dbsession.execute(select(InfraNode).where(InfraNode.agent_id == second))).first() is None


async def test_an_expired_token_enrols_nothing(dbsession: AsyncSession) -> None:
    token = await _service(dbsession).create_enrollment_token(issued_by=None, note=None)
    row = await dbsession.get(InfraNodeEnrollmentToken, uuid.UUID(token["id"]))
    assert row is not None
    row.expires_at = datetime.now(tz=UTC) - timedelta(seconds=1)
    await dbsession.flush()
    with pytest.raises(PermissionError):
        await _enrol(dbsession, token["token"], _agents()[0])


async def test_the_enrol_route_refuses_a_used_token(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession,
) -> None:
    token = await _service(dbsession).create_enrollment_token(issued_by=None, note=None)
    url = fastapi_app.url_path_for("system_node_enroll")
    first, second = _agents()
    body = {"enrollment_token": token["token"], "agent_id": first, "host": "192.0.2.31"}
    assert (await client.post(url, json=body)).status_code == 200
    again = await client.post(url, json={**body, "agent_id": second})
    assert again.status_code == 401, again.text


# ── two joins with one token (two real connections) ──


async def _committed_token(maker: async_sessionmaker[AsyncSession]) -> tuple[str, uuid.UUID]:
    async with maker() as setup:
        token = await _service(setup).create_enrollment_token(issued_by=None, note=None)
        await setup.commit()
        return token["token"], uuid.UUID(token["id"])


async def _drop(maker: async_sessionmaker[AsyncSession], token_id: uuid.UUID, agents: list[str]) -> None:
    async with maker() as cleanup:
        await cleanup.execute(delete(InfraNodeEnrollmentToken).where(InfraNodeEnrollmentToken.id == token_id))
        await cleanup.execute(delete(InfraNode).where(InfraNode.agent_id.in_(agents)))
        await cleanup.execute(delete(InfraAgent).where(InfraAgent.id.in_(agents)))
        await cleanup.commit()


async def test_two_joins_racing_with_one_token_enrol_one_machine(_engine: AsyncEngine) -> None:
    maker = async_sessionmaker(_engine, expire_on_commit=False)
    plain, token_id = await _committed_token(maker)
    agents = _agents()
    first, second = maker(), maker()
    try:
        await _enrol(first, plain, agents[0])
        racing = asyncio.create_task(_enrol(second, plain, agents[1]))
        await asyncio.sleep(0.5)
        assert not racing.done(), "the second join must wait for the token row the first holds"

        await first.commit()
        with pytest.raises(PermissionError):
            await asyncio.wait_for(racing, timeout=10)
        async with maker() as check:
            joined = await check.execute(select(InfraNode.agent_id).where(InfraNode.agent_id.in_(agents)))
            assert joined.scalars().all() == [agents[0]]
    finally:
        for session in (first, second):
            await session.rollback()
            await session.close()
        await _drop(maker, token_id, agents)


async def test_a_join_that_fails_gives_the_token_back(_engine: AsyncEngine) -> None:
    maker = async_sessionmaker(_engine, expire_on_commit=False)
    plain, token_id = await _committed_token(maker)
    agents = _agents()
    first, second = maker(), maker()
    try:
        await _enrol(first, plain, agents[0])
        racing = asyncio.create_task(_enrol(second, plain, agents[1]))
        await asyncio.sleep(0.5)
        assert not racing.done(), "the second join must wait for the token row the first holds"

        await first.rollback()
        enrolled = await asyncio.wait_for(racing, timeout=10)
        await second.commit()
        async with maker() as check:
            row = await check.get(InfraNodeEnrollmentToken, token_id)
            assert row is not None
            assert str(row.used_by_node_id) == enrolled["node_id"]
    finally:
        for session in (first, second):
            await session.rollback()
            await session.close()
        await _drop(maker, token_id, agents)
