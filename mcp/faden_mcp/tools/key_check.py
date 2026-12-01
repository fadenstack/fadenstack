"""Check that the keys a service holds open the values stored in its database, and clear what none opens.

Shared by ``check_keys`` and ``clear_unreadable``. ``python -m <package>.tools.check_keys`` runs from each
service's image (the CLI calls it before it trusts a ``.env``, for example after moving keys, when restoring
one, or before an upgrade migrates the database). It only reads: no lock, no write. For each column that
holds sealed values (the same targets a rotation re-seals) it takes the sealed tokens in key order, at most
``MAX_TOKENS`` of them, and stops at the first one that opens with either key the service holds (the current
one and, while a rotation is unfinished, the previous one). Plain text is not a token and is skipped.

A column without a token passes (``empty``), one where a token opens passes (``opened``), one whose tokens
all stay shut fails (``failed``), except a column of an ``optional`` target, which is only reported
(``optional_failed``): it is sealed by code that is not core's. A column (or its table) the database does not
have is ``not_checked``: the tools may run against a database older than the image's models, before the
upgrade migrates it. The result is grouped by the ``.env`` key that seals the column.

``python -m <package>.tools.clear_unreadable`` counts, in every sealed column, the values that are tokens
neither key opens (``unreadable``). With ``--clear --expect <what it listed>`` it removes exactly those, for
good, by the rule of each column (``Rule``: set NULL, delete the row, or seal the column's empty value).
That is one transaction that recounts under row locks first: when anything differs from what was listed,
nothing is changed. The transaction commits only after it has checked that none of the cleared kind is left
and that every value that opened before still opens. Values that open, plain text and NULL are never
touched. Columns of an ``optional`` target are only counted, never cleared.

The same file is in the backend, gateway and MCP packages (``<package>/tools/key_check.py``): the images
share no code. It names no package, so the three copies stay byte for byte the same. Nothing here logs or
returns a value or a key, only column labels and counts.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
from cryptography.fernet import InvalidToken
from sqlalchemy import column, delete, select, table, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .key_rotation import FERNET_PREFIX, Target, _batches

#: Sealed values looked at per column before giving up.
MAX_TOKENS = 100
#: What a key holds in .env instead of the key itself, when the CLI keeps the key in OpenBao.
PLACEHOLDER_PREFIX = "openbao:"


def key_problem(name: str, value: str, *, required: bool = True) -> str | None:
    """Why the key *name* cannot be used (never the value), or ``None``."""
    if value.startswith(PLACEHOLDER_PREFIX):
        return f"{name} is a placeholder for a key kept in OpenBao (`openbao:...`), not a key."
    if required and not value:
        return f"{name} is empty."
    return None


def refusal(keys: Sequence[tuple[str, str, bool]]) -> dict[str, Any] | None:
    """The answer of a tool that refuses before it reads, for the first of ``(name, value, required)``.

    ``refused`` names the ``.env`` key, so the CLI can tell "could not check" from "a key does not open".
    """
    for name, value, required in keys:
        problem = key_problem(name, value, required=required)
        if problem:
            return {"ok": False, "error": problem, "refused": name}
    return None


def _opens(target: Target, stored: str) -> bool:
    try:
        target.scheme.either.decrypt(stored.encode("ascii"))
    except (InvalidToken, UnicodeEncodeError):
        return False
    return True


# what the database has


def _present_sync(sync_conn: Any, targets: tuple[Target, ...]) -> frozenset[str]:
    inspector = sa.inspect(sync_conn)
    tables = set(inspector.get_table_names())
    columns: dict[str, set[str]] = {}
    found: set[str] = set()
    for target in targets:
        if target.table not in tables:
            continue
        if target.table not in columns:
            columns[target.table] = {c["name"] for c in inspector.get_columns(target.table)}
        if {*target.primary_key, target.column} <= columns[target.table]:
            found.add(target.label)
    return frozenset(found)


async def present(conn: AsyncConnection, targets: Sequence[Target]) -> frozenset[str]:
    """The labels of the targets whose table and columns the database has (the inspector, not errors)."""
    return await conn.run_sync(_present_sync, tuple(targets))


async def column_exists(conn: AsyncConnection, table_name: str, column_name: str) -> bool:
    """Whether the database has *column_name* in *table_name*."""

    def look(sync_conn: Any) -> bool:
        inspector = sa.inspect(sync_conn)
        if table_name not in inspector.get_table_names():
            return False
        return column_name in {c["name"] for c in inspector.get_columns(table_name)}

    return await conn.run_sync(look)


# the check


async def column_state(engine: Any, target: Target) -> str:
    """``empty``, ``opened`` or ``failed`` for one column: up to ``MAX_TOKENS`` tokens, read without locks."""
    t = table(target.table, *(column(name) for name in (*target.primary_key, target.column)))
    value = t.c[target.column]
    query = (
        select(value)
        .where(value.is_not(None), value.like(f"{FERNET_PREFIX}%"))
        .order_by(*(t.c[name] for name in target.primary_key))
        .limit(MAX_TOKENS)
    )
    async with engine.begin() as conn:
        tokens = [row[0] for row in (await conn.execute(query)).all()]
    if not tokens:
        return "empty"
    return "opened" if any(_opens(target, token) for token in tokens) else "failed"


async def check(
    engine: AsyncEngine, groups: Mapping[str, Sequence[Target]],
) -> dict[str, dict[str, list[str]]]:
    """Every column of every group, by the ``.env`` key that seals it, as labels under the state it is in."""
    async with engine.begin() as conn:
        here = await present(conn, [target for targets in groups.values() for target in targets])
    result: dict[str, dict[str, list[str]]] = {}
    for env_key, targets in groups.items():
        entry: dict[str, list[str]] = {
            "opened": [], "empty": [], "failed": [], "optional_failed": [], "not_checked": [],
        }
        for target in targets:
            if target.label not in here:
                entry["not_checked"].append(target.label)
                continue
            state = await column_state(engine, target)
            if state == "failed" and target.optional:
                state = "optional_failed"
            entry[state].append(target.label)
        result[env_key] = entry
    return result


def verdict(keys: Mapping[str, Mapping[str, list[str]]]) -> dict[str, Any]:
    """The JSON document the command prints: ``ok`` unless a column failed, and which key opens what."""
    failed = {env_key: entry["failed"] for env_key, entry in keys.items() if entry["failed"]}
    outcome: dict[str, Any] = {"ok": not failed, "keys": keys}
    if failed:
        outcome["error"] = "; ".join(
            f"{env_key} does not open {', '.join(labels)}" for env_key, labels in failed.items()
        )[:500]
    return outcome


# what clearing a column does


@dataclass(frozen=True)
class Rule:
    """What clearing the unreadable values of one column does, decided from the models and the readers."""

    #: ``null`` (set NULL), ``delete`` (delete the row), ``seal`` (seal the column's empty value with the
    #: current key) or ``cannot`` (no safe clearing: the column is only reported).
    kind: str
    #: What it does and what follows for the operator, or why it cannot be cleared.
    how: str
    #: ``seal``: the value to seal (``""`` for text; for JSON the value the readers expect).
    empty: Any = ""
    #: ``seal``: the column holds sealed JSON, not sealed text.
    as_json: bool = False
    #: ``delete``: labels of other target columns whose rows the database removes along with it (foreign
    #: keys with ``ON DELETE CASCADE``): their values that opened may be fewer afterwards.
    cascades: tuple[str, ...] = ()
    #: ``delete``: run in the same transaction after a row is deleted, with its primary key.
    after: Callable[[AsyncConnection, tuple], Awaitable[None]] | None = None


def set_null(how: str) -> Rule:
    """Clear by setting the column to NULL (it is nullable and its readers take NULL for "not set")."""
    return Rule("null", how)


def delete_row(
    how: str,
    *,
    cascades: tuple[str, ...] = (),
    after: Callable[[AsyncConnection, tuple], Awaitable[None]] | None = None,
) -> Rule:
    """Clear by deleting the row (what made it makes another when it is needed)."""
    return Rule("delete", how, cascades=cascades, after=after)


def seal_empty(how: str, *, empty: Any = "", as_json: bool = False) -> Rule:
    """Clear by sealing the column's empty value with the current key (the column is NOT NULL)."""
    return Rule("seal", how, empty=empty, as_json=as_json)


def cannot(why: str) -> Rule:
    """No safe clearing: the column is reported, and ``--clear`` refuses a list that names it."""
    return Rule("cannot", why)


def rules_for(
    targets: Sequence[Target], nullable: Callable[[Target], bool], explicit: Mapping[str, Rule],
    *, nulled: str = "Set to NULL: the stored value is lost; nothing makes it again.",
) -> dict[str, Rule]:
    """A rule for every target: the explicit one, else NULL for a nullable column, else ``cannot``.

    A NOT NULL column that was added later, with no rule written for it, is reported and never cleared.
    """
    found: dict[str, Rule] = {}
    for target in targets:
        if target.label in explicit:
            found[target.label] = explicit[target.label]
        elif nullable(target):
            found[target.label] = set_null(nulled)
        else:
            found[target.label] = cannot("The column is NOT NULL and no rule says what to put in its place.")
    return found


# scanning


@dataclass
class Scan:
    """One column's sealed values: how many open, and how many do not (with their primary keys on request)."""

    opened: int = 0
    unreadable: int = 0
    keys: list[tuple] = field(default_factory=list)


async def scan(conn: AsyncConnection, target: Target, *, lock: bool, keep_keys: bool = False) -> Scan:
    """Every row of the column, in key order, ``BATCH`` at a time: tokens that open, tokens that do not.

    Plain text (not a token) and NULL are not counted. With *lock* the rows are locked until the transaction
    ends (``FOR UPDATE``); without it nothing is locked.
    """
    found = Scan()
    async for _t, _keys, rows in _batches(conn, target, lock=lock):
        for key, stored in rows:
            if not isinstance(stored, str) or not stored.startswith(FERNET_PREFIX):
                continue
            if _opens(target, stored):
                found.opened += 1
            else:
                found.unreadable += 1
                if keep_keys:
                    found.keys.append(key)
    return found


def _groups_targets(groups: Mapping[str, Sequence[Target]]) -> list[Target]:
    return [target for targets in groups.values() for target in targets]


def _rule_of(rules: Mapping[str, Rule], target: Target) -> Rule:
    return rules.get(target.label) or cannot("No rule says what clearing this column does.")


async def list_unreadable(
    engine: AsyncEngine, groups: Mapping[str, Sequence[Target]], rules: Mapping[str, Rule],
) -> dict[str, Any]:
    """Read-only: the unreadable values per ``.env`` key and column, and what clearing each column does."""
    unreadable: dict[str, dict[str, int]] = {}
    optional: dict[str, int] = {}
    how: dict[str, str] = {}
    cannot_clear: dict[str, str] = {}
    not_checked: list[str] = []
    async with engine.begin() as conn:
        here = await present(conn, _groups_targets(groups))
        for env_key, targets in groups.items():
            for target in targets:
                if target.label not in here:
                    not_checked.append(target.label)
                    continue
                count = (await scan(conn, target, lock=False)).unreadable
                if not count:
                    continue
                if target.optional:
                    optional[target.label] = count
                    continue
                rule = _rule_of(rules, target)
                unreadable.setdefault(env_key, {})[target.label] = count
                how[target.label] = rule.how
                if rule.kind == "cannot":
                    cannot_clear[target.label] = rule.how
    return {
        "ok": True,
        "unreadable": unreadable,
        "how": how,
        "not_checked": not_checked,
        "optional": optional,
        "cannot_clear": cannot_clear,
    }


class ClearError(Exception):
    """Clearing stopped and the transaction is rolled back; ``outcome`` is the JSON answer."""

    def __init__(self, outcome: dict[str, Any]) -> None:
        super().__init__(outcome.get("error", ""))
        self.outcome = outcome


def _expected(expect: Any) -> dict[tuple[str, str], int]:
    """The ``--expect`` document as ``{(env key, label): count}``; ``ClearError`` when it is not one."""
    bad = ClearError({"ok": False, "error": "--expect is not a document like the listed `unreadable`."})
    if not isinstance(expect, dict):
        raise bad
    flat: dict[tuple[str, str], int] = {}
    for env_key, labels in expect.items():
        if not isinstance(labels, dict):
            raise bad
        for label, count in labels.items():
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise bad
            if count:
                flat[(str(env_key), str(label))] = count
    return flat


def _by_env(flat: Mapping[tuple[str, str], int]) -> dict[str, dict[str, int]]:
    shaped: dict[str, dict[str, int]] = {}
    for (env_key, label), count in flat.items():
        shaped.setdefault(env_key, {})[label] = count
    return shaped


async def _clear_row(conn: AsyncConnection, target: Target, rule: Rule, key: tuple) -> None:
    t = table(target.table, *(column(name) for name in (*target.primary_key, target.column)))
    where = [t.c[name] == part for name, part in zip(target.primary_key, key, strict=True)]
    # Only a token is ever touched; the rows are locked, and the check afterwards compares every count.
    where.append(t.c[target.column].like(f"{FERNET_PREFIX}%"))
    if rule.kind == "delete":
        # A row may already be gone with the one it hangs from (``Rule.cascades``).
        await conn.execute(delete(t).where(*where))
        if rule.after is not None:
            await rule.after(conn, key)
        return
    if rule.kind == "null":
        new: str | None = None
    elif rule.kind == "seal":
        new = _sealed_empty(target, rule)
    else:
        raise ClearError({"ok": False, "error": f"{target.label} cannot be cleared."})
    result = await conn.execute(update(t).where(*where).values({target.column: new}))
    if result.rowcount != 1:
        raise ClearError({
            "ok": False,
            "error": f"{target.label}: a value changed while it was cleared; nothing was changed.",
        })


def _sealed_empty(target: Target, rule: Rule) -> str:
    """The column's empty value, sealed with the current key the way the column's type seals."""
    if rule.as_json:
        payload = json.dumps(rule.empty, ensure_ascii=False, separators=(",", ":"))
    else:
        payload = str(rule.empty)
    return target.scheme.current.encrypt(payload.encode("utf-8")).decode("ascii")


async def clear_unreadable(
    engine: AsyncEngine, groups: Mapping[str, Sequence[Target]], rules: Mapping[str, Rule], expect: Any,
) -> dict[str, Any]:
    """Clear exactly the unreadable values *expect* lists, in one transaction, or change nothing.

    The transaction recounts every column under row locks. Any difference from *expect* (a count, a column
    added or missing) rolls it back. After clearing, it checks that no unreadable value is left in those
    columns and that every value that opened before still opens, then commits.
    """
    try:
        wanted = _expected(expect)
        optional = {t.label for t in _groups_targets(groups) if t.optional}
        for _env_key, label in wanted:
            if label in optional:
                raise ClearError({"ok": False, "error": f"{label} belongs to something else, never cleared."})
            rule = rules.get(label)
            if rule is not None and rule.kind == "cannot":
                raise ClearError({"ok": False, "error": f"{label} cannot be cleared: {rule.how}"[:500]})
        async with engine.begin() as conn:
            return await _clear_in(conn, groups, rules, wanted)
    except ClearError as exc:
        return exc.outcome


_Scanned = dict[tuple[str, str], tuple[Target, Rule, Scan]]


async def _lock_and_scan(
    conn: AsyncConnection, groups: Mapping[str, Sequence[Target]], rules: Mapping[str, Rule],
) -> _Scanned:
    """Every clearable column's values under row locks, by ``(env key, label)``."""
    here = await present(conn, _groups_targets(groups))
    scans: _Scanned = {}
    for env_key, targets in groups.items():
        for target in targets:
            if target.optional or target.label not in here:
                continue
            rule = _rule_of(rules, target)
            if rule.kind == "cannot":
                continue  # reported by the list, never touched, never compared
            found = await scan(conn, target, lock=True, keep_keys=True)
            scans[(env_key, target.label)] = (target, rule, found)
    return scans


def _compare(scans: _Scanned, wanted: Mapping[tuple[str, str], int]) -> None:
    """Raise ``ClearError`` unless every count is the one that was listed."""
    differs: dict[str, tuple[int, int]] = {}
    for key in {*wanted, *(k for k, (_t, _r, s) in scans.items() if s.unreadable)}:
        listed = wanted.get(key, 0)
        found = scans[key][2].unreadable if key in scans else 0
        if listed != found:
            differs[key[1]] = (listed, found)
    if differs:
        detail = "; ".join(f"{label}: listed {a}, now {b}" for label, (a, b) in sorted(differs.items()))
        message = f"The unreadable values changed since it was listed; nothing was changed ({detail})"
        raise ClearError({
            "ok": False,
            "error": message[:500],
            "differs": {label: {"listed": a, "now": b} for label, (a, b) in differs.items()},
        })


async def _verify(conn: AsyncConnection, scans: _Scanned) -> None:
    """Raise ``ClearError`` unless nothing unreadable is left and everything that opened still does."""
    cascaded = {label for _t, rule, _s in scans.values() for label in rule.cascades}
    for target, rule, before in scans.values():
        after = await scan(conn, target, lock=False)
        # A sealed empty value opens too, so it joins the count of the ones that opened. Where a row can go
        # with another (``Rule.cascades``), the ones that opened may be fewer, never more.
        should_open = before.opened + (before.unreadable if rule.kind == "seal" else 0)
        kept = after.opened <= should_open if target.label in cascaded else after.opened == should_open
        if after.unreadable or not kept:
            raise ClearError({
                "ok": False,
                "error": f"{target.label}: the check after clearing failed; nothing was changed.",
            })


async def _clear_in(
    conn: AsyncConnection,
    groups: Mapping[str, Sequence[Target]],
    rules: Mapping[str, Rule],
    wanted: Mapping[tuple[str, str], int],
) -> dict[str, Any]:
    scans = await _lock_and_scan(conn, groups, rules)
    _compare(scans, wanted)
    for target, rule, found in scans.values():
        for key in found.keys:
            await _clear_row(conn, target, rule, key)
    await _verify(conn, scans)
    counts = {k: s.unreadable for k, (_t, _r, s) in scans.items() if s.unreadable}
    return {"ok": True, "cleared": _by_env(counts)}


async def execute(
    engine: AsyncEngine,
    groups: Mapping[str, Sequence[Target]],
    rules: Mapping[str, Rule],
    *,
    clear: bool,
    expect: Any,
) -> dict[str, Any]:
    """The job of ``clear_unreadable``: list (the default) or ``--clear --expect``."""
    if not clear:
        if expect is not None:
            return {"ok": False, "error": "--expect only goes with --clear."}
        return await list_unreadable(engine, groups, rules)
    if expect is None:
        return {"ok": False, "error": "--clear needs --expect with what the list showed."}
    return await clear_unreadable(engine, groups, rules, expect)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # the CLI reads one JSON line, so a usage error is one too
        raise ValueError(message)


def command(
    prog: str,
    doc: str | None,
    run: Callable[..., Awaitable[dict[str, Any]]],
    argv: Sequence[str] | None = None,
) -> int:
    """Run ``clear_unreadable`` as a command: print one JSON line, exit 0 iff ``ok``."""
    parser = _Parser(prog=prog, description=doc)
    parser.add_argument("--clear", action="store_true", help="clear what --expect lists (default: only list)")
    parser.add_argument("--expect", metavar="JSON", help="the `unreadable` document the list printed")
    try:
        args = parser.parse_args(argv)
        expect = None if args.expect is None else json.loads(args.expect)
        outcome = asyncio.run(run(clear=args.clear, expect=expect))
    except Exception as exc:  # the CLI reads one JSON line, whatever went wrong
        outcome = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}
    print(json.dumps(outcome))  # noqa: T201 - the CLI reads this line
    return 0 if outcome["ok"] else 1
