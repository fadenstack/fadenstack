"""An agent's usage and activity name nobody else.

Its figures come from closed days, as the Usage page's: a day shows them only where at least k people used
the agent and the Usage page shows it that day (``closed_figures.unit_days``). Other people's events count
per kind and closed day, where k people or more sent that kind (``closed_events``); only the caller's own
are listed one by one.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.models.agents import Agent
from faden_backend.db.models.containers import AuditEvent
from faden_backend.db.models.usage_closed import UsageClosedDay
from faden_backend.services.usage import closed_events
from faden_backend.services.usage import config as usage_config
from tests.usage_fixtures import close, gateway, person, request_log, set_usage, sign_in, usage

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
    # Only the caller's own events are listed; other people's count per kind and day (event-counts).
    assert [(e["user_id"], e["device_id"]) for e in events] == [(str(admin.id), f"device-{admin.id}")]
    assert str(other.id) not in response.text

    apps = (await client.get(f"/api/agents/{agent.slug}/apps")).json()["apps"]
    labels = {(a["last_user_id"], a["last_user_label"]) for a in apps}
    assert labels == {(str(admin.id), admin.email), (None, None)}
    assert other.email not in json.dumps(apps)


async def _event(
    db: AsyncSession, agent: str, user: str, kind: str, at: datetime, *, data: dict[str, Any] | None = None,
) -> uuid.UUID:
    """One event an app reported for *user*, received at *at*."""
    event_id = uuid.uuid4()
    await db.execute(
        text("INSERT INTO agent_client_event (id, tenant_id, agent_id, user_id, conversation_id, type, data, "
             "created_at) VALUES (:id, 'default', :agent, :user, :conversation, :kind, CAST(:data AS json), :at)"),
        {
            "id": event_id, "agent": agent, "user": user, "conversation": f"c-{user}", "kind": kind,
            "data": json.dumps(data or {}), "at": at,
        },
    )
    return event_id


async def test_event_counts_show_the_kinds_k_people_or_more_sent(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    """Per kind and closed day, of everyone: no single event, no person, no time of day."""
    agent = setup["agent"]
    await gateway.execute(text(_EVENTS))
    today = datetime.now(UTC).date()
    day = today - timedelta(days=3)
    noon = datetime.combine(day, time(12), UTC)
    await _use(gateway, agent, day, 6)
    for n in range(6):
        for _ in range(2):
            await _event(gateway, str(agent.id), f"p{n}", "tool.executed", noon, data={"tool": "secret_tool"})
    for n in range(3):
        await _event(gateway, str(agent.id), f"p{n}", "approval.decided", noon)
    await _event(gateway, "another-agent", "p9", "tool.executed", noon)
    await _close_range(gateway)

    response = await client.get(f"/api/agents/{agent.slug}/event-counts", params={"days": 7})

    assert response.status_code == status.HTTP_200_OK, response.text
    body = response.json()
    assert body["min_group_size"] == 5 and body["kinds"] == ["tool.executed"]
    assert body["totals"] == {"tool.executed": 12}
    days = {each["day"]: each for each in body["by_day"]}
    assert days[day.isoformat()] == {"day": day.isoformat(), "state": "shown", "events": {"tool.executed": 12}}
    assert days[(today - timedelta(days=2)).isoformat()]["events"] == {}
    assert days[today.isoformat()] == {"day": today.isoformat(), "state": "open", "events": None}
    assert body["days_left_out"] == {"under_k": 0, "not_counted": 0, "open": 2, "gone": 0}
    assert "secret_tool" not in response.text and "p1" not in response.text and "c-p1" not in response.text


async def test_event_counts_take_the_instances_k_and_stay_as_they_closed(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    agent = setup["agent"]
    await gateway.execute(text(_EVENTS))
    day = datetime.now(UTC).date() - timedelta(days=3)
    noon = datetime.combine(day, time(12), UTC)
    for n in range(6):
        await _event(gateway, str(agent.id), f"p{n}", "tool.executed", noon)
    await _close_range(gateway)
    # A late event received for the closed day, as a clock set back would make it.
    await _event(gateway, str(agent.id), "p7", "tool.executed", noon)

    shown = (await client.get(f"/api/agents/{agent.slug}/event-counts", params={"days": 7})).json()
    await set_usage(gateway, min_group_size=7)
    hidden = (await client.get(f"/api/agents/{agent.slug}/event-counts", params={"days": 7})).json()

    assert shown["totals"] == {"tool.executed": 6}
    assert hidden["totals"] == {} and hidden["min_group_size"] == 7


async def test_days_closed_before_events_were_counted_show_none(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    agent = setup["agent"]
    await gateway.execute(text(_EVENTS))
    day = datetime.now(UTC).date() - timedelta(days=3)
    await _use(gateway, agent, day, 6)
    await _close_range(gateway)
    await gateway.execute(update(UsageClosedDay).where(UsageClosedDay.day == day).values(events_kept=False))

    body = (await client.get(f"/api/agents/{agent.slug}/event-counts", params={"days": 7})).json()

    assert {each["day"]: each["state"] for each in body["by_day"]}[day.isoformat()] == "not_counted"
    assert body["days_left_out"]["not_counted"] == 1


async def test_days_never_closed_show_no_event_counts(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    """Days before the first closed one had events perhaps, but none were counted: not a shown zero."""
    agent = setup["agent"]
    await gateway.execute(text(_EVENTS))
    await _use(gateway, agent, datetime.now(UTC).date() - timedelta(days=3), 6)
    await _close_range(gateway)

    body = (await client.get(f"/api/agents/{agent.slug}/event-counts", params={"days": 90})).json()

    states = {each["day"]: each["state"] for each in body["by_day"]}
    before = (datetime.now(UTC).date() - timedelta(days=40)).isoformat()
    assert states[before] == "not_counted"
    assert body["days_left_out"]["not_counted"] >= 60


async def test_another_persons_events_are_not_listed_one_by_one(
    client: AsyncClient, gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    agent, admin = setup["agent"], setup["admin"]
    await gateway.execute(text(_EVENTS))
    now = datetime.now(UTC)
    mine = await _event(gateway, str(agent.id), str(admin.id), "local_mcp.attached", now, data={"label": "files"})
    await _event(gateway, str(agent.id), "someone-else", "local_mcp.attached", now, data={"label": "theirs"})

    response = await client.get(f"/api/agents/{agent.slug}/events")

    assert [event["id"] for event in response.json()] == [str(mine)]
    assert "theirs" not in response.text and "someone-else" not in response.text


async def test_a_plain_http_switch_goes_to_the_audit_log_once(
    gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    """Who, when, the server's origin and the new state; a second pass writes nothing again (ASVS 5.0 V16.3.2)."""
    agent = setup["agent"]
    other = await person(gateway, f"other-{uuid.uuid4().hex[:6]}@example.com")
    await gateway.execute(text(_EVENTS))
    at = datetime.now(UTC) - timedelta(minutes=30)
    first = await _event(gateway, str(agent.id), str(other.id), "local_mcp.plain_http", at,
                         data={"source": "http://192.168.1.20:8080", "state": "on"})
    await _event(gateway, str(agent.id), str(other.id), "tool.executed", at)
    now = datetime.now(UTC)

    assert await closed_events.audit_plain_http(gateway, gateway, now) == 1
    assert await closed_events.audit_plain_http(gateway, gateway, now) == 0
    later = await _event(gateway, str(agent.id), str(other.id), "local_mcp.plain_http", now,
                         data={"source": "http://192.168.1.20:8080", "state": "off"})
    assert await closed_events.audit_plain_http(gateway, gateway, now) == 1

    rows = (await gateway.execute(
        select(AuditEvent).where(AuditEvent.action == closed_events.AUDIT_ACTION).order_by(AuditEvent.seq),
    )).scalars().all()
    details = [json.loads(row.metadata_json or "{}") for row in rows]
    assert [(row.actor_id, row.target_id, row.severity) for row in rows] == [
        (other.id, str(agent.id), "warning"), (other.id, str(agent.id), "normal"),
    ]
    assert [(each["event"], each["source"], each["state"]) for each in details] == [
        (str(first), "http://192.168.1.20:8080", "on"), (str(later), "http://192.168.1.20:8080", "off"),
    ]
    assert details[0]["received_at"] == at.isoformat()


async def test_the_audit_pass_audits_plain_http_switches(
    gateway: AsyncSession, setup: dict[str, Any],
) -> None:
    await gateway.execute(text(_EVENTS))
    await _event(gateway, str(setup["agent"].id), "p1", "local_mcp.plain_http", datetime.now(UTC),
                 data={"source": "http://10.0.0.5", "state": "on"})

    assert await closed_events.audit_pass(gateway, gateway, datetime.now(UTC)) == 1

    found = (await gateway.execute(
        select(AuditEvent).where(AuditEvent.action == closed_events.AUDIT_ACTION),
    )).scalars().all()
    assert len(found) == 1 and json.loads(found[0].metadata_json or "{}")["user"] == "p1"
