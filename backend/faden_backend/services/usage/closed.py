"""Closed days: a day's usage figures, frozen once the gateway's rollups for it are final.

The usage page answers from closed days alone (``closed_figures.py``). A day is shown only once it is closed,
and what it shows never changes after that: not when a late record reaches the log, not when the gateway
folds or deletes its rollups. So no two answers differ by part of a day, and the difference of any two answers
is a sum of whole days' figures that were each shown.

**When a day closes.** The rollup job (``gateway/faden_gateway/services/gateway/usage_rollup.py``) writes the
current and the previous day again on every run, and older days no more. Day *d* is final once a run started
on day *d* + 2 (in the usage time zone) and the hours are rolled up to the end of *d*; it closes ``MARGIN``
later (:func:`settled_through`). A loop in every backend worker (``web/lifespan.py``) freezes the closed days
under a lock, in order, from the oldest day of the daily rollups on the first run.

**What a closed day keeps**: no person, and no figures about fewer than ``K_FLOOR`` people (5, the smallest
k there is), so nothing of the kind outlives the per-person retention:

- the day: its figures and its people. A day of fewer than 5 people keeps only that it was used
  (``small["under"]``): it shows under no k;
- per agent, model and provider of at least 5 people: its figures, its people (at least ``people``, at most
  ``most``), its place in the order ``suppression.hide`` hides cells in (``rank``: fewest people first), and
  the people of all cells up to it (``people_upto``). The smaller ones come first in that order: of them only
  that there are some is kept, with their people together where those are 5 or more (``small``, else 0).
  What they used is not kept: it is the day's figures less the kept cells', as the gateway's own fold
  (``usage_rollup._fold``) keeps small cells beyond the per-person retention;
- per team the people whose usage group it is (``home``, under the team path recorded at the time). Where
  those are fewer than 5, their usage counts toward the team above, up to the top, where it goes into the
  top level's ``other`` row (``small["team"]``, as above). And per team with its sub-teams, its people
  (``team``);
- per hour of at least 5 people its figures; of the smaller hours only which they were. Hours are protected
  against their day, so they are kept only where they add up to it exactly; else none (``small``
  ``hours_unmatched``): a person erased after the hours were final, a late record, or a time zone with a
  half-hour offset (its days do not begin on a UTC hour) would leave a rest the hours do not show;
- per agent its conversations (``conversations``), counted from the request log while it holds the day;
- per agent and kind the apps' events, where 5 or more people sent them (``closed_events.freeze``;
  ``events_kept`` marks the day).

People are counted exactly from the per-person rollup while it still holds the day; a day frozen later (on
the first run after an upgrade) has only each cell's own count, a lower bound that errs towards hiding.

**A time-zone change** (:func:`mark_time_zone_change`): the days not closed yet, up to today in either zone,
are closed at once as not counted (their rollups may be cut in either zone). Days closed before keep the old
zone, days after take the new. The usage settings page marks them when it changes the zone; a change made
elsewhere (the system settings, the setup wizard) is found on the next pass, which finds the newest closed
day in another zone. By then the gateway may have cut the last days in the new zone, so that pass closes
nothing in the old one: every day not closed yet counts nowhere.
"""

from __future__ import annotations

import calendar
import logging
from collections.abc import Hashable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.usage_closed import UsageClosedDay, UsageClosedUnit
from faden_backend.services.usage import closed_events
from faden_backend.services.usage.config import K_FLOOR, UsageSettings
from faden_backend.services.usage.measures import COUNTS, Measures
from faden_backend.services.usage.rollups import DayRange
from faden_backend.services.usage.tree import Path

log = logging.getLogger(__name__)

#: How long after the rollups for a day are final it closes.
MARGIN = timedelta(hours=1)
#: Days frozen in one transaction.
BATCH = 31
#: Days frozen at most in the old time zone when it changes (the longest range the page takes).
CATCH_UP = 1830
#: The advisory lock one worker freezes under at a time (``pg_try_advisory_xact_lock``).
LOCK = 7_536_215_048
#: The kinds of a closed day's units with a place in the hiding order, and their columns in the rollups.
FLAT: dict[str, str] = {
    "agent": "agent_id",
    "model": "model_alias",
    "provider": "provider",
}
#: Their columns in the per-person rollup (which has no provider).
PERSON_COLUMNS = {"agent": "agent_id", "model": "model_alias"}


# ── Freezing ────────────────────────────────────────────────────────


@dataclass
class _Cell:
    """Rollup rows summed: figures, the largest row's ``people``, the sum of them, the people known by id."""

    measures: Measures = field(default_factory=Measures)
    floor: int = 0
    total: int = 0
    users: set[str] = field(default_factory=set)

    def add(self, row: Mapping[Any, Any]) -> None:
        people = int(row.get("people") or 0)
        self.measures.add(row)
        self.floor = max(self.floor, people)
        self.total += people

    def merge(self, other: _Cell) -> None:
        self.measures.merge(other.measures)
        self.floor = max(self.floor, other.floor)
        self.total += other.total
        self.users |= other.users

    @property
    def people(self) -> int:
        """At least this many distinct people."""
        return max(self.floor, len(self.users))

    @property
    def most(self) -> int:
        """At most this many: the rows' own counts added up.

        Not the count by id: a person erased before the day closed is in the figures and the rows' counts,
        but no longer in the per-person rollup.
        """
        return max(self.total, self.people)

    @property
    def empty(self) -> bool:
        return self.measures.requests == 0 and self.people == 0


def recorded_path(group_id: Any, group_path: Any) -> Path | None:
    """The team path a rollup row was recorded under (``tree.path_of``, as recorded); ``None``: no team."""
    if group_path:
        return tuple(str(step) for step in group_path)
    return (str(group_id),) if group_id is not None else None


def _kept(people: int) -> int:
    """The people of what was folded, as kept: a count under 5 is kept as 0 (some, fewer than 5)."""
    return people if people >= K_FLOOR else 0


def _unit(day: date, kind: str, cell: _Cell, **values: Any) -> dict[str, Any]:
    return {
        "day": day, "kind": kind, "key": None, "path": None, "rank": None, "people_upto": None,
        "people": cell.people, "most": cell.most, **cell.measures.stored(), **values,
    }


def _flat(
    day: date, kind: str, rows: list[Any], persons: list[Any],
) -> tuple[list[dict[str, Any]], int | None]:
    """The kept units of one kind, and the people of the folded ones together (``None``: none folded)."""
    column = FLAT[kind]
    cells: dict[Hashable, _Cell] = {}
    for row in rows:
        cells.setdefault(row[column], _Cell()).add(row)
    person_column = PERSON_COLUMNS.get(kind)
    if person_column is not None:
        for person in persons:
            found = cells.get(person[person_column])
            if found is not None:
                found.users.add(str(person["user_id"]))
    order = sorted(
        ((key, cell) for key, cell in cells.items() if not cell.empty),
        key=lambda item: (item[1].people, item[1].measures.requests, str(item[0])),
    )
    units: list[dict[str, Any]] = []
    folded: int | None = None
    users: set[str] = set()
    floor = 0
    for rank, (key, cell) in enumerate(order, start=1):
        users |= cell.users
        floor = max(floor, cell.people)
        upto = max(floor, len(users))
        if cell.people < K_FLOOR:
            folded = _kept(upto)
            continue
        name = None if key is None else str(key)
        units.append(_unit(day, kind, cell, key=name, rank=rank, people_upto=upto))
    return units, folded


def _teams(day: date, rows: list[Any], persons: list[Any]) -> tuple[list[dict[str, Any]], int | None]:
    """The ``home`` and ``team`` units, and the people of what was folded to the top (``None``: nothing)."""
    homes: dict[Path | None, _Cell] = {}
    for row in rows:
        homes.setdefault(recorded_path(row["group_id"], row["group_path"]), _Cell()).add(row)
    for person in persons:
        found = homes.get(recorded_path(person["group_id"], person["group_path"]))
        if found is not None:
            found.users.add(str(person["user_id"]))
    top = _Cell()
    depth = max((len(path) for path in homes if path is not None), default=0)
    for size in range(depth, 0, -1):
        for deep in [each for each in homes if each is not None and len(each) == size]:
            if homes[deep].people >= K_FLOOR:
                continue
            small = homes.pop(deep)
            (homes.setdefault(deep[:-1], _Cell()) if size > 1 else top).merge(small)
    if None in homes and homes[None].people < K_FLOOR:
        top.merge(homes.pop(None))
    teams: dict[Path, _Cell] = {}
    for home, cell in homes.items():
        for size in range(1, len(home) + 1 if home is not None else 1):
            teams.setdefault(home[:size], _Cell()).merge(cell)  # type: ignore[index]
    units = [
        _unit(day, "home", cell, path=list(home) if home is not None else None)
        for home, cell in homes.items()
    ]
    units += [_unit(day, "team", cell, path=list(team)) for team, cell in teams.items()]
    return units, (None if top.empty else _kept(top.people))


async def freeze_day(
    session: AsyncSession, gw: AsyncSession, day: date, zone: ZoneInfo, now: datetime,
) -> bool:
    """Freeze *day*, cut in *zone*; ``False``: it is closed already (by another worker, or not counted)."""
    from faden_backend.web.api.usage.common import utc_bounds  # noqa: PLC0415  (no import cycle)

    measures = ", ".join(COUNTS)
    rows = (await gw.execute(
        text(f"""
            SELECT group_id, group_path, agent_id, model_alias,
                   CAST(provider_instance_id AS TEXT) AS provider, currency,
                   COALESCE(people, 0) AS people, {measures}, cost
            FROM usage_daily WHERE day = :day
        """),  # noqa: S608 - only the fixed measure names are formatted in
        {"day": day},
    )).mappings().all()
    persons = (await gw.execute(
        text("""
            SELECT DISTINCT user_id, group_id, group_path, agent_id, model_alias
            FROM usage_daily_person WHERE day = :day
        """),
        {"day": day},
    )).mappings().all()
    start, end = utc_bounds(DayRange(day, day), zone)
    conversations = await _conversations(gw, day, zone)
    hours = (await gw.execute(
        text(f"""
            SELECT hour, currency, COALESCE(people, 0) AS people, {measures}, cost
            FROM usage_hourly WHERE hour >= :start AND hour < :end
        """),  # noqa: S608 - only the fixed measure names are formatted in
        {"start": start, "end": end},
    )).mappings().all()
    whole = _Cell()
    for row in rows:
        whole.add(row)
    whole.users = {str(person["user_id"]) for person in persons}
    if whole.people < K_FLOOR:
        return await _freeze_small_day(session, gw, day, zone, now, used=not whole.empty)
    units: list[dict[str, Any]] = []
    small: dict[str, Any] = {}
    for kind in FLAT:
        kept, folded = _flat(day, kind, list(rows), list(persons))
        if kind == "agent":
            for unit in kept:
                unit["conversations"] = conversations.get(unit["key"])
        units += kept
        if folded is not None:
            small[kind] = folded
    kept, folded = _teams(day, list(rows), list(persons))
    units += kept
    if folded is not None:
        small["team"] = folded
    units += _hours(day, whole.measures, list(hours), small)
    made = await _insert_day(
        session, day, zone, now, figures=whole.measures, people=whole.people, small=small,
    )
    if not made:
        return False
    if units:
        await session.execute(pg_insert(UsageClosedUnit), units)
    await closed_events.freeze(session, gw, day, zone)
    return True


async def _freeze_small_day(
    session: AsyncSession, gw: AsyncSession, day: date, zone: ZoneInfo, now: datetime, *, used: bool,
) -> bool:
    """A day of fewer than 5 people: only whether it was used. A day nobody used shows, so do its events."""
    made = await _insert_day(
        session, day, zone, now, figures=Measures(), people=0, small={"under": True} if used else {},
    )
    if made and not used:
        await closed_events.freeze(session, gw, day, zone)
    return made


#: How far a day's cost may differ from its hours' (each rollup row's cost is rounded to 10 places).
COST_SLACK = Decimal("0.000001")


def _adds_up(day: Measures, hours: Iterable[_Cell]) -> bool:
    """Whether the hours add up to the day exactly (cost: up to the rounding of the rollup rows)."""
    total = Measures()
    for cell in hours:
        total.merge(cell.measures)
    if total.counts != day.counts:
        return False
    currencies = set(total.cost) | set(day.cost)
    return all(
        abs(total.cost.get(each, Decimal(0)) - day.cost.get(each, Decimal(0))) <= COST_SLACK
        for each in currencies
    )


async def _conversations(gw: AsyncSession, day: date, zone: ZoneInfo) -> dict[str, int]:
    """Per agent, the conversations of *day* in *zone* from the request log (none once it is purged)."""
    start = datetime.combine(day, time(), zone)
    end = datetime.combine(day + timedelta(days=1), time(), zone)
    found = await gw.execute(
        text("""
            SELECT CAST(agent_id AS TEXT) AS agent, COUNT(DISTINCT conversation_id) AS conversations
            FROM llm_gateway_request_log
            WHERE agent_id IS NOT NULL AND created_at >= :start AND created_at < :end
            GROUP BY agent_id
        """),
        {"start": start, "end": end},
    )
    return {str(row["agent"]): int(row["conversations"]) for row in found.mappings()}


def _hours(day: date, figures: Measures, rows: list[Any], small: dict[str, Any]) -> list[dict[str, Any]]:
    """The ``hour`` units of a day with *figures*, the smaller hours noted in *small*: none if not exact."""
    from faden_backend.web.api.usage.common import period_text  # noqa: PLC0415  (no import cycle)

    per_hour: dict[datetime, _Cell] = {}
    for row in rows:
        per_hour.setdefault(row["hour"], _Cell()).add(row)
    if not _adds_up(figures, per_hour.values()):
        small["hours_unmatched"] = True
        return []
    small_hours = sorted(period_text(hour) for hour, cell in per_hour.items() if cell.floor < K_FLOOR)
    if small_hours:
        small["hours"] = small_hours
    return [
        _unit(day, "hour", cell, key=period_text(hour))
        for hour, cell in per_hour.items() if cell.floor >= K_FLOOR
    ]


async def _insert_day(
    session: AsyncSession, day: date, zone: ZoneInfo, now: datetime, *, figures: Measures, people: int,
    small: dict[str, Any],
) -> bool:
    """The closed day's row; ``False`` when the day is closed already."""
    made = await session.execute(
        pg_insert(UsageClosedDay)
        .values(
            day=day, time_zone=zone.key, counted=True, people=people, small=small, frozen_at=now,
            events_kept=True, **figures.stored(),
        )
        .on_conflict_do_nothing(index_elements=["day"])
        .returning(UsageClosedDay.day),
    )
    return made.scalar_one_or_none() is not None


async def settled_through(gw: AsyncSession, zone: ZoneInfo) -> date | None:
    """The newest day whose rollups are final, ``MARGIN`` ago (``None``: the rollup job has not run)."""
    row = (await gw.execute(
        text("SELECT backfilled_through, last_run_at FROM usage_rollup_state WHERE id = 1"),
    )).mappings().first()
    if row is None or row["last_run_at"] is None or row["backfilled_through"] is None:
        return None
    by_run = (row["last_run_at"] - MARGIN).astimezone(zone).date() - timedelta(days=2)
    by_hours = (row["backfilled_through"] - MARGIN).astimezone(zone).date() - timedelta(days=1)
    return min(by_run, by_hours)


def months_before(day: date, months: int) -> date:
    """*day*, *months* months earlier (the last day of a shorter month)."""
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


async def freeze_pending(
    session: AsyncSession, gw: AsyncSession, config: UsageSettings, now: datetime, *, limit: int = BATCH,
) -> list[date]:
    """Freeze up to *limit* closed days after the newest one closed (first: from the oldest rollup day).

    The newest day closed in another time zone: the zone changed since, elsewhere than on the usage settings
    page (:func:`mark_time_zone_change`). The gateway may have cut the last days in the new zone already, so
    none is closed in the old one.
    """
    latest = (await session.execute(
        select(UsageClosedDay.time_zone).order_by(UsageClosedDay.day.desc()).limit(1),
    )).scalar_one_or_none()
    if latest is not None and latest != config.time_zone:
        await mark_time_zone_change(session, None, replace(config, time_zone=latest), config.time_zone, now)
    return await _freeze_settled(session, gw, config, now, limit)


async def _freeze_settled(
    session: AsyncSession, gw: AsyncSession, config: UsageSettings, now: datetime, limit: int,
) -> list[date]:
    zone = config.zone
    last = await settled_through(gw, zone)
    if last is None:
        return []
    newest = (await session.execute(
        select(func.max(UsageClosedDay.day)).where(UsageClosedDay.counted),
    )).scalar_one_or_none()
    if newest is not None:
        first = newest + timedelta(days=1)
    else:
        oldest = (await gw.execute(text("SELECT MIN(day) FROM usage_daily"))).scalar_one_or_none()
        if oldest is None:
            return []
        first = oldest
    first = max(first, months_before(now.astimezone(zone).date(), config.daily_retention_months))
    frozen: list[date] = []
    day = first
    while day <= last and len(frozen) < limit:
        if await freeze_day(session, gw, day, zone, now):
            frozen.append(day)
        day += timedelta(days=1)
    return frozen


async def purge(session: AsyncSession, config: UsageSettings, now: datetime) -> None:
    """Delete closed days past the daily retention, and their hours past the hourly one."""
    today = now.astimezone(config.zone).date()
    oldest = months_before(today, config.daily_retention_months)
    await session.execute(delete(UsageClosedDay).where(UsageClosedDay.day < oldest))
    before = today - timedelta(days=config.hourly_retention_days)
    await session.execute(
        delete(UsageClosedUnit).where(UsageClosedUnit.kind == "hour", UsageClosedUnit.day < before),
    )
    await session.execute(
        text("""
            UPDATE usage_closed_day SET hours_kept = false, small = small - 'hours' - 'hours_unmatched'
            WHERE day < :before AND hours_kept
        """),
        {"before": before},
    )


async def run_pass(
    session: AsyncSession, gw: AsyncSession, config: UsageSettings, now: datetime,
) -> list[date]:
    """One worker's pass under the lock: purge, then freeze a batch of closed days (``[]``: none, busy)."""
    locked = (await session.execute(
        text("SELECT pg_try_advisory_xact_lock(:lock)"), {"lock": LOCK},
    )).scalar_one()
    if not locked:
        return []
    await purge(session, config, now)
    return await freeze_pending(session, gw, config, now)


async def mark_time_zone_change(
    session: AsyncSession, gw: AsyncSession | None, before: UsageSettings, new: str, now: datetime,
) -> list[date]:
    """A change of the time zone from *before*'s to *new*: the days so closed as not counted.

    First the days whose rollups are final are closed in the old zone (with *gw*, the gateway's database;
    under the lock of :func:`run_pass`). The days after the newest one closed, and yesterday, up to today in
    either zone, may be cut in either zone: they are closed as not counted. Days not counted take the new
    zone, so that a change back is not found again on the next pass.
    """
    if gw is not None:
        await session.execute(text("SELECT pg_advisory_xact_lock(:lock)"), {"lock": LOCK})
        await _freeze_settled(session, gw, before, now, CATCH_UP)
    today = {now.astimezone(ZoneInfo(zone)).date() for zone in (before.time_zone, new)}
    newest = (await session.execute(select(func.max(UsageClosedDay.day)))).scalar_one_or_none()
    day, last = min(today) - timedelta(days=1), max(today)
    if newest is not None:
        day = min(day, newest + timedelta(days=1))
    marked: list[date] = []
    while day <= last:
        made = await session.execute(
            pg_insert(UsageClosedDay)
            .values(day=day, time_zone=new, counted=False, people=0, frozen_at=now)
            .on_conflict_do_update(
                index_elements=["day"], set_={"time_zone": new}, where=UsageClosedDay.counted.is_(False),
            )
            .returning(UsageClosedDay.day),
        )
        if made.scalar_one_or_none() is not None:
            marked.append(day)
        day += timedelta(days=1)
    return marked


# ── Reading ─────────────────────────────────────────────────────────


@dataclass
class Unit:
    """One kept figure of a closed day (``UsageClosedUnit``)."""

    kind: str
    key: str | None
    path: Path | None
    rank: int | None
    people: int
    most: int | None
    people_upto: int | None
    measures: Measures
    #: Agents: the conversations of the day (``None``: not known, the request log no longer held the day).
    conversations: int | None = None


@dataclass
class Day:
    """A closed day as kept, with its units of the kinds asked for."""

    day: date
    counted: bool
    people: int
    measures: Measures
    small: dict[str, Any]
    hours_kept: bool
    units: dict[str, list[Unit]] = field(default_factory=dict)


async def load(
    session: AsyncSession, days: DayRange, kinds: Iterable[str],
) -> tuple[dict[date, Day], date | None]:
    """The closed days of *days* with their units of *kinds*, and the newest day closed and counted."""
    found: dict[date, Day] = {}
    rows = await session.execute(
        select(UsageClosedDay).where(UsageClosedDay.day.between(days.first, days.last)),
    )
    for row in rows.scalars():
        found[row.day] = Day(
            day=row.day, counted=row.counted, people=row.people,
            measures=Measures.from_stored({name: getattr(row, name) for name in (*COUNTS, "cost")}),
            small=dict(row.small or {}), hours_kept=row.hours_kept,
        )
    wanted = list(kinds)
    if wanted and found:
        units = await session.execute(
            select(
                UsageClosedUnit.day, UsageClosedUnit.kind, UsageClosedUnit.key, UsageClosedUnit.path,
                UsageClosedUnit.rank, UsageClosedUnit.people, UsageClosedUnit.most,
                UsageClosedUnit.people_upto, UsageClosedUnit.conversations,
                *(getattr(UsageClosedUnit, name) for name in COUNTS), UsageClosedUnit.cost,
            )
            .where(UsageClosedUnit.day.between(days.first, days.last), UsageClosedUnit.kind.in_(wanted))
            .order_by(UsageClosedUnit.day, UsageClosedUnit.kind, UsageClosedUnit.rank, UsageClosedUnit.id),
        )
        for unit in units.mappings():
            day = found.get(unit["day"])
            if day is None:
                continue
            path = tuple(unit["path"]) if unit["path"] is not None else None
            day.units.setdefault(unit["kind"], []).append(Unit(
                kind=unit["kind"], key=unit["key"], path=path,
                rank=unit["rank"], people=unit["people"], most=unit["most"], people_upto=unit["people_upto"],
                measures=Measures.from_stored(unit), conversations=unit["conversations"],
            ))
    newest = (await session.execute(
        select(func.max(UsageClosedDay.day)).where(UsageClosedDay.counted),
    )).scalar_one_or_none()
    return found, newest
