"""A forgotten password can be reset at any address an account is made with.

Accounts are made with any address their organisation uses, including special-use domains such as
``firma.local`` (common for internal mail) or ``.test``; the reset route used to check the address as an
internet address and refused those with a 422, so those people could never reset their password. The answer
stays the same whether or not an account has the address (ASVS 5.0 6.3.8).
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi_users.password import PasswordHelper
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from starlette.types import Message, Receive, Scope, Send

from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.notifications import NotificationOutbox
from faden_backend.db.models.users import User, UserManager
from tests.conftest import RecordingMailSender
from tests.test_account_hardening import _person

pytestmark = pytest.mark.anyio


async def _resets(db: AsyncSession, to: str) -> list[NotificationOutbox]:
    return list((await db.execute(select(NotificationOutbox).where(
        NotificationOutbox.kind == "password_reset", NotificationOutbox.payload_json["to_email"].astext == to,
    ))).scalars())


@pytest.mark.parametrize("domain", ["firma.local", "corp.test", "intranet.internal", "localhost"])
async def test_a_special_use_domain_gets_its_reset_mail(
    client: AsyncClient, dbsession: AsyncSession, mail_on: RecordingMailSender, domain: str,
) -> None:
    user = await _person(dbsession)
    user.email = f"{user.email.split('@')[0]}@{domain}"
    await dbsession.flush()
    sent = await client.post("/api/auth/forgot-password", json={"email": user.email})
    assert sent.status_code == 202, sent.text
    assert len(await _resets(dbsession, user.email)) == 1


async def test_the_address_is_found_whatever_its_case(
    client: AsyncClient, dbsession: AsyncSession, mail_on: RecordingMailSender,
) -> None:
    user = await _person(dbsession)
    user.email = "Ada.Lovelace@Firma.Local"
    await dbsession.flush()
    assert (await client.post("/api/auth/forgot-password", json={"email": "ada.lovelace@firma.local"})).status_code == 202
    assert len(await _resets(dbsession, user.email)) == 1


async def test_an_unknown_address_gets_the_same_answer_and_no_mail(
    client: AsyncClient, dbsession: AsyncSession, mail_on: RecordingMailSender,
) -> None:
    sent = await client.post("/api/auth/forgot-password", json={"email": "nobody@firma.local"})
    assert sent.status_code == 202 and sent.content in (b"", b"null")
    assert await _resets(dbsession, "nobody@firma.local") == []


@pytest.mark.parametrize("email", ["not-an-address", "ada@", "@firma.local", "ada lovelace@firma.local",
                                   "a@b@firma.local", "x" * 330 + "@firma.local"])
async def test_what_is_no_address_is_refused(client: AsyncClient, email: str) -> None:
    assert (await client.post("/api/auth/forgot-password", json={"email": email})).status_code == 422


# ── The answer comes first ──────────────────────────────────────────────


@pytest.mark.parametrize("who", ["active", "inactive", "nobody"])
async def test_the_answer_leaves_before_anything_is_done_for_the_address(
    fastapi_app: FastAPI, dbsession: AsyncSession, mail_on: RecordingMailSender,
    monkeypatch: pytest.MonkeyPatch, who: str,
) -> None:
    """An active account costs a hash and writes; any other address none. Both after the answer (ASVS 5.0 6.3.8)."""
    user = await _person(dbsession)
    user.is_active = who != "inactive"
    await dbsession.flush()
    email = "nobody@firma.local" if who == "nobody" else user.email
    order: list[str] = []
    looked_up, hashed = UserManager.get_by_email, PasswordHelper.hash

    async def look_up(self: UserManager, address: str) -> User:
        order.append("lookup")
        return await looked_up(self, address)

    def hash_(self: PasswordHelper, value: str) -> str:
        order.append("hash")
        return hashed(self, value)

    monkeypatch.setattr(UserManager, "get_by_email", look_up)
    monkeypatch.setattr(PasswordHelper, "hash", hash_)

    async def noted(scope: Scope, receive: Receive, send: Send) -> None:
        async def sending(message: Message) -> None:
            if message["type"] == "http.response.body" and not message.get("more_body"):
                order.append("answer")
            await send(message)

        await fastapi_app(scope, receive, sending)

    async with AsyncClient(transport=ASGITransport(app=noted), base_url="http://test") as client:
        sent = await client.post("/api/auth/forgot-password", json={"email": email})
    assert sent.status_code == 202
    assert order == (["answer", "lookup", "hash"] if who == "active" else ["answer", "lookup"])
    assert len(await _resets(dbsession, email)) == (1 if who == "active" else 0)


async def test_the_link_written_after_the_answer_is_committed(
    fastapi_app: FastAPI, _engine: AsyncEngine, mail_on: RecordingMailSender,
) -> None:
    """With the request's own session, as in a running server: what comes after the answer is kept."""
    factory = async_sessionmaker(_engine, expire_on_commit=False)
    async with factory() as session:
        user = await _person(session)
        await session.commit()
    fastapi_app.dependency_overrides.pop(get_db_session, None)
    fastapi_app.state.db_session_factory = factory
    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as client:
        assert (await client.post("/api/auth/forgot-password", json={"email": user.email})).status_code == 202
    async with factory() as session:
        assert len(await _resets(session, user.email)) == 1
