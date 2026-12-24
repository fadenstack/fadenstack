"""An agent's usage and activity name nobody else.

Its figures show for any number of people: whoever sees them sees the agent's events too. The minimum
group size guards the Usage page (``test_usage_admin.py``).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.models.agents import Agent
from tests.usage_fixtures import gateway, person, request_log, sign_in

__all__ = ["gateway"]

pytestmark = pytest.mark.anyio()

_EVENTS = """
CREATE TABLE agent_client_event (
    id uuid PRIMARY KEY, tenant_id varchar(128) NOT NULL, agent_id varchar(64) NOT NULL,
    user_id varchar(128) NOT NULL, device_id varchar(64), conversation_id varchar(128), type varchar(64) NOT NULL,
    data json NOT NULL, occurred_at timestamptz, created_at timestamptz NOT NULL DEFAULT now()
)"""
_MANIFESTS = """
CREATE TABLE agent_client_manifest (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id varchar(128) NOT NULL, agent_id varchar(64) NOT NULL,
    sha256 varchar(64) NOT NULL, source varchar(16) NOT NULL, app_name varchar(100) NOT NULL DEFAULT '',
    app_version varchar(50) NOT NULL DEFAULT '', manifest json NOT NULL,
    first_seen_at timestamptz NOT NULL DEFAULT now(), last_seen_at timestamptz NOT NULL DEFAULT now(),
    reports integer NOT NULL DEFAULT 1, last_user_id varchar(128) NOT NULL, last_device_id varchar(64)
)"""


@pytest.fixture
async def setup(fastapi_app: FastAPI, gateway: AsyncSession) -> dict[str, Any]:
    admin = await person(gateway, f"admin-{uuid.uuid4().hex[:6]}@example.com", roles=["admin"], superuser=True)
    sign_in(fastapi_app, admin)
    agent = Agent(id=uuid.uuid4(), slug=f"helper-{uuid.uuid4().hex[:6]}", name="Helper")
    gateway.add(agent)
    await gateway.flush()
    return {"admin": admin, "agent": agent}


async def _use(db: AsyncSession, agent: Agent, users: list[str], *, days_ago: int = 1) -> None:
    at = datetime.now(UTC) - timedelta(days=days_ago)
    for user in users:
        await request_log(db, user, at, agent_id=str(agent.id), total_tokens=10, conversation_id=f"c-{user}")


async def test_an_agent_of_fewer_than_five_people_shows_its_figures(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    await _use(gateway, setup["agent"], ["p1", "p2", "p3"])
    response = await client.get(f"/api/agents/{setup['agent'].slug}/usage")
    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert body["suppressed"] is False and body["requests"] == 3 and body["users"] == 3
    assert [(d["suppressed"], d["requests"]) for d in body["by_day"]] == [(False, 3)]
    assert "p1" not in response.text


async def test_the_callers_own_agent_shows_them_their_figures(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    mine = str(setup["admin"].id)
    await _use(gateway, setup["agent"], [mine], days_ago=1)
    await _use(gateway, setup["agent"], [mine], days_ago=2)
    body = (await client.get(f"/api/agents/{setup['agent'].slug}/usage")).json()
    assert body["suppressed"] is False and body["requests"] == 2 and body["users"] == 1
    assert [day["suppressed"] for day in body["by_day"]] == [False, False]


async def test_every_day_shows_however_few_people_used_it(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    agent = setup["agent"]
    await _use(gateway, agent, [f"a{n}" for n in range(8)], days_ago=3)
    await _use(gateway, agent, [f"b{n}" for n in range(6)], days_ago=2)
    await _use(gateway, agent, ["c1", "c2"], days_ago=1)

    body = (await client.get(f"/api/agents/{agent.slug}/usage")).json()

    assert body["suppressed"] is False and body["requests"] == 16 and body["users"] == 16
    days = body["by_day"]
    assert [(d["suppressed"], d["requests"]) for d in days] == [(False, 8), (False, 6), (False, 2)]


async def test_events_and_apps_name_only_the_caller(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    agent, admin = setup["agent"], setup["admin"]
    other = await person(gateway, f"other-{uuid.uuid4().hex[:6]}@example.com")
    await gateway.execute(text(_EVENTS))
    await gateway.execute(text(_MANIFESTS))
    for user in (str(admin.id), str(other.id)):
        await gateway.execute(
            text("INSERT INTO agent_client_event (id, tenant_id, agent_id, user_id, device_id, type, data) "
                 "VALUES (:id, 'default', :agent, :user, :device, 'tool.executed', '{}')"),
            {"id": uuid.uuid4(), "agent": str(agent.id), "user": user, "device": f"device-{user}"},
        )
        await gateway.execute(
            text("INSERT INTO agent_client_manifest (tenant_id, agent_id, sha256, source, app_name, manifest, "
                 "last_user_id) VALUES ('default', :agent, :sha, 'app', :name, CAST(:manifest AS json), :user)"),
            {"agent": str(agent.id), "sha": uuid.uuid4().hex, "name": f"app-{user[:4]}",
             "manifest": json.dumps({"app": {"name": f"app-{user[:4]}"}}), "user": user},
        )

    response = await client.get(f"/api/agents/{agent.slug}/events")
    events = response.json()
    assert sorted(str(e["user_id"]) for e in events) == sorted([str(admin.id), "None"])
    # Another person's event keeps no device either: the agent's sign-ins would say whose it is.
    assert {(e["user_id"], e["device_id"]) for e in events} == {(str(admin.id), f"device-{admin.id}"), (None, None)}
    assert str(other.id) not in response.text

    apps = (await client.get(f"/api/agents/{agent.slug}/apps")).json()["apps"]
    labels = {(a["last_user_id"], a["last_user_label"]) for a in apps}
    assert labels == {(str(admin.id), admin.email), (None, None)}
    assert other.email not in json.dumps(apps)


async def test_another_persons_local_mcp_server_shows_without_folders_or_paths(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    agent, admin = setup["agent"], setup["admin"]
    other = await person(gateway, f"other-{uuid.uuid4().hex[:6]}@example.com")
    await gateway.execute(text(_EVENTS))
    data = {
        "label": "files",
        "command": '"C:\\Users\\jdoe\\tools\\node.exe" C:\\Users\\jdoe\\mcp\\server.js --root C:\\Users\\jdoe\\Documents',
        "url": "https://jdoe:secret@mcp.example.com:8443/sse?token=abc#x",
        "tools": ["read_file"],
    }
    for user in (str(admin.id), str(other.id)):
        await gateway.execute(
            text("INSERT INTO agent_client_event (id, tenant_id, agent_id, user_id, type, data) "
                 "VALUES (:id, 'default', :agent, :user, 'local_mcp.attached', CAST(:data AS json))"),
            {"id": uuid.uuid4(), "agent": str(agent.id), "user": user, "data": json.dumps(data)},
        )

    response = await client.get(f"/api/agents/{agent.slug}/events")
    by_user = {e["user_id"]: e["data"] for e in response.json()}
    assert by_user[str(admin.id)] == data, "the caller's own event as it came"
    assert by_user[None] == {
        "label": "files", "command": "node.exe", "url": "https://mcp.example.com:8443", "tools": ["read_file"],
    }
    assert "jdoe" not in json.dumps(by_user[None]) and "secret" not in json.dumps(by_user[None])


@pytest.mark.parametrize(
    ("command", "program"),
    [
        ("npx -y @modelcontextprotocol/server-filesystem /home/jdoe", "npx"),
        ("/home/jdoe/.local/bin/uvx mcp-server-git", "uvx"),
        ('"C:\\Program Files\\nodejs\\node.exe" server.js', "node.exe"),
        ("'/opt/my tools/run.sh' --x", "run.sh"),
        ("   ", None),
        ('"unclosed', "unclosed"),
    ],
)
def test_a_command_line_gives_its_program_only(command: str, program: str | None) -> None:
    from faden_backend.web.api.agents.views import _program_name

    assert _program_name(command) == program


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("http://localhost:3000/mcp", "http://localhost:3000"),
        ("https://u:p@mcp.example.com/sse?k=v", "https://mcp.example.com"),
        ("http://[::1]:8080/x", "http://[::1]:8080"),
        ("not a url", None),
        ("http://[bad", None),
    ],
)
def test_a_url_gives_its_origin_only(url: str, origin: str | None) -> None:
    from faden_backend.web.api.agents.views import _origin

    assert _origin(url) == origin


@pytest.mark.parametrize(
    ("data", "shown"),
    [
        (
            {"source": "http://jdoe:secret@nas.local:8080/mcp?token=abc", "state": "on", "label": "Files of J. Doe"},
            {"source": "http://nas.local:8080", "state": "on"},
        ),
        ('{"source": "http://192.0.2.5:3000", "state": "off"}', {"source": "http://192.0.2.5:3000", "state": "off"}),
        ({"source": 5, "state": "maybe", "note": "free text"}, {"source": None, "state": None}),
        (None, {"source": None, "state": None}),
    ],
)
def test_another_persons_plain_http_switch_keeps_its_origin_and_state_only(data: Any, shown: dict[str, Any]) -> None:
    # Another person's event names no one: the server's origin and on or off, nothing typed in.
    from faden_backend.web.api.agents.views import _others_event_data

    assert _others_event_data("local_mcp.plain_http", data) == shown
