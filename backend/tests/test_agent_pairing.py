"""Signing an app in by pairing (RFC 8628): the app shows a code, a person approves it in the console.

The app starts a pairing without signing in and polls with its pairing code; the person looks the user code
up, approves or denies it; the app gets the approving person's agent tokens once. Wrong codes are limited
per person and per address, starting per address. Neither code is stored in the clear or logged.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import ipaddress
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from loguru import logger as loguru_logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.models.agents import (
    AgentPairing,
    AgentPairingAgent,
    AgentPairingFailure,
    AgentPairingStatus,
    AgentRefreshToken,
)
from faden_backend.db.models.containers import AuditEvent
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.agents import pairing
from faden_backend.services.llm import runtime_network
from faden_backend.settings import settings

BASE = "/api/agent-tokens"
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "faden_backend" / "db" / "migrations" / "versions" / "2026-11-12-09-00_p41r1ng.py"
)
MIGRATION_AGENTS = MIGRATION.with_name("2026-11-12-15-00_p41r4gs.py")
MIGRATION_VIA_PROXY = MIGRATION.with_name("2026-12-22-18-00_p41rv14.py")


class _As:
    """Who the API sees as signed in to the console; switched within a test."""

    def __init__(self) -> None:
        self.user: User | None = None

    def __call__(self) -> User:
        assert self.user is not None
        return self.user


async def _user(db: AsyncSession, *, admin: bool = False) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4().hex[:10]}@example.com",
        hashed_password="x",  # noqa: S106
        is_active=True,
        is_verified=True,
        is_superuser=admin,
    )
    db.add(user)
    await db.flush()
    return user


@pytest.fixture
def signed_in(fastapi_app: FastAPI) -> _As:
    who = _As()
    fastapi_app.dependency_overrides[current_active_user] = who
    return who


@pytest.fixture
def secret() -> str:
    if not settings.users_secret:
        object.__setattr__(settings, "users_secret", "test-agent-secret-0123456789abcdef")
    return settings.users_secret


#: The real reader; the fixture below stands in for it everywhere else.
_CONTAINER_GATEWAYS = pairing.container_gateways


@pytest.fixture(autouse=True)
def _no_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    """The container network's gateway is none of the test addresses, whatever machine the tests run on."""
    monkeypatch.setattr(pairing, "container_gateways", frozenset)


@pytest.fixture
def client(client: AsyncClient) -> AsyncClient:
    """The conftest client (127.0.0.1), with the header nginx sets on every ``/api/`` request it can tell."""
    client.headers[pairing.VIA_PROXY_HEADER] = "0"
    return client


@pytest.fixture
async def far_client(fastapi_app: FastAPI) -> AsyncIterator[AsyncClient]:
    """A client on another network (203.0.113.9) than :func:`client` (127.0.0.1), also behind nginx."""
    async with AsyncClient(
        transport=ASGITransport(fastapi_app, client=("203.0.113.9", 40000)), base_url="http://test", timeout=2.0,
        headers={pairing.VIA_PROXY_HEADER: "0"},
    ) as ac:
        yield ac


async def _agent(client: AsyncClient, slug: str, *granted: User) -> None:
    """A published agent, granted to *granted* (the signed-in admin creates it)."""
    r = await client.post("/api/agents", json={"slug": slug, "name": slug.title(), "version": {}})
    assert r.status_code == status.HTTP_201_CREATED, r.text
    r = await client.post(f"/api/agents/{slug}/versions/1/publish")
    assert r.status_code == status.HTTP_200_OK, r.text
    await _grant(client, slug, *granted)


async def _grant(client: AsyncClient, slug: str, *users: User) -> None:
    r = await client.put(
        f"/api/agents/{slug}/grants",
        json={"grants": [{"principal_type": "user", "principal_id": str(u.id)} for u in users]},
    )
    assert r.status_code == status.HTTP_200_OK, r.text


async def _start(client: AsyncClient, agent: str = "desk", device: str = "Desktop agent on WORKSTATION-01") -> Any:
    r = await client.post(
        f"{BASE}/pairings",
        json={
            "agent": agent,
            "device_label": device,
            "client": {"name": "Fadenstack Desktop", "version": "0.1.0", "os": "Windows 11"},
        },
    )
    assert r.status_code == status.HTTP_201_CREATED, r.text
    return r.json()


async def _poll(client: AsyncClient, started: dict[str, Any]) -> Response:
    return await client.post(f"{BASE}/pairings/token", json={"pairing_code": started["pairing_code"]})


async def _console(client: AsyncClient, step: str, code: str) -> Response:
    return await client.post(f"{BASE}/pairings/{step}", json={"code": code})


async def _waited(db: AsyncSession) -> None:
    """As if the app had waited its interval since its last poll."""
    for row in (await db.execute(select(AgentPairing))).scalars():
        if row.last_polled_at is not None:
            row.last_polled_at -= timedelta(seconds=row.interval_s + 1)
    await db.flush()


async def _pairing_row(db: AsyncSession, started: dict[str, Any]) -> AgentPairing:
    digest = hashlib.sha256(started["pairing_code"].encode()).hexdigest()
    return (await db.execute(select(AgentPairing).where(AgentPairing.pairing_code_hash == digest))).scalar_one()


async def _events(db: AsyncSession, action: str) -> list[AuditEvent]:
    return list((await db.execute(select(AuditEvent).where(AuditEvent.action == action))).scalars())


# -- the codes ------------------------------------------------------------------------------


def test_user_codes_follow_rfc_8628_and_are_normalised() -> None:
    for _ in range(200):
        code = pairing.new_user_code()
        assert len(code) == 8 and set(code) <= set("BCDFGHJKLMNPQRSTVWXZ")
    assert pairing.shown("BDWPHTQX") == "BDWP-HTQX"
    for typed in ("BDWP-HTQX", "bdwp-htqx", " bdwp htqx ", "BdWpHtQx", "BDWP--HTQX"):
        assert pairing.normalise(typed) == "BDWPHTQX"
    # Never generated, so never a match: vowels, digits (0/O, 1/I), the wrong length.
    for wrong in ("BDWP-HTQ0", "ODWP-HTQX", "BDWP-HTQ", "BDWP-HTQXB", "", "----"):
        assert pairing.normalise(wrong) is None


def test_addresses_count_by_their_network() -> None:
    assert pairing.address("::ffff:198.51.100.7") == "198.51.100.7"
    assert pairing.address("not an address") is None
    assert pairing.same_network("198.51.100.7", "198.51.100.7")
    assert not pairing.same_network("198.51.100.7", "198.51.100.8")
    assert pairing.same_network("2001:db8:1:2::5", "2001:db8:1:2:aaaa::9")
    assert not pairing.same_network("2001:db8:1:2::5", "2001:db8:1:3::5")
    assert not pairing.same_network(None, "198.51.100.7")


# -- same network, another one, or cannot tell -------------------------------------------------------------

ROUTE_V4 = (
    "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
    "eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
    "eth0\t000012AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
)
ROUTE_V6 = (
    # A link route, the kernel's unreachable default on lo (next hop ::), and the default route via 2001:db8:5::1.
    "fe800000000000000000000000000000 40 00000000000000000000000000000000 00 "
    "00000000000000000000000000000000 00000100 00000001 00000000 00000001     eth0\n"
    "00000000000000000000000000000000 00 00000000000000000000000000000000 00 "
    "00000000000000000000000000000000 ffffffff 00000001 00000000 00200200       lo\n"
    "00000000000000000000000000000000 00 00000000000000000000000000000000 00 "
    "20010db8000500000000000000000001 00000400 00000001 00000000 00000003     eth0\n"
)


def test_the_gateways_come_from_the_default_routes(tmp_path: Path) -> None:
    v4, v6 = tmp_path / "route", tmp_path / "ipv6_route"
    v4.write_text(ROUTE_V4, encoding="ascii")
    v6.write_text(ROUTE_V6, encoding="ascii")
    # 010012AC: the bytes of 172.18.0.1 in host order (little-endian).
    assert _CONTAINER_GATEWAYS(v4, v6) == {"172.18.0.1", "2001:db8:5::1"}
    # A network without IPv6 has no such file, or no default route in it.
    assert _CONTAINER_GATEWAYS(v4, tmp_path / "missing") == {"172.18.0.1"}
    v6.write_text(ROUTE_V6.splitlines(keepends=True)[0], encoding="ascii")
    assert _CONTAINER_GATEWAYS(v4, v6) == {"172.18.0.1"}
    # No default route at all: read, and no gateway.
    v4.write_text(ROUTE_V4.splitlines(keepends=True)[0], encoding="ascii")
    assert _CONTAINER_GATEWAYS(v4, v6) == frozenset()


def test_unreadable_routes_leave_the_gateway_out_with_one_line_that_names_no_address(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    broken = tmp_path / "route"
    broken.write_text("Iface\tDestination\tGateway\neth0\t00000000\tnot-hex\t0003\t0\t0\t0\t00000000\n", encoding="ascii")
    caplog.set_level(logging.WARNING, logger=pairing.__name__)
    pairing._say_routes_unreadable.cache_clear()  # noqa: SLF001 - another test may have said it already
    assert _CONTAINER_GATEWAYS(broken, tmp_path / "missing") is None
    assert _CONTAINER_GATEWAYS(tmp_path / "none", tmp_path / "missing") is None
    lines = [r.getMessage() for r in caplog.records if r.name == pairing.__name__]
    # Said once per process, not at every lookup.
    assert len(lines) == 1 and "gateway could not be read" in lines[0]
    assert not any(ch.isdigit() for line in lines for ch in line), "no address in the line"
    # Then the result is as before the check.
    assert pairing.compare_networks("198.51.100.7", False, "198.51.100.7", False, None) == "same"
    assert pairing.compare_networks("198.51.100.7", False, "198.51.100.8", False, None) == "other"


def test_only_nginx_s_zero_means_it_could_tell() -> None:
    assert pairing.via_proxy("0") is False
    assert pairing.via_proxy(" 0 ") is False
    for other in (None, "", "1", "false", "0, 0", "00", "no"):
        assert pairing.via_proxy(other) is True, other


def test_networks_are_the_same_another_or_cannot_tell() -> None:
    gateway = frozenset({"172.18.0.1", "2001:db8:5::1"})
    compare = pairing.compare_networks
    assert compare("198.51.100.7", False, "198.51.100.7", False, gateway) == "same"
    assert compare("2001:db8:1:2::5", False, "2001:db8:1:2:aaaa::9", False, gateway) == "same"
    assert compare("198.51.100.7", False, "198.51.100.8", False, gateway) == "other"
    # The gateway on both sides, or on one: Docker's own proxy stood in front.
    assert compare("172.18.0.1", False, "172.18.0.1", False, gateway) == "unknown"
    assert compare("::ffff:172.18.0.1", False, "172.18.0.1", False, gateway) == "unknown"
    assert compare("172.18.0.1", False, "198.51.100.7", False, gateway) == "unknown"
    assert compare("198.51.100.7", False, "2001:db8:5::1", False, gateway) == "unknown"
    # A proxy nobody named, on either side, or not noted (a pairing from before the note).
    assert compare("198.51.100.7", True, "198.51.100.7", False, gateway) == "unknown"
    assert compare("198.51.100.7", False, "198.51.100.7", True, gateway) == "unknown"
    assert compare("198.51.100.7", None, "198.51.100.7", False, gateway) == "unknown"
    # No address.
    assert compare(None, False, "198.51.100.7", False, gateway) == "unknown"
    assert compare("198.51.100.7", False, "not an address", False, gateway) == "unknown"


# -- the flow ---------------------------------------------------------------------------------


def _as_rfc_8628_says(r: Response) -> Any:
    """The start's answer (RFC 8628 §3.2), checked."""
    assert r.status_code == status.HTTP_201_CREATED, r.text
    assert r.headers["cache-control"] == "no-store"
    started = r.json()
    assert started["expires_in"] == 600 and started["interval"] == 5
    assert len(started["pairing_code"]) >= 43
    code = started["user_code"]
    assert len(code) == 9 and code[4] == "-" and pairing.normalise(code) == code.replace("-", "")
    assert started["verification_uri"] == "http://test/pair"
    # The code rides in the fragment, which browsers never send: no access log sees it.
    assert started["verification_uri_complete"] == f"http://test/pair#code={code}"
    return started


async def _audited(db: AsyncSession, row: AgentPairing, person: User, tokens: dict[str, Any]) -> None:
    """The trail of a pairing that signed *person* in: by the pairing's id, never a code."""
    [start] = await _events(db, "agent_pairing.start")
    assert start.target_id == str(row.id) and start.actor_id is None
    [approve] = await _events(db, "agent_pairing.approve")
    assert approve.actor_id == person.id and approve.target_id == str(row.id)
    assert json.loads(approve.metadata_json or "{}")["agent"] == "desk"
    [issue] = await _events(db, "agent_token.issue")
    assert issue.actor_id == person.id
    assert json.loads(issue.metadata_json or "{}") == {"device": tokens["device_id"], "pairing": str(row.id)}


async def test_an_app_is_signed_in_once_the_person_approves(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    signed_in.user = await _user(dbsession, admin=True)
    anna = await _user(dbsession)
    await _agent(client, "desk", anna)

    started = _as_rfc_8628_says(await client.post(
        f"{BASE}/pairings",
        json={"agent": "desk", "device_label": "Desktop agent on WORKSTATION-01",
              "client": {"name": "Fadenstack Desktop", "version": "0.1.0", "os": "Windows 11"}},
    ))
    code = started["user_code"]
    r = await _poll(client, started)
    assert r.status_code == status.HTTP_400_BAD_REQUEST
    assert r.json()["error"] == "authorization_pending"
    assert r.headers["cache-control"] == "no-store"

    # The person, in the console, types the code as it comes.
    signed_in.user = anna
    typed = code.replace("-", " ").lower()
    r = await _console(client, "lookup", typed)
    assert r.status_code == status.HTTP_200_OK, r.text
    assert r.headers["cache-control"] == "no-store"
    seen = r.json()
    assert seen["agent"] == {"slug": "desk", "name": "Desk"} and seen["available"] is True
    assert seen["device_label"] == "Desktop agent on WORKSTATION-01"
    assert seen["client"] == {"name": "Fadenstack Desktop", "version": "0.1.0", "os": "Windows 11"}
    assert seen["requester_ip"] == "127.0.0.1" and seen["same_network"] is True
    assert seen["sign_in_lasts"] == {
        "idle_days": round(settings.agent_refresh_idle_s / 86400, 2),
        "max_days": round(settings.agent_refresh_token_ttl_s / 86400, 2),
    }

    r = await _console(client, "approve", typed)
    assert r.status_code == status.HTTP_204_NO_CONTENT, r.text
    assert r.headers["cache-control"] == "no-store"

    await _waited(dbsession)
    r = await _poll(client, started)
    assert r.status_code == status.HTTP_201_CREATED, r.text
    assert r.headers["cache-control"] == "no-store"
    tokens = r.json()
    assert tokens["agent"] == "desk"
    assert tokens["user"] == {"id": str(anna.id), "email": anna.email, "display_name": None}
    agent_id = tokens["agent_id"]
    claims = jwt.decode(tokens["access_token"], secret, algorithms=["HS256"], audience=f"agent:{agent_id}")
    assert claims["sub"] == str(anna.id) and claims["did"] == tokens["device_id"]
    # A sign-in like any other: in My sign-ins, with the pairing's device label; it refreshes.
    mine = (await client.get(f"{BASE}/mine")).json()
    assert [(s["device_id"], s["device_label"]) for s in mine] == [(tokens["device_id"], "Desktop agent on WORKSTATION-01")]
    r = await client.post(f"{BASE}/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code == status.HTTP_200_OK and r.json()["user"]["id"] == str(anna.id)

    # Once: the pairing is consumed.
    await _waited(dbsession)
    r = await _poll(client, started)
    assert r.status_code == status.HTTP_400_BAD_REQUEST and r.json()["error"] == "invalid_grant"
    assert (await _pairing_row(dbsession, started)).status == AgentPairingStatus.CONSUMED
    r = await _console(client, "approve", code)
    assert r.status_code == status.HTTP_409_CONFLICT
    await _audited(dbsession, await _pairing_row(dbsession, started), anna, tokens)


async def test_the_normal_sign_in_names_the_person_too(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    signed_in.user = await _user(dbsession, admin=True)
    anna = await _user(dbsession)
    await _agent(client, "named", anna)
    signed_in.user = anna
    r = await client.post(BASE, json={"agent": "named", "device_label": "Word"})
    assert r.status_code == status.HTTP_201_CREATED
    assert r.json()["user"] == {"id": str(anna.id), "email": anna.email, "display_name": None}


async def test_polling_too_often_slows_the_app_down(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    started = await _start(client)
    assert (await _poll(client, started)).json()["error"] == "authorization_pending"
    r = await _poll(client, started)
    assert r.status_code == status.HTTP_400_BAD_REQUEST
    assert r.json() == {
        "error": "slow_down", "error_description": "Polled too often; wait 10 s between polls.", "interval": 10,
    }
    assert (await _poll(client, started)).json()["interval"] == 15
    row = await _pairing_row(dbsession, started)
    assert (row.interval_s, row.failed_polls) == (15, 2)
    # Waiting the new interval is on time again.
    await _waited(dbsession)
    assert (await _poll(client, started)).json()["error"] == "authorization_pending"


async def test_an_expired_pairing_gives_nothing(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    signed_in.user = await _user(dbsession, admin=True)
    anna = await _user(dbsession)
    await _agent(client, "desk", anna)
    started = await _start(client)
    row = await _pairing_row(dbsession, started)
    assert row.expires_at - row.created_at == timedelta(seconds=600)
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await dbsession.flush()

    signed_in.user = anna
    for step in ("lookup", "approve", "deny"):
        r = await _console(client, step, started["user_code"])
        assert r.status_code == status.HTTP_404_NOT_FOUND, step
        assert r.json()["detail"]["code"] == "unknown_code"
    r = await _poll(client, started)
    assert r.status_code == status.HTTP_400_BAD_REQUEST and r.json()["error"] == "expired_token"
    assert row.status == AgentPairingStatus.EXPIRED
    # Each expired try counted as a failure.
    assert len((await dbsession.execute(select(AgentPairingFailure))).scalars().all()) == 3


async def test_a_denied_pairing_tells_the_app(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    anna = signed_in.user = await _user(dbsession)
    started = await _start(client)
    r = await _console(client, "deny", started["user_code"])
    assert r.status_code == status.HTTP_204_NO_CONTENT
    assert r.headers["cache-control"] == "no-store"
    r = await _poll(client, started)
    assert r.status_code == status.HTTP_400_BAD_REQUEST and r.json()["error"] == "access_denied"
    r = await _console(client, "lookup", started["user_code"])
    assert r.status_code == status.HTTP_409_CONFLICT and r.json()["detail"]["code"] == "already_decided"
    row = await _pairing_row(dbsession, started)
    assert (row.status, row.approved_by) == (AgentPairingStatus.DENIED, anna.id)
    [deny] = await _events(dbsession, "agent_pairing.deny")
    assert deny.actor_id == anna.id and deny.target_id == str(row.id)
    assert (await dbsession.execute(select(AgentRefreshToken))).first() is None


async def test_an_unknown_pairing_code_is_an_invalid_grant(client: AsyncClient, secret: str) -> None:
    r = await client.post(f"{BASE}/pairings/token", json={"pairing_code": "x" * 43})
    assert r.status_code == status.HTTP_400_BAD_REQUEST
    assert r.json()["error"] == "invalid_grant"


# -- access -----------------------------------------------------------------------------------


async def test_approving_takes_access_to_the_agent_and_says_no_more_than_that(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    signed_in.user = admin = await _user(dbsession, admin=True)
    anna, ben = await _user(dbsession), await _user(dbsession)
    await _agent(client, "desk", anna)
    await _agent(client, "old", ben)
    r = await client.post("/api/agents/old/retire")
    assert r.status_code == status.HTTP_200_OK

    refusals = []
    for agent in ("desk", "old", "no-such-agent"):  # not granted, retired, unknown
        signed_in.user = admin
        started = await _start(client, agent)
        signed_in.user = ben
        seen = (await _console(client, "lookup", started["user_code"])).json()
        assert seen["available"] is False and seen["agent"] == {"slug": agent, "name": None}
        r = await _console(client, "approve", started["user_code"])
        assert r.status_code == status.HTTP_403_FORBIDDEN
        assert r.headers["cache-control"] == "no-store"
        refusals.append(r.json())
        # The pairing stays open; the app keeps waiting (or the person denies it).
        assert (await _poll(client, started)).json()["error"] == "authorization_pending"
    assert refusals == [
        {"detail": {"code": "agent_not_available", "message": "This agent is not available to you."}},
    ] * 3
    reasons = [json.loads(e.metadata_json or "{}")["reason"] for e in await _events(dbsession, "agent_pairing.approve")]
    assert sorted(reasons) == ["agent_retired", "no_grant", "unknown_agent"]


async def test_access_lost_after_the_approval_gives_no_tokens(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    signed_in.user = admin = await _user(dbsession, admin=True)
    anna = await _user(dbsession)
    await _agent(client, "desk", anna)
    started = await _start(client)
    signed_in.user = anna
    assert (await _console(client, "approve", started["user_code"])).status_code == status.HTTP_204_NO_CONTENT
    signed_in.user = admin
    await _grant(client, "desk")
    r = await _poll(client, started)
    assert r.status_code == status.HTTP_400_BAD_REQUEST and r.json()["error"] == "access_denied"
    assert (await _pairing_row(dbsession, started)).status == AgentPairingStatus.DENIED


async def test_a_page_of_another_site_cannot_approve(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    """The console's CSRF check covers the pairing routes as every other POST."""
    signed_in.user = await _user(dbsession)
    started = await _start(client)
    r = await client.post(
        f"{BASE}/pairings/approve",
        json={"code": started["user_code"]},
        headers={"Origin": "https://evil.example", "Cookie": "fapiauth=session"},
    )
    assert r.status_code == status.HTTP_403_FORBIDDEN
    assert (await _pairing_row(dbsession, started)).status == AgentPairingStatus.PENDING


# -- limits -----------------------------------------------------------------------------------


async def test_wrong_codes_are_limited_per_person_without_locking_the_account(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    signed_in.user = await _user(dbsession, admin=True)
    anna, ben = await _user(dbsession), await _user(dbsession)
    await _agent(client, "desk", anna, ben)
    started = await _start(client)

    signed_in.user = anna
    for step in ("lookup", "approve", "deny", "lookup", "approve"):
        assert (await _console(client, step, "BBBB-BBBB")).status_code == status.HTTP_404_NOT_FOUND
    # Over the limit: even the right code waits, with the time to wait.
    r = await _console(client, "approve", started["user_code"])
    assert r.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert r.headers["cache-control"] == "no-store"
    wait = int(r.headers["retry-after"])
    assert 590 <= wait <= 600 and r.json()["detail"]["retry_after"] == wait
    # The account is not locked: Anna still signs in to the agent, and another person still pairs.
    r = await client.post(BASE, json={"agent": "desk", "device_label": "Word"})
    assert r.status_code == status.HTTP_201_CREATED
    signed_in.user = ben
    assert (await _console(client, "approve", started["user_code"])).status_code == status.HTTP_204_NO_CONTENT
    # Ten minutes on, Anna may try again.
    for failure in (await dbsession.execute(select(AgentPairingFailure))).scalars():
        failure.failed_at -= timedelta(seconds=601)
    await dbsession.flush()
    signed_in.user = anna
    assert (await _console(client, "lookup", "BBBB-BBBB")).status_code == status.HTTP_404_NOT_FOUND


async def test_wrong_codes_and_limits_reached_are_in_the_audit_trail_without_a_code(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    """ASVS 5.0 16.3.3: each wrong code, and each time a limit holds a person or an address back, is a security
    event the trail keeps: who and from where, never the code."""
    anna = await _user(dbsession)
    signed_in.user = anna
    for _ in range(5):
        assert (await _console(client, "lookup", "BBBB-BBBB")).status_code == status.HTTP_404_NOT_FOUND
    assert (await _console(client, "approve", "BBBB-BBBB")).status_code == status.HTTP_429_TOO_MANY_REQUESTS
    for _ in range(10):
        await _start(client)
    assert (await client.post(f"{BASE}/pairings", json={"agent": "desk", "device_label": "PC"})).status_code == 429

    events = (await dbsession.execute(select(AuditEvent))).scalars().all()
    wrong = [e for e in events if e.action == "agent_pairing.wrong_code"]
    limited = [e for e in events if e.action == "agent_pairing.limited"]
    start_limited = [e for e in events if e.action == "agent_pairing.start_limited"]
    assert len(wrong) == 5 and all(e.actor_id == anna.id and e.result == "deny" for e in wrong)
    assert len(limited) == 1 and limited[0].actor_id == anna.id
    assert json.loads(limited[0].metadata_json)["retry_after"] > 0
    assert len(start_limited) == 1 and json.loads(start_limited[0].metadata_json)["retry_after"] > 0
    trail = json.dumps([[e.action, e.target_id, e.metadata_json] for e in events])
    for value in ("BBBB-BBBB", "BBBBBBBB"):
        assert value not in trail


async def test_wrong_codes_are_limited_per_address(
    signed_in: _As, client: AsyncClient, far_client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    people = [await _user(dbsession) for _ in range(5)]
    for person in people[:4]:
        signed_in.user = person
        for _ in range(5):
            assert (await _console(client, "lookup", "CCCC-CCCC")).status_code == status.HTTP_404_NOT_FOUND
    signed_in.user = people[4]
    r = await _console(client, "lookup", "CCCC-CCCC")
    assert r.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert int(r.headers["retry-after"]) > 0
    # The same person from another address is not held back.
    assert (await _console(far_client, "lookup", "CCCC-CCCC")).status_code == status.HTTP_404_NOT_FOUND


async def test_starting_is_limited_per_address(
    client: AsyncClient, far_client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    for _ in range(10):
        await _start(client)
    r = await client.post(f"{BASE}/pairings", json={"agent": "desk", "device_label": "PC"})
    assert r.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert r.headers["cache-control"] == "no-store"
    assert 590 <= int(r.headers["retry-after"]) <= 600
    await _start(far_client)


async def test_a_request_from_another_network_is_flagged(
    signed_in: _As, client: AsyncClient, far_client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    started = await _start(far_client)
    signed_in.user = await _user(dbsession)
    seen = (await _console(client, "lookup", started["user_code"])).json()
    assert seen["requester_ip"] == "203.0.113.9" and seen["same_network"] is False
    assert seen["network"] == "other"


async def test_the_container_network_s_gateway_on_both_sides_cannot_be_told(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docker's own proxy hands on the app's request and the browser's from 127.0.0.1 here: the same address."""
    started = await _start(client)
    signed_in.user = await _user(dbsession)
    seen = (await _console(client, "lookup", started["user_code"])).json()
    assert seen["network"] == "same" and seen["same_network"] is True
    monkeypatch.setattr(pairing, "container_gateways", lambda: frozenset({"127.0.0.1"}))
    seen = (await _console(client, "lookup", started["user_code"])).json()
    assert seen["network"] == "unknown" and seen["same_network"] is False


async def test_a_request_through_a_proxy_nobody_named_cannot_be_told(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    """The header says 1 (or nothing reached the backend through it): the app's side and the browser's side alike."""
    proxied = await _start(client)
    row = await _pairing_row(dbsession, proxied)
    assert row.requester_via_proxy is False
    signed_in.user = await _user(dbsession)

    # The browser's request came through such a proxy.
    for header in ("1", None, "0, 0"):
        headers = {pairing.VIA_PROXY_HEADER: header} if header is not None else {}
        if header is None:
            del client.headers[pairing.VIA_PROXY_HEADER]
        r = await client.post(f"{BASE}/pairings/lookup", json={"code": proxied["user_code"]}, headers=headers)
        assert r.json()["network"] == "unknown", header
        client.headers[pairing.VIA_PROXY_HEADER] = "0"

    # The app's request did.
    r = await client.post(
        f"{BASE}/pairings",
        json={"agent": "desk", "device_label": "Desktop agent", "client": {"name": "App"}},
        headers={pairing.VIA_PROXY_HEADER: "1"},
    )
    assert r.status_code == status.HTTP_201_CREATED, r.text
    started = r.json()
    assert (await _pairing_row(dbsession, started)).requester_via_proxy is True
    seen = (await _console(client, "lookup", started["user_code"])).json()
    assert seen["network"] == "unknown" and seen["same_network"] is False
    # The trail says which of the two it was (ASVS 5.0 V16.2.1).
    flags = [json.loads(e.metadata_json or "{}")["via_proxy"] for e in await _events(dbsession, "agent_pairing.start")]
    assert sorted(flags) == [False, True]


async def test_a_request_over_the_runtimes_network_cannot_be_told(
    fastapi_app: FastAPI, dbsession: AsyncSession, secret: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model runtime's container reaches the backend without nginx: no pairing, and its header counts for nothing.

    The backend tells by its own address for the request (``scope["server"]``), which no header changes.
    """
    monkeypatch.setattr(settings, "runtime_network", "faden-runtimes")
    monkeypatch.setattr(runtime_network, "_subnets", (ipaddress.ip_network("172.30.0.0/16"),))

    def asking(backend_address: str) -> AsyncClient:
        return AsyncClient(
            transport=ASGITransport(fastapi_app, client=("127.0.0.1", 40000)),
            base_url=f"http://{backend_address}", timeout=2.0, headers={pairing.VIA_PROXY_HEADER: "0"},
        )

    async with asking("172.30.0.5") as ac:
        r = await ac.post(f"{BASE}/pairings", json={"agent": "desk", "device_label": "App", "client": {"name": "App"}})
    assert r.status_code == status.HTTP_404_NOT_FOUND, "over the runtimes network only the gateway's calls"
    # Were the route answered there all the same, the header would count for nothing.
    monkeypatch.setattr(runtime_network, "reachable_over_network", lambda method, path: True)
    for backend_address, expected in (("172.30.0.5", True), ("172.18.0.3", False)):
        async with asking(backend_address) as ac:
            started = await _start(ac)
        assert (await _pairing_row(dbsession, started)).requester_via_proxy is expected, backend_address


async def test_a_pairing_started_before_the_server_noted_the_proxy_cannot_be_told(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    started = await _start(client)
    row = await _pairing_row(dbsession, started)
    row.requester_via_proxy = None
    await dbsession.flush()
    signed_in.user = await _user(dbsession)
    seen = (await _console(client, "lookup", started["user_code"])).json()
    assert seen["network"] == "unknown" and seen["same_network"] is False


async def test_old_pairings_are_deleted_when_a_new_one_starts(
    client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    started = await _start(client)
    old = await _pairing_row(dbsession, started)
    old.created_at -= timedelta(days=1, seconds=1)
    old.expires_at -= timedelta(days=1, seconds=1)
    await dbsession.flush()
    await _start(client)
    left = (await dbsession.execute(select(AgentPairing.id))).scalars().all()
    assert old.id not in left and len(left) == 1


async def test_what_the_app_says_must_show_as_it_is(client: AsyncClient, secret: str) -> None:
    for label in ("Desktop agent on \u202eCP-IHCAS", "PC\u200b", "PC\n2"):
        r = await client.post(f"{BASE}/pairings", json={"agent": "desk", "device_label": label})
        assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, label
    r = await client.post(
        f"{BASE}/pairings", json={"agent": "desk", "device_label": "PC", "client": {"name": "App\u2066"}},
    )
    assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    r = await client.post(f"{BASE}/pairings", json={"agent": "../desk", "device_label": "PC"})
    assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


# -- secrets ----------------------------------------------------------------------------------


async def test_codes_are_kept_hashed_and_never_logged(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str, caplog: pytest.LogCaptureFixture,
) -> None:
    signed_in.user = await _user(dbsession, admin=True)
    anna = await _user(dbsession)
    await _agent(client, "desk", anna)
    loguru_lines: list[str] = []
    sink = loguru_logger.add(lambda message: loguru_lines.append(str(message)), level="DEBUG")
    caplog.set_level(logging.DEBUG)
    try:
        started = await _start(client)
        signed_in.user = anna
        await _console(client, "lookup", started["user_code"])
        await _console(client, "lookup", "DDDD-DDDD")
        await _console(client, "approve", started["user_code"])
        await _waited(dbsession)
        tokens = (await _poll(client, started)).json()
        await _poll(client, started)
        assert tokens["user"]["id"] == str(anna.id)
    finally:
        loguru_logger.remove(sink)

    user_code = started["user_code"]
    plain = user_code.replace("-", "")
    secrets_ = [started["pairing_code"], user_code, plain, "DDDDDDDD", "DDDD-DDDD"]
    logged = caplog.text + "".join(loguru_lines)
    assert logged, "the flow logged something to look through"
    for value in secrets_:
        assert value not in logged
    audit = (await dbsession.execute(select(AuditEvent))).scalars().all()
    trail = json.dumps([[e.action, e.target_id, e.metadata_json] for e in audit])
    assert "agent_pairing.start" in trail and "agent_token.issue" in trail
    for value in secrets_:
        assert value not in trail

    # Stored: the pairing code's SHA-256 and the user code's HMAC under a key derived from the secret.
    row = await _pairing_row(dbsession, started)
    key = hmac.new(secret.encode(), b"fadenstack agent pairing: user code v1", hashlib.sha256).digest()
    assert row.pairing_code_hash == hashlib.sha256(started["pairing_code"].encode()).hexdigest()
    assert row.user_code_hmac == hmac.new(key, plain.encode(), hashlib.sha256).hexdigest()
    assert row.user_code_hmac != hashlib.sha256(plain.encode()).hexdigest()
    stored = json.dumps(
        [list(r) for r in (await dbsession.execute(sa.text("SELECT * FROM agent_pairings"))).all()], default=str,
    )
    for value in secrets_:
        assert value not in stored


# -- revoke -----------------------------------------------------------------------------------


async def test_the_app_revokes_its_own_sign_in(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    signed_in.user = await _user(dbsession, admin=True)
    anna = await _user(dbsession)
    await _agent(client, "desk", anna)
    signed_in.user = anna
    first = (await client.post(BASE, json={"agent": "desk", "device_label": "PC"})).json()
    second = (await client.post(f"{BASE}/refresh", json={"refresh_token": first["refresh_token"]})).json()
    signed_in.user = None  # the app holds only its tokens

    # The replaced token still names the sign-in: the whole family ends.
    r = await client.post(f"{BASE}/revoke", json={"refresh_token": first["refresh_token"]})
    assert r.status_code == status.HTTP_204_NO_CONTENT and r.headers["cache-control"] == "no-store"
    r = await client.post(f"{BASE}/refresh", json={"refresh_token": second["refresh_token"]})
    assert r.status_code == status.HTTP_401_UNAUTHORIZED
    # Always 204: again, and for a token that never was.
    for token in (second["refresh_token"], "not-a-token"):
        r = await client.post(f"{BASE}/revoke", json={"refresh_token": token})
        assert r.status_code == status.HTTP_204_NO_CONTENT
    [revoke] = await _events(dbsession, "agent_token.revoke")
    assert revoke.actor_id == anna.id
    assert json.loads(revoke.metadata_json or "{}") == {"device": first["device_id"], "by": "app"}


# -- the migration ----------------------------------------------------------------------------


def _load(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_migrations_upgrade_and_downgrade(dbsession: AsyncSession) -> None:
    """Down and up again on the test database (made from the models), inside the test's transaction."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    from faden_backend.db.meta import meta

    migration, several = _load(MIGRATION, "p41r1ng"), _load(MIGRATION_AGENTS, "p41r4gs")
    via_proxy = _load(MIGRATION_VIA_PROXY, "p41rv14")
    assert (migration.revision, migration.down_revision) == ("p41r1ng", "st3pup0")
    assert (several.revision, several.down_revision) == ("p41r4gs", "p41r1ng")
    assert (via_proxy.revision, via_proxy.down_revision) == ("p41rv14", "k3ys0ut")
    ours = {"agent_pairings", "agent_pairing_failures", "agent_pairing_agent"}

    def run(sync_conn: Any) -> None:
        context = MigrationContext.configure(sync_conn)
        with Operations.context(context):
            via_proxy.downgrade()
            columns = {c["name"] for c in sa.inspect(sync_conn).get_columns("agent_pairings")}
            assert "requester_via_proxy" not in columns
            several.downgrade()
            assert "agent_pairing_agent" not in sa.inspect(sync_conn).get_table_names()
            migration.downgrade()
            assert not ours & set(sa.inspect(sync_conn).get_table_names())
            enum = sync_conn.execute(sa.text("SELECT 1 FROM pg_type WHERE typname = 'agent_pairing_status'"))
            assert enum.first() is None

            migration.upgrade()
            several.upgrade()
            via_proxy.upgrade()
            inspector = sa.inspect(sync_conn)
            assert ours <= set(inspector.get_table_names())
            indexes = {i["name"]: i for i in inspector.get_indexes("agent_pairings")}
            pending = indexes["uq_agent_pairings_pending_user_code"]
            assert pending["unique"] and "pending" in str(pending.get("dialect_options", {}))
            # What the migrations made is what the models describe.
            diffs = [d for d in compare_metadata(context, meta) if any(t in repr(d) for t in ours)]
            assert diffs == []

            via_proxy.downgrade()
            several.downgrade()
            migration.downgrade()
            migration.upgrade()
            several.upgrade()
            via_proxy.upgrade()

    connection = await dbsession.connection()
    await connection.run_sync(run)


def test_the_pairing_migrations_follow_the_second_sign_in_in_one_head() -> None:
    """``p41r1ng`` comes right after 0.7.0's head ``st3pup0``, ``p41r4gs`` (several agents) after it: one head.

    The local skills field (``l0c4lsk``, ``test_agents.py``) follows ``p41r4gs``, and plain http on the local
    network (``pl41nht``, ``test_agents.py``) follows it as the head.
    """
    from alembic.script import ScriptDirectory

    scripts = ScriptDirectory(str(MIGRATION.parent.parent))
    assert len(scripts.get_heads()) == 1
    assert scripts.get_revision("p41r4gs").down_revision == "p41r1ng"
    assert scripts.get_revision("p41r1ng").down_revision == "st3pup0"


# -- one pairing for several agents -------------------------------------------------------------


async def _start_many(client: AsyncClient, agents: list[str], **more: Any) -> Any:
    r = await client.post(
        f"{BASE}/pairings", json={"agent": agents[0], "agents": agents, "device_label": "Word on WORKSTATION-01", **more},
    )
    assert r.status_code == status.HTTP_201_CREATED, r.text
    return r.json()


async def _token(client: AsyncClient, started: dict[str, Any], agent: str | None = None) -> Response:
    body: dict[str, Any] = {"pairing_code": started["pairing_code"]}
    if agent is not None:
        body["agent"] = agent
    return await client.post(f"{BASE}/pairings/token", json=body)


async def _three_agents(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession,
) -> tuple[User, User]:
    """Agents word, excel and outlook; Anna may use word and outlook, not excel. Returns (admin, anna)."""
    signed_in.user = admin = await _user(dbsession, admin=True)
    anna = await _user(dbsession)
    await _agent(client, "word", anna)
    await _agent(client, "excel")
    await _agent(client, "outlook", anna)
    return admin, anna


async def test_starting_for_several_agents_stores_them_in_order(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    started = await _start_many(client, ["word", "excel", "outlook"])
    assert started["agents"] == ["word", "excel", "outlook"]
    row = await _pairing_row(dbsession, started)
    assert row.agent_ref == "word"
    named = (await dbsession.execute(
        select(AgentPairingAgent).where(AgentPairingAgent.pairing_id == row.id).order_by(AgentPairingAgent.position),
    )).scalars().all()
    assert [(m.position, m.agent_ref, m.approved, m.redeemed_at) for m in named] == [
        (0, "word", None, None), (1, "excel", None, None), (2, "outlook", None, None),
    ]
    [start] = await _events(dbsession, "agent_pairing.start")
    assert json.loads(start.metadata_json or "{}")["agents"] == ["word", "excel", "outlook"]


async def test_an_old_client_naming_one_agent_gets_the_same_answer_plus_the_list(
    client: AsyncClient, secret: str,
) -> None:
    started = await _start(client, "desk")
    assert started["agents"] == ["desk"]
    # One agent named twice over (agents = [agent]) is the same pairing.
    again = await _start_many(client, ["desk"])
    assert again["agents"] == ["desk"]


async def test_at_most_eight_different_agents_the_first_being_agent(client: AsyncClient, secret: str) -> None:
    eight = [f"app{n}" for n in range(8)]
    assert (await _start_many(client, eight))["agents"] == eight
    for agents, first in (
        ([*eight, "app8"], "app0"),  # nine
        (["app0", "app1", "app0"], "app0"),  # a repeat
        (["app0", "app0"], "app0"),
        (["app1", "app0"], "app0"),  # the first is not agent
        ([], "app0"),
        (["app0", "../x"], "app0"),
    ):
        r = await client.post(
            f"{BASE}/pairings", json={"agent": first, "agents": agents, "device_label": "PC"},
        )
        assert r.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT, agents


async def test_the_lookup_lists_every_agent_and_keeps_the_first_ones_fields(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    admin, anna = await _three_agents(signed_in, client, dbsession)
    started = await _start_many(client, ["word", "excel", "outlook", "ghost"])
    signed_in.user = anna
    seen = (await _console(client, "lookup", started["user_code"])).json()
    assert seen["agents"] == [
        {"slug": "word", "name": "Word", "available": True},
        {"slug": "excel", "name": None, "available": False},
        {"slug": "outlook", "name": "Outlook", "available": True},
        {"slug": "ghost", "name": None, "available": False},
    ]
    assert seen["agent"] == {"slug": "word", "name": "Word"} and seen["available"] is True
    # When the first is the one not usable, agent/available say so, as an old console reads them.
    started = await _start_many(client, ["excel", "word"])
    seen = (await _console(client, "lookup", started["user_code"])).json()
    assert seen["agent"] == {"slug": "excel", "name": None} and seen["available"] is False
    assert [a["available"] for a in seen["agents"]] == [False, True]


async def test_one_approval_covers_the_agents_the_person_may_use_and_refuses_the_rest(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    admin, anna = await _three_agents(signed_in, client, dbsession)
    started = await _start_many(client, ["word", "excel", "outlook"])
    signed_in.user = anna
    r = await _console(client, "approve", started["user_code"])
    assert r.status_code == status.HTTP_204_NO_CONTENT, r.text

    row = await _pairing_row(dbsession, started)
    named = (await dbsession.execute(
        select(AgentPairingAgent).where(AgentPairingAgent.pairing_id == row.id).order_by(AgentPairingAgent.position),
    )).scalars().all()
    assert [(m.agent_ref, m.approved, m.agent_id is not None) for m in named] == [
        ("word", True, True), ("excel", False, False), ("outlook", True, True),
    ]
    [approve] = await _events(dbsession, "agent_pairing.approve")
    detail = json.loads(approve.metadata_json or "{}")
    assert detail["agents"] == ["word", "excel", "outlook"] and detail["approved"] == ["word", "outlook"]
    assert approve.actor_id == anna.id and approve.result == "allow"
    assert started["user_code"] not in (approve.metadata_json or "")

    await _waited(dbsession)
    refused = await _token(client, started, "excel")
    assert refused.status_code == status.HTTP_400_BAD_REQUEST and refused.json()["error"] == "invalid_grant"
    assert (await dbsession.execute(select(AgentRefreshToken))).first() is None


async def test_approving_with_none_of_the_agents_available_is_the_same_403(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    admin, anna = await _three_agents(signed_in, client, dbsession)
    started = await _start_many(client, ["excel", "ghost"])
    signed_in.user = anna
    r = await _console(client, "approve", started["user_code"])
    assert r.status_code == status.HTTP_403_FORBIDDEN
    assert r.json() == {"detail": {"code": "agent_not_available", "message": "This agent is not available to you."}}
    row = await _pairing_row(dbsession, started)
    assert row.status == AgentPairingStatus.PENDING
    [approve] = await _events(dbsession, "agent_pairing.approve")
    detail = json.loads(approve.metadata_json or "{}")
    assert approve.result == "deny" and detail["approved"] == [] and detail["agents"] == ["excel", "ghost"]


async def test_each_approved_agent_gives_its_tokens_once_to_the_request_naming_it(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    admin, anna = await _three_agents(signed_in, client, dbsession)
    started = await _start_many(client, ["word", "excel", "outlook"])
    # Before the approval: pending, whichever agent.
    assert (await _token(client, started, "outlook")).json()["error"] == "authorization_pending"
    signed_in.user = anna
    assert (await _console(client, "approve", started["user_code"])).status_code == status.HTTP_204_NO_CONTENT
    await _waited(dbsession)

    # Without `agent`: the first. Each is a sign-in of Anna on this device, for that agent.
    first = await _token(client, started)
    assert first.status_code == status.HTTP_201_CREATED, first.text
    assert first.headers["cache-control"] == "no-store"
    word = first.json()
    assert word["agent"] == "word" and word["user"]["id"] == str(anna.id)
    # Collecting the next agent is no polling: no waiting of the interval in between.
    second = await _token(client, started, "outlook")
    assert second.status_code == status.HTTP_201_CREATED, second.text
    outlook = second.json()
    assert outlook["agent"] == "outlook" and outlook["agent_id"] != word["agent_id"]
    assert outlook["device_id"] != word["device_id"] and outlook["refresh_token"] != word["refresh_token"]
    claims = jwt.decode(outlook["access_token"], secret, algorithms=["HS256"], audience=f"agent:{outlook['agent_id']}")
    assert claims["sub"] == str(anna.id)
    mine = (await client.get(f"{BASE}/mine")).json()
    assert sorted(s["device_label"] for s in mine) == ["Word on WORKSTATION-01", "Word on WORKSTATION-01"]

    # All approved agents collected: consumed.
    assert (await _pairing_row(dbsession, started)).status == AgentPairingStatus.CONSUMED
    again = await _token(client, started, "word")
    assert again.status_code == status.HTTP_400_BAD_REQUEST and again.json()["error"] == "invalid_grant"
    issues = await _events(dbsession, "agent_token.issue")
    pairing_id = str((await _pairing_row(dbsession, started)).id)
    assert len(issues) == 2 and all(json.loads(e.metadata_json or "{}")["pairing"] == pairing_id for e in issues)


async def test_an_agent_is_redeemed_once_and_the_pairing_stays_open_for_the_others(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    admin, anna = await _three_agents(signed_in, client, dbsession)
    started = await _start_many(client, ["word", "excel", "outlook"])
    signed_in.user = anna
    await _console(client, "approve", started["user_code"])
    await _waited(dbsession)
    assert (await _token(client, started, "word")).status_code == status.HTTP_201_CREATED
    again = await _token(client, started, "word")
    assert again.status_code == status.HTTP_400_BAD_REQUEST and again.json()["error"] == "invalid_grant"
    row = await _pairing_row(dbsession, started)
    assert row.status == AgentPairingStatus.APPROVED  # outlook is still to collect
    assert (await _token(client, started, "outlook")).status_code == status.HTTP_201_CREATED
    assert (await dbsession.execute(select(sa.func.count()).select_from(AgentRefreshToken))).scalar_one() == 2


async def test_an_agent_not_in_the_list_gets_nothing_even_if_the_person_may_use_it(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    admin, anna = await _three_agents(signed_in, client, dbsession)
    started = await _start_many(client, ["word", "excel"])
    signed_in.user = anna
    await _console(client, "approve", started["user_code"])
    await _waited(dbsession)
    r = await _token(client, started, "outlook")  # Anna may use it, but the pairing never named it
    assert r.status_code == status.HTTP_400_BAD_REQUEST and r.json()["error"] == "invalid_grant"
    assert (await dbsession.execute(select(AgentRefreshToken))).first() is None
    await _waited(dbsession)
    assert (await _token(client, started, "word")).status_code == status.HTTP_201_CREATED


async def test_the_tokens_can_be_collected_for_ten_minutes_after_the_approval(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    admin, anna = await _three_agents(signed_in, client, dbsession)
    started = await _start_many(client, ["word", "outlook"])
    signed_in.user = anna
    await _console(client, "approve", started["user_code"])
    row = await _pairing_row(dbsession, started)
    # The code's own ten minutes ran out meanwhile; the approval's window counts instead.
    row.created_at -= timedelta(seconds=590)
    row.expires_at -= timedelta(seconds=590)
    row.decided_at = datetime.now(UTC) - timedelta(seconds=540)
    await dbsession.flush()
    await _waited(dbsession)
    assert (await _token(client, started, "word")).status_code == status.HTTP_201_CREATED

    # Ten minutes after the approval: over, the second agent too.
    row.decided_at = datetime.now(UTC) - timedelta(seconds=601)
    await dbsession.flush()
    r = await _token(client, started, "outlook")
    assert r.status_code == status.HTTP_400_BAD_REQUEST and r.json()["error"] == "expired_token"
    assert row.status == AgentPairingStatus.CONSUMED
    assert (await _token(client, started, "outlook")).json()["error"] == "invalid_grant"
    assert (await dbsession.execute(select(sa.func.count()).select_from(AgentRefreshToken))).scalar_one() == 1


async def test_the_codes_own_expiry_still_applies_before_the_approval(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    await _three_agents(signed_in, client, dbsession)
    started = await _start_many(client, ["word", "outlook"])
    row = await _pairing_row(dbsession, started)
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await dbsession.flush()
    r = await _token(client, started, "outlook")
    assert r.status_code == status.HTTP_400_BAD_REQUEST and r.json()["error"] == "expired_token"


async def test_denying_a_pairing_for_several_agents_gives_none(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    admin, anna = await _three_agents(signed_in, client, dbsession)
    started = await _start_many(client, ["word", "outlook"])
    signed_in.user = anna
    assert (await _console(client, "deny", started["user_code"])).status_code == status.HTTP_204_NO_CONTENT
    await _waited(dbsession)
    for agent in ("word", "outlook"):
        r = await _token(client, started, agent)
        assert r.status_code == status.HTTP_400_BAD_REQUEST and r.json()["error"] == "access_denied"


async def test_access_lost_to_one_agent_after_the_approval_costs_only_that_agent(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    admin, anna = await _three_agents(signed_in, client, dbsession)
    started = await _start_many(client, ["word", "outlook"])
    signed_in.user = anna
    await _console(client, "approve", started["user_code"])
    signed_in.user = admin
    await _grant(client, "word")
    await _waited(dbsession)
    r = await _token(client, started, "word")
    assert r.status_code == status.HTTP_400_BAD_REQUEST and r.json()["error"] == "access_denied"
    await _waited(dbsession)
    assert (await _token(client, started, "outlook")).status_code == status.HTTP_201_CREATED
    assert (await _pairing_row(dbsession, started)).status == AgentPairingStatus.CONSUMED


async def test_a_pairing_made_before_the_table_existed_works_as_one_agent(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    """No rows in ``agent_pairing_agent`` (a pairing from before the migration): approve and collect as ever."""
    signed_in.user = await _user(dbsession, admin=True)
    anna = await _user(dbsession)
    await _agent(client, "desk", anna)
    started = await _start(client)
    row = await _pairing_row(dbsession, started)
    await dbsession.execute(sa.delete(AgentPairingAgent).where(AgentPairingAgent.pairing_id == row.id))
    await dbsession.flush()

    signed_in.user = anna
    seen = (await _console(client, "lookup", started["user_code"])).json()
    assert seen["agent"] == {"slug": "desk", "name": "Desk"} and seen["available"] is True
    assert seen["agents"] == [{"slug": "desk", "name": "Desk", "available": True}]
    assert (await _console(client, "approve", started["user_code"])).status_code == status.HTTP_204_NO_CONTENT
    await _waited(dbsession)
    # An `agent` naming the one agent is fine; the pairing is consumed after it, as before.
    r = await _token(client, started, "desk")
    assert r.status_code == status.HTTP_201_CREATED and r.json()["agent"] == "desk"
    await _waited(dbsession)
    r = await _poll(client, started)
    assert r.status_code == status.HTTP_400_BAD_REQUEST and r.json()["error"] == "invalid_grant"
    assert (await _pairing_row(dbsession, started)).status == AgentPairingStatus.CONSUMED


async def test_an_old_client_polls_without_agent_and_gets_the_first_agents_tokens_once(
    signed_in: _As, client: AsyncClient, dbsession: AsyncSession, secret: str,
) -> None:
    signed_in.user = await _user(dbsession, admin=True)
    anna = await _user(dbsession)
    await _agent(client, "desk", anna)
    started = await _start(client)
    signed_in.user = anna
    await _console(client, "approve", started["user_code"])
    await _waited(dbsession)
    r = await _poll(client, started)
    assert r.status_code == status.HTTP_201_CREATED and r.json()["agent"] == "desk"
    r = await _poll(client, started)
    assert r.status_code == status.HTTP_400_BAD_REQUEST and r.json()["error"] == "invalid_grant"
