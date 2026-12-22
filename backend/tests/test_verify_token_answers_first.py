"""Asking for a verification token answers before anything is done for the address (ASVS 5.0 6.3.8).

As the password reset: the answer is 202 for every address, and the lookup and the token come after it.
An address with no active, unverified account costs the same token, which is thrown away.
"""

from __future__ import annotations

from typing import Any

import fastapi_users.manager
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Message, Receive, Scope, Send

from faden_backend.db.models.users import User, UserManager
from faden_backend.web.api.users import views
from tests.test_account_hardening import _person

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("who", ["unverified", "verified", "inactive", "nobody"])
async def test_the_answer_leaves_before_the_lookup_and_the_token(
    fastapi_app: FastAPI, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, who: str,
) -> None:
    user = await _person(dbsession)
    user.is_active = who != "inactive"
    user.is_verified = who == "verified"
    await dbsession.flush()
    email = "nobody@firma.local" if who == "nobody" else user.email
    order: list[str] = []
    looked_up, made = UserManager.get_by_email, fastapi_users.manager.generate_jwt

    async def look_up(self: UserManager, address: str) -> User:
        order.append("lookup")
        return await looked_up(self, address)

    def token(*args: Any, **kwargs: Any) -> str:
        order.append("token")
        return made(*args, **kwargs)

    monkeypatch.setattr(UserManager, "get_by_email", look_up)
    monkeypatch.setattr(fastapi_users.manager, "generate_jwt", token)
    monkeypatch.setattr(views, "generate_jwt", token)

    async def noted(scope: Scope, receive: Receive, send: Send) -> None:
        async def sending(message: Message) -> None:
            if message["type"] == "http.response.body" and not message.get("more_body"):
                order.append("answer")
            await send(message)

        await fastapi_app(scope, receive, sending)

    async with AsyncClient(transport=ASGITransport(app=noted), base_url="http://test") as client:
        sent = await client.post("/api/auth/request-verify-token", json={"email": email})
    assert sent.status_code == 202 and sent.content in (b"", b"null")
    assert order == ["answer", "lookup", "token"]


@pytest.mark.parametrize(("email", "status"), [("ada@firma.local", 202), ("not-an-address", 422)])
async def test_the_address_is_taken_as_accounts_are_made_with_it(
    client: AsyncClient, email: str, status: int,
) -> None:
    assert (await client.post("/api/auth/request-verify-token", json={"email": email})).status_code == status
