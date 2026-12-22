"""The usage page's figures, from closed days alone (``closed.py``): each a sum of whole days' figures.

- **A day shows** once it is closed and counted, when at least k people used the instance that day, or
  nobody did. Every other day counts nowhere: not in the totals, a month, a row or an ``other`` row. Days not
  closed yet (today, yesterday) count from when they close; the answer says how many days it left out.
- **Rows.** Per day shown, the agents, models or providers are hidden as ``suppression.hide`` would hide them,
  and the team tree is built as ``tree.rows`` builds it, each with that day's figures alone; a range's row
  adds up the days it is shown on, and an ``other`` row the days it carries figures on. So the difference of
  two answers is a sum of whole days' rows that were each shown, and no answer changes once a day is closed.
- **Months** add up their days shown. **Hours** show only on days shown whose hours add up to the day,
  hidden with their day (``suppression.hide_nested``).
- **Days past the daily retention** count nowhere either (``gone``): their closed days are deleted.
- **People** of a range, a row or the totals: the largest count of one day shown (a lower bound over several
  days), so that it too never changes once the days are closed.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.services.teams import Tree
from faden_backend.services.usage import tree
from faden_backend.services.usage.closed import Day, Unit
from faden_backend.services.usage.measures import Measures, hidden
from faden_backend.services.usage.rollups import DayRange
from faden_backend.services.usage.suppression import Cell, hide_nested

#: What a day of the range is (``state`` in the series).
SHOWN = "shown"
UNDER_K = "under_k"
NOT_COUNTED = "not_counted"
OPEN = "open"
#: A day past the daily retention, or an hour of a day shown past the hourly one.
GONE = "gone"


@dataclass
class Closed:
    """The closed days of a range, and what each day of the range is."""

    days: dict[date, Day]
    states: dict[date, str]
    k: int

    @property
    def shown(self) -> list[Day]:
        """The days shown, oldest first (a day without figures kept counts as nobody's)."""
        return [self.days[day] for day, state in self.states.items() if state == SHOWN and day in self.days]

    def left_out(self) -> dict[str, int]:
        """How many days of the range count nowhere, and why."""
        counts = dict.fromkeys((UNDER_K, NOT_COUNTED, OPEN, GONE), 0)
        for state in self.states.values():
            if state in counts:
                counts[state] += 1
        return counts


def state_of(found: Day | None, day: date, newest: date | None, k: int, oldest: date | None = None) -> str:
    """What *day* is: shown, under k, not counted (a time-zone change), open (not closed yet), or gone.

    *oldest*: the first day the daily retention keeps; the days before it are deleted (``closed.purge``).
    """
    if found is None:
        if oldest is not None and day < oldest:
            return GONE
        return OPEN if newest is None or day > newest else SHOWN  # before the first day of use
    if not found.counted:
        return NOT_COUNTED
    if found.small.get("under"):
        return UNDER_K
    if found.people >= k or (found.measures.requests == 0 and found.people == 0):
        return SHOWN
    return UNDER_K


def closed_range(
    days: DayRange, found: dict[date, Day], newest: date | None, k: int, oldest: date | None = None,
) -> Closed:
    """The range's closed days and the state of every day of it (*oldest*: as :func:`state_of`)."""
    states: dict[date, str] = {}
    day = days.first
    while day <= days.last:
        states[day] = state_of(found.get(day), day, newest, k, oldest)
        day = date.fromordinal(day.toordinal() + 1)
    return Closed(days=found, states=states, k=k)


async def people_on(gw: AsyncSession, days: Iterable[date], floor: int) -> int:
    """Distinct people on *days* (from the per-person rollup), and at least *floor*."""
    wanted = sorted(set(days))
    if not wanted:
        return floor
    found = await gw.execute(
        text("SELECT COUNT(DISTINCT user_id) FROM usage_daily_person WHERE day = ANY(:days)"),
        {"days": wanted},
    )
    return max(floor, int(found.scalar_one() or 0))


def totals(closed: Closed) -> Measures:
    """The days shown, added up."""
    found = Measures()
    for day in closed.shown:
        found.merge(day.measures)
    return found


# ── The series ──────────────────────────────────────────────────────


def _entry(period: str, state: str, figures: Measures | None, **more: Any) -> dict[str, Any]:
    shown = state == SHOWN and figures is not None
    return {
        "period": period, "suppressed": not shown, "state": state,
        **(figures.as_json() if shown and figures is not None else hidden()), **more,
    }


def series(
    closed: Closed, periods: list[Hashable], bucket: str, text_of: Callable[[Any], str],
) -> list[dict[str, Any]]:
    """Every day or month of the range: its figures, or none and why."""
    found: list[dict[str, Any]] = []
    for period in periods:
        first = cast(date, period)
        if bucket == "day":
            kept = closed.days.get(first)
            found.append(_entry(text_of(first), closed.states[first], kept.measures if kept else Measures()))
            continue
        days = [day for day in closed.states if (day.year, day.month) == (first.year, first.month)]
        states = [closed.states[day] for day in days]
        figures = Measures()
        for day in days:
            if closed.states[day] == SHOWN and day in closed.days:
                figures.merge(closed.days[day].measures)
        state = next((each for each in (SHOWN, OPEN, NOT_COUNTED, UNDER_K, GONE) if each in states), SHOWN)
        left = sum(1 for each in states if each != SHOWN)
        found.append(_entry(text_of(first), state, figures, days_left_out=left))
    return found


async def _hidden_hours(day: Day, k: int) -> set[str]:
    """The hours of a day shown that carry no figures (``period_text``).

    Its hours are protected against the day like the days of a month (``suppression.hide_nested``): those
    under k (one cell for all those a closed day keeps no figures of), and with them the smallest ones shown
    until those hidden hold k people at least.
    """
    cells: dict[Hashable, Cell] = {
        unit.key: Cell(key=unit.key, measures=unit.measures, floor=unit.people)
        for unit in day.units.get("hour", []) if unit.key is not None
    }
    small = [str(hour) for hour in day.small.get("hours") or []]
    if small:
        cells["small"] = Cell(key="small", floor=1)
    if not cells:
        return set()

    def whole(_key: Hashable) -> Hashable:
        return None

    def of_day(_key: Hashable) -> Hashable:
        return day.day

    async def together(_level: int, group: list[Cell]) -> int:
        return max(cell.floor for cell in group)

    levels: list[dict[Hashable, Cell]] = [
        {day.day: Cell(key=day.day, measures=day.measures, floor=day.people)}, cells,
    ]
    found = await hide_nested(levels, [whole, of_day], day.people, k, together)
    return {str(key) for key in found[1] if key != "small"} | set(small)


async def hour_series(
    closed: Closed, hours: list[Hashable], day_of: Callable[[Any], date], text_of: Callable[[Any], str],
) -> list[dict[str, Any]]:
    """Every UTC hour of the range: figures only on days shown, the hours of fewer than k people hidden.

    The hours of a day they do not add up to count nowhere (``not_counted``).
    """
    kept: dict[str, Unit] = {}
    hidden_hours: set[str] = set()
    for shown in closed.shown:
        if shown.hours_kept and not shown.small.get("hours_unmatched"):
            hidden_hours |= await _hidden_hours(shown, closed.k)
            kept.update({unit.key: unit for unit in shown.units.get("hour", []) if unit.key is not None})
    entries: list[dict[str, Any]] = []
    for hour in hours:
        key, day = text_of(hour), day_of(hour)
        state = closed.states.get(day, OPEN)
        found = closed.days.get(day)
        if state == SHOWN and found is not None and not found.hours_kept:
            state = GONE
        elif state == SHOWN and found is not None and found.small.get("hours_unmatched"):
            state = NOT_COUNTED
        elif state == SHOWN and key in hidden_hours:
            state = UNDER_K
        unit = kept.get(key)
        entries.append(_entry(key, state, unit.measures if unit is not None else Measures()))
    return entries


# ── Agents, models, providers ───────────────────────────────────────


def _hidden_on(day: Day, units: list[Unit], small: int | None, k: int) -> tuple[int, int] | None:
    """How many of the day's units ``suppression.hide`` hides (a prefix of their order), and their people.

    ``None``: nothing hidden. The hidden ones hold at least the people up to the last of them, and at least
    the day's people less at most those of the units shown (together, all units are the whole day).
    """
    under = sum(1 for unit in units if unit.people < k)
    if small is None and not under:
        return None

    def together(count: int) -> int:
        upto = units[count - 1].people_upto or 0 if count else small or 0
        rest = [unit.most for unit in units[count:]]
        if all(each is not None for each in rest):
            upto = max(upto, day.people - sum(each for each in rest if each is not None))
        return upto

    count = under
    while together(count) < k and count < len(units):
        count += 1
    return count, together(count)


def unit_days(closed: Closed, kind: str, key: str) -> dict[date, tuple[str, Unit | None]]:
    """Per day of the range: what one agent, model or provider is that day, and its unit where shown.

    Shown where the Usage page's rows of *kind* show it that day (the same prefix hidden, ``_hidden_on``).
    Where it has no unit shown that day: ``under_k``, whether fewer than k people used it or nobody did. A
    zero would tell the two apart, and with them the days a small group used it. Only a day nobody used at
    all shows (with no figures). Every other day keeps its own state.
    """
    found: dict[date, tuple[str, Unit | None]] = {}
    for day, state in closed.states.items():
        kept = closed.days.get(day)
        if state != SHOWN or kept is None:
            found[day] = (state, None)
            continue
        units = kept.units.get(kind, [])
        hidden = _hidden_on(kept, units, kept.small.get(kind), closed.k)
        count = hidden[0] if hidden is not None else 0
        unit = next((each for each in units[count:] if each.key == key), None)
        if unit is not None:
            found[day] = (SHOWN, unit)
        elif kept.people == 0 and kept.measures.requests == 0:
            found[day] = (SHOWN, None)
        else:
            found[day] = (UNDER_K, None)
    return found


@dataclass
class _Row:
    measures: Measures
    people: int


async def groups(
    closed: Closed, kind: str, label: Callable[[Iterable[Hashable]], Any],
) -> list[dict[str, Any]]:
    """The agents, models or providers of the range, and one ``other`` row for those hidden."""
    k = closed.k
    rows: dict[str | None, _Row] = {}
    other = Measures()
    other_found = other_shown = False
    for day in closed.shown:
        units = day.units.get(kind, [])
        hidden_part = _hidden_on(day, units, day.small.get(kind), k)
        count = hidden_part[0] if hidden_part is not None else 0
        shown_part = Measures()
        for unit in units[count:]:
            row = rows.setdefault(unit.key, _Row(Measures(), 0))
            row.measures.merge(unit.measures)
            row.people = max(row.people, unit.people)
            shown_part.merge(unit.measures)
        if hidden_part is not None:
            other_found = True
            if hidden_part[1] >= k:
                other.merge(day.measures.minus(shown_part))
                other_shown = True
    names = await label(rows)
    found = [
        {
            "key": key, "label": names.get(key), "other": False, "people": row.people, "suppressed": False,
            **row.measures.as_json(),
        }
        for key, row in sorted(
            rows.items(), key=lambda item: (item[0] is None, str(names.get(item[0]) or item[0])),
        )
    ]
    if other_found:
        found.append({
            "key": None, "label": None, "other": True, "people": None, "suppressed": True,
            **(other.as_json() if other_shown else hidden()),
        })
    return found


# ── The team tree ───────────────────────────────────────────────────


def _part(unit: Unit) -> tree.Part:
    return tree.Part(measures=_copy(unit.measures), floor=unit.people, most=unit.most)


def _copy(measures: Measures) -> Measures:
    found = Measures()
    found.merge(measures)
    return found


def _add(parts: dict[tree.Path, tree.Part], path: tree.Path, unit: Unit) -> None:
    part = parts.setdefault(path, tree.Part(most=0))
    part.measures.merge(unit.measures)
    part.floor = max(part.floor, unit.people)
    part.most = (part.most or 0) + (unit.most or unit.people)


@dataclass
class _TeamDay:
    built: dict[tree.Structure, tree.Built]
    moves: tree.Moves


def _team_day(day: Day, now_tree: Tree) -> _TeamDay:
    """Both structures of one closed day, and what moved between them."""
    homes = day.units.get("home", [])
    recorded = tree.Built(whole=tree.Part(measures=day.measures, floor=day.people))
    current = tree.Built(whole=tree.Part(measures=day.measures, floor=day.people))
    moves = tree.Moves()
    placed: dict[tree.Path, tree.Path] = {}
    kept = Measures()
    for unit in homes:
        kept.merge(unit.measures)
        if unit.path is None:
            recorded.unassigned = _part(unit)
            current.unassigned = _part(unit)
            continue
        now = tree.path_of(unit.path[-1], list(unit.path), "current", now_tree) or unit.path
        placed[unit.path] = now
        recorded.direct[unit.path] = _part(unit)
        _add(current.direct, now, unit)
        for size in range(1, len(now) + 1):
            _add(current.subtree, now[:size], unit)
        moves.add_part(unit.path, now, unit.measures, unit.people)
    for unit in day.units.get("team", []):
        if unit.path is None:
            continue
        recorded.subtree[unit.path] = _part(unit)
        # A team's people as recorded are at least those of every team today that holds all of its usage.
        below = [now for path, now in placed.items() if path[: len(unit.path)] == unit.path]
        common = _common(below)
        for size in range(1, len(common) + 1):
            part = current.subtree.get(common[:size])
            if part is not None:
                part.floor = max(part.floor, unit.people)
    small = day.small.get("team")
    if small is not None:
        for built in (recorded, current):
            built.direct[()] = tree.Part(measures=day.measures.minus(kept), floor=int(small))
    return _TeamDay(built={"recorded": recorded, "current": current}, moves=moves)


def _common(paths: list[tree.Path]) -> tree.Path:
    if not paths:
        return ()
    first = paths[0]
    size = 0
    while size < len(first) and all(len(path) > size and path[size] == first[size] for path in paths):
        size += 1
    return first[:size]


async def team_tree(
    closed: Closed,
    structure: tree.Structure,
    now_tree: Tree,
    label: Callable[[Iterable[Hashable]], Any],
) -> list[dict[str, Any]]:
    """The teams as a tree (``tree.rows``) per day shown, added up over the range (``tree.merge``)."""
    k = closed.k
    team_days = {day.day: _team_day(day, now_tree) for day in closed.shown}
    keys: set[str] = set()
    for team_day in team_days.values():
        for each in team_day.built.values():
            keys |= {step for path in each.subtree for step in path}
    names = await label(keys)
    per_day = [
        tree.rows(team_day.built, structure, k, names.get, team_day.moves.small(k), keep_measures=True)
        for team_day in team_days.values()
    ]
    return tree.merge(per_day, names.get)
