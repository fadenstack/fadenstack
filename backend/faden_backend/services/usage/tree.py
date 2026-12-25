"""Usage by team as a tree: each team with everything below it, at least k people per figure shown.

A person's usage counts toward their home team and every team above it. Two structures:

- ``recorded`` (the default): the path the gateway recorded with each request (``group_path``, root first),
  so a report after a reorganisation shows usage where it was booked, as Google Cloud's billing export keeps
  the ancestry at the time of use. A team moved since appears under each parent it had, once per path.
- ``current``: each home team's usage under the team's place in today's tree (``services/teams.py``).

Rows without a team (people with no home team) are "Unassigned": ``key`` null, ``other`` false.

The minimum group size (M04, M05) counts the distinct people of a team and all its sub-teams. A team under k
is not shown: it folds into its parent's ``other`` row, which holds everything of the parent that no shown
sub-team row holds (the smaller sub-teams, and the people whose home is the parent itself). That row must hold
k people, else the smallest shown sibling folds in too (complementary suppression); so the parent minus its
shown sub-teams never singles out fewer than k people. The same holds for the top level and its ``other``
row (``parent_key`` null). Counts beyond the per-person retention err towards hiding (``suppression.py``).

The two structures are protected against each other: after a team moved, a team's figure today minus its
figure as recorded is what moved with it. A team not shown in one structure (folded, or below a folded team)
is not shown in the other either, and a team whose two figures differ by a part of fewer than k people is
shown in neither (:class:`Moves`, :func:`rows`).

The usage page builds the tree once per closed day (``services/usage/closed_figures.py``) and adds the days
up with :func:`merge`. A part's people are then known from the frozen day: at least ``floor``, at most
``most``. What an ``other`` row holds is at least the parent's people minus at most those of the shown
sub-teams, so a parent shown never has an ``other`` row of fewer than k people.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from faden_backend.services.teams import Tree
from faden_backend.services.usage.measures import Measures
from faden_backend.services.usage.measures import hidden as hidden_figures

Structure = Literal["recorded", "current"]
Path = tuple[str, ...]


@dataclass
class Part:
    """Figures of a part of the tree, and its people: those known by id, and at least ``floor`` of them."""

    measures: Measures = field(default_factory=Measures)
    users: set[str] = field(default_factory=set)
    floor: int = 0
    #: At most this many distinct people; ``None``: not known.
    most: int | None = None
    #: What moved: the fewest people of the closed day's teams it holds (``Moves.add_part``).
    least: int | None = None

    @property
    def people(self) -> int:
        """At least this many distinct people."""
        return max(self.floor, len(self.users))

    @property
    def empty(self) -> bool:
        """Nothing in it."""
        return self.measures.requests == 0 and self.people == 0


def path_of(
    group_id: str | None, group_path: list[str] | None, structure: Structure, tree: Tree,
) -> Path | None:
    """The path a rollup row's usage counts toward; ``None``: Unassigned."""
    if group_id is None and not group_path:
        return None
    if structure == "recorded":
        return tuple(group_path) if group_path else (str(group_id),)
    home = str(group_id) if group_id is not None else str(group_path[-1])  # type: ignore[index]
    try:
        team = uuid.UUID(home)
    except ValueError:
        return (home,)
    if team not in tree.parents:  # a team deleted since: on its own at the top
        return (home,)
    return tuple(str(step) for step in tree.path(team))


@dataclass
class Built:
    """Every team's whole subtree, the part homed directly on each, and the Unassigned part."""

    subtree: dict[Path, Part] = field(default_factory=dict)
    direct: dict[Path, Part] = field(default_factory=dict)
    unassigned: Part = field(default_factory=Part)
    #: Everything, teams and Unassigned (a closed day); ``None``: not known.
    whole: Part | None = None
    _children: dict[Path, list[Path]] | None = field(default=None, repr=False, compare=False)

    def add_cells(self, path: Path | None, row: dict[str, Any]) -> None:
        """One summed rollup row (its figures and the largest ``people`` of its cells)."""
        for part in self._parts(path):
            part.measures.add(row)
            part.floor = max(part.floor, int(row.get("floor") or 0))

    def add_person(self, path: Path | None, user_id: str) -> None:
        """A person active on *path*."""
        for part in self._parts(path):
            part.users.add(user_id)

    def _parts(self, path: Path | None) -> list[Part]:
        if path is None:
            return [self.unassigned]
        parts = [self.subtree.setdefault(path[:n], Part()) for n in range(1, len(path) + 1)]
        return [*parts, self.direct.setdefault(path, Part())]

    def children(self, path: Path) -> list[Path]:
        """The teams right below *path* (``()``: the top teams)."""
        index = self._children
        if index is None or sum(len(found) for found in index.values()) != len(self.subtree):
            index = self._children = {}
            for each in self.subtree:
                index.setdefault(each[:-1], []).append(each)
        return list(index.get(path, []))


def _together(parts: list[Part]) -> int:
    users: set[str] = set().union(*(part.users for part in parts)) if parts else set()
    return max([len(users), *(part.people for part in parts)], default=0)


@dataclass
class Moves:
    """Per team, what one structure books under it and the other does not: what moved with a team.

    ``away``: booked under the team as recorded, under another team today (it moved out); ``toward``: the
    other way round.
    """

    away: dict[str, Part] = field(default_factory=dict)
    toward: dict[str, Part] = field(default_factory=dict)

    def _parts(self, recorded: Path | None, current: Path | None) -> list[Part]:
        then, now = set(recorded or ()), set(current or ())
        return [
            *(self.away.setdefault(team, Part()) for team in then - now),
            *(self.toward.setdefault(team, Part()) for team in now - then),
        ]

    def add_cells(self, recorded: Path | None, current: Path | None, row: dict[str, Any]) -> None:
        """One summed rollup row, with its path in each structure."""
        for part in self._parts(recorded, current):
            part.measures.add(row)
            part.floor = max(part.floor, int(row.get("floor") or 0))

    def add_person(self, recorded: Path | None, current: Path | None, user_id: str) -> None:
        """A person active on the paths."""
        for part in self._parts(recorded, current):
            part.users.add(user_id)

    def add_part(self, recorded: Path | None, current: Path | None, measures: Measures, people: int) -> None:
        """A closed day's team (its figures, and at least *people*), with its path in each structure.

        Each such team moves whole, and may be shown on its own in the other structure: the difference of a
        team's figures between the structures can come down to the smallest of them (``least``).
        """
        for part in self._parts(recorded, current):
            part.measures.merge(measures)
            part.floor = max(part.floor, people)
            part.least = people if part.least is None else min(part.least, people)

    def small(self, k: int) -> set[str]:
        """The teams whose figures differ between the structures by a part of fewer than k people."""
        return {
            team
            for parts in (self.away, self.toward)
            for team, part in parts.items()
            if not part.empty and (part.people < k or (part.least is not None and part.least < k))
        }


def rows(
    built: dict[Structure, Built],
    structure: Structure,
    k: int,
    label: Callable[[str], str | None],
    forced: set[str] | None = None,
    *,
    keep_measures: bool = False,
) -> list[dict[str, Any]]:
    """The tree's rows in *structure*, top-down, siblings by name: shown teams, ``other`` rows, Unassigned.

    *built* holds both structures of the same rows. A team is not shown in one when it is not shown in the
    other (folded, or under a folded team), nor when it is in *forced* (``Moves.small``): repeated until no
    structure hides a team the other shows. *keep_measures*: each row keeps its figures as ``_measures``
    (``None`` where hidden), for :func:`merge`.
    """
    hidden = set(forced or ())
    while True:
        unseen: set[str] = set()
        for each in built.values():
            seen: set[Path] = set()
            found: list[dict[str, Any]] = []
            _level(each, (), k, label, found, seen, hidden)
            unseen |= {path[-1] for path in each.subtree if path not in seen}
            # An ``other`` row under k under a shown team would follow from the team minus its shown rows:
            # the team folds one level further instead.
            unseen |= {
                row["parent_key"] for row in found
                if row["other"] and row["requests"] is None and row["parent_key"] is not None
            }
        if unseen <= hidden:
            break
        hidden |= unseen
    found = []
    _level(built[structure], (), k, label, found, set(), hidden)
    if not keep_measures:
        for row in found:
            del row["_measures"]
    return found


def merge(days: list[list[dict[str, Any]]], label: Callable[[str], str | None]) -> list[dict[str, Any]]:
    """The rows of several days (:func:`rows`, ``keep_measures``) as one tree, in the same order.

    A team is listed when it is shown on at least one day; its figures add up those days. A parent's
    ``other`` row adds up its days' ``other`` rows that carry figures, and carries none when none does.
    ``people`` is the largest day's; the caller puts in a better count where it has one.
    """
    teams, others, unassigned = _gather(days)
    below: dict[Path, list[Path]] = {}
    for path in teams:
        below.setdefault(path[:-1], []).append(path)
    merged: list[dict[str, Any]] = []

    def emit(row: dict[str, Any]) -> None:
        figures = row.pop("_measures")
        merged.append({**row, **(figures.as_json() if figures is not None else hidden_figures())})

    def level(parent: Path) -> None:
        for path in sorted(below.get(parent, []), key=lambda path: _sort_key(label, path)):
            emit(teams[path])
            level(path)
        if not parent and unassigned is not None:
            emit(unassigned)
        if parent in others:
            emit(others[parent])

    level(())
    return merged


def _gather(
    days: list[list[dict[str, Any]]],
) -> tuple[dict[Path, dict[str, Any]], dict[Path, dict[str, Any]], dict[str, Any] | None]:
    """The days' team rows and ``other`` rows by path, and their Unassigned row, each added up."""
    teams: dict[Path, dict[str, Any]] = {}
    others: dict[Path, dict[str, Any]] = {}
    unassigned: dict[str, Any] | None = None
    for found in days:
        for row in found:
            if row["other"]:
                into = others.setdefault(tuple(row["path"]), {**row, "_measures": None})
            elif row["key"] is None:
                unassigned = into = unassigned or {**row, "_measures": None, "people": 0}
            else:
                into = teams.setdefault(tuple(row["path"]), {**row, "_measures": None, "people": 0})
            if not row["other"]:
                into["people"] = max(into["people"], row["people"])
            figures: Measures | None = row["_measures"]
            if figures is not None:
                into["_measures"] = into["_measures"] or Measures()
                into["_measures"].merge(figures)
    return teams, others, unassigned


def _sort_key(label: Callable[[str], str | None], path: Path | None) -> tuple[bool, str]:
    if path is None:
        return True, ""  # Unassigned after the teams
    return False, str(label(path[-1]) or path[-1]).lower()


def _level(
    built: Built,
    parent: Path,
    k: int,
    label: Callable[[str], str | None],
    found: list[dict[str, Any]],
    seen: set[Path],
    hidden: set[str],
) -> None:
    cells: dict[Path | None, Part] = {path: built.subtree[path] for path in built.children(parent)}
    if not parent and not built.unassigned.empty:
        cells[None] = built.unassigned
    direct = built.direct.get(parent)  # at the top: what a closed day folded there
    rest: list[Part] = [direct] if direct is not None and not direct.empty else []
    above = built.subtree.get(parent) if parent else built.whole

    def held_back(path: Path | None, part: Part) -> bool:
        return part.people < k or (path is not None and path[-1] in hidden)

    folded = [path for path, part in cells.items() if not part.empty and held_back(path, part)]
    shown = sorted(
        (path for path, part in cells.items() if not part.empty and not held_back(path, part)),
        key=lambda path: (cells[path].people, cells[path].measures.requests, str(path)),
    )

    def held_people() -> int:
        found = _together(rest + [cells[p] for p in folded])
        most = [cells[p].most for p in shown]
        if above is not None and all(each is not None for each in most):
            found = max(found, above.people - sum(each for each in most if each is not None))
        return found

    if folded or rest:
        while held_people() < k and shown:
            folded.append(shown.pop(0))
    for path in sorted(shown, key=lambda path: _sort_key(label, path)):
        part = cells[path]
        if path is None:
            found.append({
                "key": None, "label": None, "parent_key": None, "path": [], "other": False,
                "people": part.people, "suppressed": False, **part.measures.as_json(),
                "_measures": part.measures,
            })
            continue
        seen.add(path)
        found.append({
            "key": path[-1], "label": label(path[-1]), "parent_key": path[-2] if len(path) > 1 else None,
            "path": list(path), "other": False, "people": part.people, "suppressed": False,
            **part.measures.as_json(), "_measures": part.measures,
        })
        _level(built, path, k, label, found, seen, hidden)
    if folded or (rest and not parent):  # at the top, *rest* is what a closed day folded there
        found.append(_other_row(parent, rest + [cells[p] for p in folded], held_people(), k))


def _other_row(parent: Path, held: list[Part], people: int, k: int) -> dict[str, Any]:
    """The ``other`` row under *parent*: the *held* parts, with figures when they hold k people at least."""
    together = Measures()
    for part in held:
        together.merge(part.measures)
    figures = together if max(_together(held), people) >= k else None
    return {
        "key": None, "label": None, "parent_key": parent[-1] if parent else None, "path": list(parent),
        "other": True, "people": None, "suppressed": True,
        **(figures.as_json() if figures is not None else hidden_figures()), "_measures": figures,
    }
