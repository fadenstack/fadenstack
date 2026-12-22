"""An agent's usage and activity name nobody else.

Its figures come from closed days, as the Usage page's: a day shows them only where at least k people used
the agent and the Usage page shows it that day (``closed_figures.unit_days``).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.models.agents import Agent
from faden_backend.services.usage import config as usage_config
from tests.usage_fixtures import close, gateway, person, request_log, sign_in, usage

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


async def _close_range(db: AsyncSession) -> date:
    """Close the last 30 days but today and yesterday, as the background loop would; return today."""
    today = datetime.now(UTC).astimezone((await usage_config.read(db)).zone).date()
    await close(db, *(today - timedelta(days=n) for n in range(2, 30)))
    return today


async def _use(db: AsyncSession, agent: Agent, day: date, people: int, *, prefix: str = "p") -> None:
    """*people* used *agent* on *day*: one request each, and a conversation each in the request log."""
    users = [f"{prefix}{n}" for n in range(people)]
    await usage(db, day, users, agent=str(agent.id))
    noon = datetime.combine(day, time(12), UTC)
    for user in users:
        await request_log(db, user, noon, agent_id=str(agent.id), conversation_id=f"c-{prefix}-{user}")


async def test_an_agent_used_by_fewer_than_k_people_shows_no_figures(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    """Its day counts nowhere; the other days show it was not used."""
    today = datetime.now(UTC).date()
    await _use(gateway, setup["agent"], today - timedelta(days=3), 3)
    await _close_range(gateway)

    response = await client.get(f"/api/agents/{setup['agent'].slug}/usage")

    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert body["suppressed"] is False and body["min_group_size"] == 5
    assert (body["requests"], body["total_tokens"], body["users"], body["conversations"]) == (0, 0, 0, 0)
    day = next(each for each in body["by_day"] if each["day"] == (today - timedelta(days=3)).isoformat())
    assert day == {"day": day["day"], "requests": None, "total_tokens": None, "suppressed": True, "state": "under_k"}
    assert body["days_left_out"] == {"under_k": 1, "not_counted": 0, "open": 2, "gone": 0}
    assert "p1" not in response.text


async def test_days_not_closed_yet_show_no_figures(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    today = datetime.now(UTC).date()
    await _use(gateway, setup["agent"], today - timedelta(days=1), 6)
    await _close_range(gateway)

    body = (await client.get(f"/api/agents/{setup['agent'].slug}/usage", params={"days": 2})).json()

    assert body["suppressed"] is True and body["requests"] is None and body["users"] is None
    assert [each["state"] for each in body["by_day"]] == ["open", "open"]
    assert body["days_left_out"] == {"under_k": 0, "not_counted": 0, "open": 2, "gone": 0}


async def test_the_figures_include_the_callers_own_use(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    agent = setup["agent"]
    day = datetime.now(UTC).date() - timedelta(days=2)
    await usage(gateway, day, [str(setup["admin"].id), "p1", "p2", "p3", "p4"], agent=str(agent.id))
    await _close_range(gateway)

    body = (await client.get(f"/api/agents/{agent.slug}/usage")).json()

    assert body["suppressed"] is False and body["requests"] == 5 and body["users"] == 5


async def test_only_days_of_k_people_or_more_count(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    """Totals add up the days shown; users and conversations are the most on one day."""
    agent = setup["agent"]
    today = datetime.now(UTC).date()
    await _use(gateway, agent, today - timedelta(days=4), 8, prefix="a")
    await _use(gateway, agent, today - timedelta(days=3), 6, prefix="b")
    await _use(gateway, agent, today - timedelta(days=2), 2, prefix="c")
    await _close_range(gateway)

    body = (await client.get(f"/api/agents/{agent.slug}/usage", params={"days": 7})).json()

    assert body["suppressed"] is False and body["requests"] == 14 and body["users"] == 8
    assert body["conversations"] == 8
    assert body["total_tokens"] == 14 * 15 and body["prompt_tokens"] == 140 and body["completion_tokens"] == 70
    days = {each["day"]: (each["state"], each["requests"]) for each in body["by_day"]}
    assert len(days) == 7
    assert [days[(today - timedelta(days=n)).isoformat()] for n in (4, 3, 2, 1, 0)] == [
        ("shown", 8), ("shown", 6), ("under_k", None), ("open", None), ("open", None),
    ]
    assert body["days_left_out"] == {"under_k": 1, "not_counted": 0, "open": 2, "gone": 0}


async def test_an_agent_hidden_on_the_usage_page_that_day_shows_no_figures_there(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    """Beside an agent of 3 people the Usage page hides the next smallest too; so does the agent's tab."""
    agent = setup["agent"]
    day = datetime.now(UTC).date() - timedelta(days=2)
    await _use(gateway, agent, day, 6, prefix="a")
    await usage(gateway, day, ["b1", "b2", "b3"], agent="another-agent")
    await usage(gateway, day, [f"c{n}" for n in range(9)], agent="a-third-agent")
    await _close_range(gateway)

    body = (await client.get(f"/api/agents/{agent.slug}/usage", params={"days": 7})).json()

    assert body["requests"] == 0 and body["suppressed"] is False
    assert {each["day"]: each["state"] for each in body["by_day"]}[day.isoformat()] == "under_k"
    assert body["days_left_out"]["under_k"] == 1


async def test_a_day_the_agent_was_not_used_is_a_gap_too(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    """Not a zero: beside the days a few people used it, a zero would show which days those were."""
    agent = setup["agent"]
    today = datetime.now(UTC).date()
    await _use(gateway, agent, today - timedelta(days=3), 2)
    await usage(gateway, today - timedelta(days=2), [f"c{n}" for n in range(9)], agent="a-busy-agent")
    await _close_range(gateway)

    body = (await client.get(f"/api/agents/{agent.slug}/usage", params={"days": 7})).json()

    days = {each["day"]: (each["state"], each["requests"]) for each in body["by_day"]}
    assert days[(today - timedelta(days=3)).isoformat()] == ("under_k", None)
    assert days[(today - timedelta(days=2)).isoformat()] == ("under_k", None)
    assert days[(today - timedelta(days=4)).isoformat()] == ("shown", 0), "a day nobody used at all"


async def test_a_reader_without_the_agent_gets_nothing(
    client: AsyncClient, fastapi_app: FastAPI, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    stranger = await person(gateway, f"reader-{uuid.uuid4().hex[:6]}@example.com")
    sign_in(fastapi_app, stranger)

    response = await client.get(f"/api/agents/{setup['agent'].slug}/usage")

    assert response.status_code in {status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND}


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
