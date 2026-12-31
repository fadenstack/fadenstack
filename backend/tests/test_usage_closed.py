"""Closed usage days (``services/usage/closed.py``): when a day closes, what it keeps, and what the page shows.

These tests close days themselves (``close``, ``closed.run_pass``), as the background loop does.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.groups import Group
from faden_backend.services.usage import closed, closed_figures
from faden_backend.services.usage import config as usage_config
from faden_backend.services.usage.rollups import DayRange
from tests.usage_fixtures import close, gateway, hourly, person, request_log, set_usage, sign_in, usage

__all__ = ["gateway"]

pytestmark = pytest.mark.anyio()

D1, D2, D3 = date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)
RANGE = {"from": "2026-10-01", "to": "2026-10-03"}


def _people(prefix: str, count: int) -> list[str]:
    return [f"{prefix}{n}" for n in range(count)]


async def _team(db: AsyncSession, name: str, parent: str | None = None) -> str:
    group = Group(id=uuid.uuid4(), name=f"{name}-{uuid.uuid4().hex[:4]}",
                  parent_id=uuid.UUID(parent) if parent else None)
    db.add(group)
    await db.flush()
    return str(group.id)


@pytest.fixture
async def admin(fastapi_app: FastAPI, dbsession: AsyncSession) -> Any:
    user = await person(dbsession, f"admin-{uuid.uuid4().hex[:6]}@example.com", roles=["admin"])
    sign_in(fastapi_app, user)
    return user


async def _get(client: AsyncClient, **params: str) -> dict[str, Any]:
    response = await client.get("/api/admin/usage", params={**RANGE, **params})
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()


async def _rollups_ran(db: AsyncSession, run: datetime, through: datetime) -> None:
    """The rollup job's last run started at *run*, with the hours rolled up to *through*."""
    await db.execute(
        text("""
            INSERT INTO usage_rollup_state (id, backfilled_through, last_run_at) VALUES (1, :through, :run)
            ON CONFLICT (id) DO UPDATE SET backfilled_through = :through, last_run_at = :run
        """),
        {"run": run, "through": through},
    )


async def _days(db: AsyncSession) -> dict[date, dict[str, Any]]:
    rows = await db.execute(text("SELECT * FROM usage_closed_day ORDER BY day"))
    return {row["day"]: dict(row) for row in rows.mappings()}


async def _units(db: AsyncSession) -> list[dict[str, Any]]:
    return [dict(row) for row in (await db.execute(text("SELECT * FROM usage_closed_unit"))).mappings()]


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


# ── When a day closes ───────────────────────────────────────────────


async def test_a_day_closes_once_its_rollups_are_final_and_an_hour_has_passed(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    """Day d is final after a run on d + 2 with the hours rolled up to its end; it closes an hour later."""
    for day in (D1, D2, D3):
        await usage(gateway, day, _people(f"d{day.day}-", 6))
    config = await usage_config.read(gateway)
    now = _at(D3 + timedelta(days=2), 12)

    await _rollups_ran(gateway, run=_at(D3, 0, 30), through=_at(D3, 0, 30))
    assert await closed.run_pass(gateway, gateway, config, now) == [], "the 3rd's first run, under an hour ago"
    await _rollups_ran(gateway, run=_at(D3, 1), through=_at(D3, 1))
    assert await closed.run_pass(gateway, gateway, config, now) == [D1]
    await _rollups_ran(gateway, run=_at(D3 + timedelta(days=1), 1), through=_at(D2, 23))
    assert await closed.run_pass(gateway, gateway, config, now) == [], "the 2nd's hours are not all rolled up"
    await _rollups_ran(gateway, run=_at(D3 + timedelta(days=1), 1), through=_at(D3 + timedelta(days=1), 1))
    assert await closed.run_pass(gateway, gateway, config, now) == [D2]


async def test_days_not_closed_yet_count_nowhere(client: AsyncClient, gateway: AsyncSession, admin: Any) -> None:
    await usage(gateway, D1, _people("a", 6))
    await usage(gateway, D2, _people("b", 7))
    await close(gateway, D1)

    body = await _get(client)

    assert [row["state"] for row in body["series"]] == ["shown", "open", "open"]
    assert body["totals"]["requests"] == 6
    assert body["days_left_out"] == {"under_k": 0, "not_counted": 0, "open": 2, "gone": 0}
    assert body["closed_through"] == "2026-10-01"


async def test_a_closed_day_keeps_its_figures_when_a_late_record_comes(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    team = await _team(gateway, "Sales")
    await usage(gateway, D1, _people("a", 6), group=team, agent="x")
    await close(gateway, D1)
    before = await _get(client, to="2026-10-01", group_by="team")

    await usage(gateway, D1, ["late"], group=team, agent="x", model="m2", requests=50)  # the rollup job adds it
    await close(gateway, D1)  # and the loop runs again
    after = await _get(client, to="2026-10-01", group_by="team")

    assert after["totals"] == before["totals"] and after["totals"]["requests"] == 6
    assert after["series"] == before["series"] and after["groups"] == before["groups"]


# ── What a closed day keeps ─────────────────────────────────────────


async def test_a_closed_day_keeps_nothing_about_fewer_than_five(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    sales, tiny = await _team(gateway, "Sales"), await _team(gateway, "Tiny")
    await usage(gateway, D1, _people("s", 6), path=[sales], agent="big", model="m-big")
    await usage(gateway, D1, ["t1", "t2"], path=[tiny], agent="small", model="m-small")
    await usage(gateway, D1, ["u1"], group=None, agent="small", model="m-small")
    await hourly(gateway, _at(D1, 8), people=6, requests=6, output=30)
    await hourly(gateway, _at(D1, 9), people=3, requests=3, output=15)
    await usage(gateway, D2, _people("w", 3))  # a day of three people

    await close(gateway, D1, D2)

    units = await _units(gateway)
    assert units and all(unit["people"] >= 5 and unit["day"] == D1 for unit in units)
    assert not {unit["key"] for unit in units} & {"small", "m-small"}
    assert not [unit for unit in units if unit["path"] and tiny in unit["path"]]
    assert all((unit["people_upto"] or 5) >= 5 and (unit["most"] or 5) >= 5 for unit in units)
    days = await _days(gateway)
    assert days[D1]["people"] == 9
    assert days[D1]["small"] == {
        "agent": 0, "model": 0, "team": 0, "hours": ["2026-10-01T09:00:00Z"],
    }, "the small ones: that there are some, and their people only where they are five or more"
    assert days[D2]["people"] == 0 and days[D2]["requests"] == 0 and days[D2]["small"] == {"under": True}
    assert days[D2]["cost"] == {}


async def test_small_ones_of_five_or_more_people_together_keep_their_count(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    await usage(gateway, D1, _people("s", 8), agent="big")
    await usage(gateway, D1, _people("a", 3), agent="x")
    await usage(gateway, D1, _people("b", 3), agent="y")
    await close(gateway, D1)
    assert (await _days(gateway))[D1]["small"]["agent"] == 6


# ── What the page shows ─────────────────────────────────────────────


async def test_two_ranges_differ_by_the_days_between(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    """Each row adds up whole days, each shown alone: the 1st to the 3rd less the 1st to the 2nd is the 3rd."""
    for day, groups in (
        (D1, {"a": 6, "b": 3, "c": 3}),
        (D2, {"a": 6, "b": 6}),
        (D3, {"a": 6, "b": 2, "c": 2}),
    ):
        for agent, count in groups.items():
            await usage(gateway, day, _people(f"{agent}{day.day}-", count), agent=agent)
    await close(gateway, D1, D2, D3)

    def rows(body: dict[str, Any]) -> dict[Any, int | None]:
        return {(row["key"], row["other"]): row["requests"] for row in body["groups"]}

    whole = rows(await _get(client, group_by="agent"))
    first_two = rows(await _get(client, group_by="agent", to="2026-10-02"))
    third = rows(await _get(client, group_by="agent", **{"from": "2026-10-03"}))

    assert whole == {("a", False): 12, ("b", False): 6, (None, True): 6 + 10}
    for key, figure in whole.items():
        assert (figure or 0) - (first_two.get(key) or 0) == (third.get(key) or 0), key
    assert third == {(None, True): 10}, "on the 3rd, agent a minus the day would be the four others"


async def test_a_change_of_k_applies_to_every_range_alike(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    sales, ops = await _team(gateway, "Sales"), await _team(gateway, "Ops")
    await usage(gateway, D1, _people("s", 6), group=sales)
    await usage(gateway, D2, _people("o", 9), group=ops)
    await close(gateway, D1, D2, D3)

    for k, shown in ((5, True), (7, False)):
        await set_usage(gateway, min_group_size=k)
        for span in ({"to": "2026-10-01"}, {}):
            body = await _get(client, group_by="team", **span)
            assert (sales in {row["key"] for row in body["groups"]}) is shown, (k, span)
            assert body["series"][0]["suppressed"] is not shown, (k, span)


async def test_a_change_of_the_time_zone_counts_the_days_it_may_cut_nowhere(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    """The days final in the old zone close in it; the rest up to today count nowhere."""
    for day in (D1, D2, D3):
        await usage(gateway, day, _people(f"d{day.day}-", 6))
    await _rollups_ran(gateway, run=_at(D3 + timedelta(days=1), 1, 30), through=_at(D3 + timedelta(days=1), 1))

    response = await client.put("/api/admin/usage/settings", json={"time_zone": "Europe/Berlin"})
    assert response.status_code == status.HTTP_200_OK, response.text

    body = await _get(client)
    assert [row["state"] for row in body["series"]] == ["shown", "shown", "not_counted"]
    assert body["days_left_out"]["not_counted"] == 1 and body["totals"]["requests"] == 12
    days = await _days(gateway)
    assert (days[D2]["time_zone"], days[D3]["time_zone"], days[D3]["counted"]) == ("UTC", "Europe/Berlin", False)


async def test_a_time_zone_changed_elsewhere_is_marked_on_the_next_pass(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    """Changed in the system settings or the setup wizard: the newest day closed is in another zone."""
    for day in (D1, D2, D3):
        await usage(gateway, day, _people(f"d{day.day}-", 6))
    await close(gateway, D1)
    await set_usage(gateway, time_zone="Europe/Berlin")
    await _rollups_ran(gateway, run=_at(D3 + timedelta(days=1), 1, 30), through=_at(D3 + timedelta(days=1), 1))
    config = await usage_config.read(gateway)

    assert await closed.run_pass(gateway, gateway, config, _at(D3, 12)) == []

    days = await _days(gateway)
    assert [(day, row["time_zone"], row["counted"]) for day, row in days.items()] == [
        (D1, "UTC", True), (D2, "Europe/Berlin", False), (D3, "Europe/Berlin", False),
    ], "by then the gateway may have cut the 2nd in the new zone: nothing is closed in the old one"


async def test_a_time_zone_changed_back_is_not_found_again(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    """UTC, Berlin, UTC again: the newest day not counted takes the zone of the last change."""
    await usage(gateway, D1, _people("a", 6))
    await close(gateway, D1)
    for zone in ("Europe/Berlin", "UTC"):
        response = await client.put("/api/admin/usage/settings", json={"time_zone": zone})
        assert response.status_code == status.HTTP_200_OK, response.text
    before = await _days(gateway)
    # The zone changes ran on today's clock, so the pass does too; D1 is a fixed day. Both retentions
    # reach back to D1, so the purge (tested on its own below) leaves it, on any date this runs.
    today = datetime.now(UTC).date()
    config = replace(
        await usage_config.read(gateway),
        hourly_retention_days=(today - D1).days + 2,
        daily_retention_months=(today.year - D1.year) * 12 + today.month - D1.month + 2,
    )

    await closed.run_pass(gateway, gateway, config, datetime.now(UTC))

    assert await _days(gateway) == before
    assert before[max(before)]["time_zone"] == "UTC" and not before[max(before)]["counted"]


async def test_hours_past_their_retention_and_days_past_theirs_go(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    await usage(gateway, D1, _people("a", 6), output_tokens=0)
    await hourly(gateway, _at(D1, 8), people=5, requests=5)
    await hourly(gateway, _at(D1, 9), people=1, requests=1)
    await close(gateway, D1)
    assert (await _days(gateway))[D1]["small"] == {"hours": ["2026-10-01T09:00:00Z"]}
    config = await usage_config.read(gateway)

    await closed.purge(gateway, config, _at(D1 + timedelta(days=config.hourly_retention_days + 1), 12))

    assert (await _days(gateway))[D1]["hours_kept"] is False
    assert (await _days(gateway))[D1]["small"] == {}, "which hours few people used goes with the hours"
    assert not [unit for unit in await _units(gateway) if unit["kind"] == "hour"]
    hours = (await _get(client, to="2026-10-01", bucket="hour"))["series"]
    assert hours[8]["state"] == "gone" and hours[8]["suppressed"] is True

    await closed.purge(gateway, config, _at(closed.months_before(D1, -config.daily_retention_months - 1), 12))
    assert await _days(gateway) == {}


async def test_hours_that_do_not_add_up_to_their_day_count_nowhere(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    """An hour holds a request its day no longer does (a person erased after the hour was final).

    The day less its hours would be that person's: the day keeps no hours, and they show as not counted.
    """
    await usage(gateway, D1, _people("a", 6), output_tokens=0)
    await hourly(gateway, _at(D1, 8), people=6, requests=6)
    await hourly(gateway, _at(D1, 9), people=6, requests=1)  # the erased person's request

    await close(gateway, D1)

    assert (await _days(gateway))[D1]["small"] == {"hours_unmatched": True}
    assert not [unit for unit in await _units(gateway) if unit["kind"] == "hour"]
    body = await _get(client, to="2026-10-01", bucket="hour")
    assert {row["state"] for row in body["series"]} == {"not_counted"}
    assert body["totals"]["requests"] == 6


async def test_an_agents_conversations_are_kept_with_it(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    """From the request log, per agent of five people or more, for the day in the usage time zone."""
    await set_usage(gateway, time_zone="Europe/Berlin")
    await usage(gateway, D1, _people("a", 6), agent="helper")
    for n, minute in enumerate((0, 10, 20)):
        await request_log(gateway, f"a{n}", _at(D1, 10, minute), agent_id="helper", conversation_id=f"c{n}")
    await request_log(gateway, "a0", _at(D1, 11), agent_id="helper", conversation_id="c0")
    await request_log(gateway, "a1", _at(D1, 22, 30), agent_id="helper", conversation_id="next-day")

    await close(gateway, D1)

    agents = [unit for unit in await _units(gateway) if unit["kind"] == "agent"]
    assert [(unit["key"], unit["conversations"]) for unit in agents] == [("helper", 3)]


def test_days_past_the_daily_retention_are_gone() -> None:
    found = closed_figures.closed_range(DayRange(D1, D3), {}, D3, 5, oldest=D2)

    assert found.states == {D1: "gone", D2: "shown", D3: "shown"}
    assert found.left_out() == {"under_k": 0, "not_counted": 0, "open": 0, "gone": 1}


async def test_the_longest_range_answers_in_good_time(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    """1,830 closed days, each with three agents and four teams: well under the request timeout."""
    first = D1 - timedelta(days=1829)
    top, side, other = [await _team(gateway, name) for name in ("Top", "Side", "Other")]
    sub = await _team(gateway, "Sub", top)
    await gateway.execute(
        text("""
            INSERT INTO usage_closed_day (day, time_zone, counted, people, requests, input_tokens, cost, small,
                frozen_at)
            SELECT d::date, 'UTC', true, 40, 400, 4000, '{"EUR": "1.5"}', '{}', now()
            FROM generate_series(CAST(:first AS date), CAST(:last AS date), interval '1 day') AS d
        """),
        {"first": first, "last": D1},
    )
    units = [
        ("agent", "a1", None, 1, 10, 10, 10, 100), ("agent", "a2", None, 2, 12, 12, 22, 120),
        ("agent", "a3", None, 3, 18, 18, 40, 180),
        ("home", None, [top], None, 8, 8, None, 80), ("home", None, [top, sub], None, 8, 8, None, 80),
        ("home", None, [side], None, 12, 12, None, 120), ("home", None, [other], None, 12, 12, None, 120),
        ("team", None, [top], None, 16, 16, None, 160), ("team", None, [top, sub], None, 8, 8, None, 80),
        ("team", None, [side], None, 12, 12, None, 120), ("team", None, [other], None, 12, 12, None, 120),
    ]
    for kind, key, path, rank, people, most, upto, requests in units:
        await gateway.execute(
            text("""
                INSERT INTO usage_closed_unit (day, kind, key, path, rank, people, most, people_upto, requests,
                    input_tokens, cost)
                SELECT d::date, CAST(:kind AS varchar(16)), CAST(:key AS text), CAST(:path AS varchar(128)[]),
                    CAST(:rank AS int), CAST(:people AS int), CAST(:most AS int), CAST(:upto AS int),
                    CAST(:requests AS bigint), CAST(:requests AS bigint) * 10, '{"EUR": "0.25"}'
                FROM generate_series(CAST(:first AS date), CAST(:last AS date), interval '1 day') AS d
            """),
            {"kind": kind, "key": key, "path": path, "rank": rank, "people": people, "most": most, "upto": upto,
             "requests": requests, "first": first, "last": D1},
        )
    span = {"from": first.isoformat(), "to": D1.isoformat()}

    took: dict[str, float] = {}
    for group_by, bucket in (("agent", "day"), ("team", "month")):
        start = time.perf_counter()
        body = await _get(client, **span, group_by=group_by, bucket=bucket)
        took[group_by] = time.perf_counter() - start
        assert body["totals"]["requests"] == 400 * 1830 and body["days_left_out"]["open"] == 0
    print(f"1,830 days: {took}")  # noqa: T201 - the measured time, for the change description
    assert max(took.values()) < 20, took
