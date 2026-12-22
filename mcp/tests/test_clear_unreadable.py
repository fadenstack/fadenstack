"""``python -m faden_mcp.tools.clear_unreadable``: list, and clear for good, what no key opens.

The list counts the sealed values (tokens) that neither the current nor the previous key opens, and only
reads. ``--clear --expect`` removes exactly those, in one transaction that recounts first, by the rule of
each column; values that open, plain text and NULL stay as they are.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.ext.compiler import compiles

from faden_mcp.db import crypto
from faden_mcp.db.models.mcp import Base, MCPServerModel
from faden_mcp.settings import settings
from faden_mcp.tools import check_keys, clear_unreadable
from faden_mcp.tools.key_check import cannot, delete_row, execute, seal_empty, set_null
from faden_mcp.tools.key_rotation import Scheme, Target

CURRENT = "the-current-key-0123456789"
PREVIOUS = "the-previous-key-abcdef01"
OTHER = "a-key-from-another-install-98765"
SCHEME = Scheme(crypto.derive_fernet(CURRENT, "probe"), crypto.derive_fernet(PREVIOUS, "probe"))
ENV_KEY = "FADEN_MCP_ENCRYPTION_KEY"
LABEL = "check_probe.secret"


@compiles(JSONB, "sqlite")
def _jsonb_in_sqlite(type_, compiler, **kw):  # noqa: ANN001, ANN003, ANN202
    """The models use Postgres types; the test database is SQLite."""
    return "JSON"


@pytest.fixture(autouse=True)
def _restore_crypto(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crypto, "_key_provider", None)
    monkeypatch.setattr(crypto, "_previous_provider", None)


def seal(key: str, value: str) -> str:
    return crypto.derive_fernet(key, "probe").encrypt(value.encode()).decode()


@asynccontextmanager
async def _probe(tmp_path: Path, rows: dict[int, str | None]) -> AsyncIterator[AsyncEngine]:
    """A scratch table of sealed values in a throwaway SQLite database."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'probe.db'}")
    async with engine.begin() as conn:
        await conn.execute(sa.text("CREATE TABLE check_probe (id integer PRIMARY KEY, secret text)"))
        await conn.execute(
            sa.text("INSERT INTO check_probe VALUES (:i, :s)"), [{"i": k, "s": v} for k, v in rows.items()],
        )
    try:
        yield engine
    finally:
        await engine.dispose()


async def _snapshot(engine: AsyncEngine) -> list[tuple[int, str | None]]:
    async with engine.connect() as conn:
        return [tuple(row) for row in await conn.execute(sa.text("SELECT id, secret FROM check_probe ORDER BY id"))]


def _target(**kwargs: Any) -> Target:
    return Target("check_probe", ("id",), "secret", SCHEME, **kwargs)


def _run(engine: AsyncEngine, rule: Any, *, clear: bool = False, expect: Any = None, target: Target | None = None):
    return execute(
        engine, {"THE_KEY": [target or _target()]}, {LABEL: rule}, clear=clear, expect=expect,
    )


def _mix() -> dict[int, str | None]:
    return {
        1: seal(CURRENT, "opens with the current key"),
        2: seal(PREVIOUS, "opens with the previous key"),
        3: seal(OTHER, "left from another install"),
        4: seal(OTHER, "another one"),
        5: "plain text from before it was sealed",
        6: None,
        7: seal(CURRENT, "also good"),
    }


# ── the list ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_list_counts_exactly_the_tokens_no_key_opens(tmp_path: Path) -> None:
    async with _probe(tmp_path, _mix()) as engine:
        before = await _snapshot(engine)
        outcome = await _run(engine, set_null("Sets it to NULL."))
        assert await _snapshot(engine) == before, "the list writes nothing"
    assert outcome == {
        "ok": True,
        "unreadable": {"THE_KEY": {LABEL: 2}},
        "how": {LABEL: "Sets it to NULL."},
        "not_checked": [],
        "optional": {},
        "cannot_clear": {},
    }


@pytest.mark.asyncio
async def test_the_list_has_no_cap_and_reads_past_one_batch(tmp_path: Path) -> None:
    shut = seal(OTHER, "x")
    rows: dict[int, str | None] = {i: shut for i in range(1, 1204)}
    rows[2000] = seal(CURRENT, "late")
    rows[2001] = seal(PREVIOUS, "later")
    async with _probe(tmp_path, rows) as engine:
        outcome = await _run(engine, set_null("n"))
    assert outcome["unreadable"] == {"THE_KEY": {LABEL: 1203}}


@pytest.mark.asyncio
async def test_a_column_with_nothing_unreadable_is_not_listed(tmp_path: Path) -> None:
    async with _probe(tmp_path, {1: seal(CURRENT, "a"), 2: "plain", 3: None}) as engine:
        outcome = await _run(engine, set_null("n"))
    assert outcome["ok"] is True
    assert outcome["unreadable"] == {}
    assert outcome["how"] == {}


@pytest.mark.asyncio
async def test_the_list_takes_no_lock(tmp_path: Path) -> None:
    async with _probe(tmp_path, _mix()) as engine:
        seen: list[str] = []

        def spy(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
            seen.append(statement.upper())

        event.listen(engine.sync_engine, "before_cursor_execute", spy)
        await _run(engine, set_null("n"))
    assert any("CHECK_PROBE" in sql for sql in seen)
    assert not any("FOR UPDATE" in sql or sql.startswith(("UPDATE", "DELETE")) for sql in seen)


@pytest.mark.asyncio
async def test_an_optional_column_is_only_reported_and_never_cleared(tmp_path: Path) -> None:
    async with _probe(tmp_path, _mix()) as engine:
        target = _target(optional=True)
        before = await _snapshot(engine)
        listed = await _run(engine, set_null("n"), target=target)
        assert listed["unreadable"] == {}
        assert listed["optional"] == {LABEL: 2}
        cleared = await _run(engine, set_null("n"), clear=True, expect={}, target=target)
        assert cleared == {"ok": True, "cleared": {}}
        assert await _snapshot(engine) == before
        named = await _run(engine, set_null("n"), clear=True, expect={"THE_KEY": {LABEL: 2}}, target=target)
    assert named["ok"] is False
    assert "never cleared" in named["error"]


@pytest.mark.asyncio
async def test_a_column_the_database_does_not_have_is_not_checked_and_an_empty_database_passes(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'empty.db'}")
    try:
        group = {"THE_KEY": [_target(), Target("other", ("id",), "sealed", SCHEME)]}
        checked = await check_keys_check(engine, group)
        listed = await execute(engine, group, {}, clear=False, expect=None)
        async with engine.begin() as conn:
            await conn.execute(sa.text("CREATE TABLE check_probe (id integer PRIMARY KEY, other text)"))
        no_column = await check_keys_check(engine, {"THE_KEY": [_target()]})
    finally:
        await engine.dispose()
    assert checked["ok"] is True
    assert checked["keys"]["THE_KEY"]["not_checked"] == [LABEL, "other.sealed"]
    assert checked["keys"]["THE_KEY"]["failed"] == []
    assert listed["ok"] is True
    assert listed["not_checked"] == [LABEL, "other.sealed"]
    assert listed["unreadable"] == {}
    assert no_column["ok"] is True
    assert no_column["keys"]["THE_KEY"]["not_checked"] == [LABEL]


async def check_keys_check(engine: AsyncEngine, group: dict) -> dict:
    from faden_mcp.tools.key_check import check, verdict

    return verdict(await check(engine, group))


@pytest.mark.asyncio
async def test_a_table_that_is_not_there_does_not_stop_the_clearing_of_the_others(tmp_path: Path) -> None:
    async with _probe(tmp_path, _mix()) as engine:
        group = {"THE_KEY": [_target(), Target("not_yet", ("id",), "secret", SCHEME)]}
        rules = {LABEL: set_null("n"), "not_yet.secret": set_null("n")}
        listed = await execute(engine, group, rules, clear=False, expect=None)
        cleared = await execute(engine, group, rules, clear=True, expect={"THE_KEY": {LABEL: 2}})
    assert listed["not_checked"] == ["not_yet.secret"]
    assert cleared == {"ok": True, "cleared": {"THE_KEY": {LABEL: 2}}}


# ── clearing ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_clearing_by_null_removes_exactly_the_unreadable_values(tmp_path: Path) -> None:
    async with _probe(tmp_path, _mix()) as engine:
        before = dict(await _snapshot(engine))
        outcome = await _run(engine, set_null("n"), clear=True, expect={"THE_KEY": {LABEL: 2}})
        after = dict(await _snapshot(engine))
    assert outcome == {"ok": True, "cleared": {"THE_KEY": {LABEL: 2}}}
    assert after[3] is None
    assert after[4] is None
    for key in (1, 2, 5, 6, 7):
        assert after[key] == before[key], "what opens, plain text and NULL stay byte for byte"


@pytest.mark.asyncio
async def test_clearing_by_delete_removes_exactly_those_rows(tmp_path: Path) -> None:
    async with _probe(tmp_path, _mix()) as engine:
        before = dict(await _snapshot(engine))
        outcome = await _run(engine, delete_row("d"), clear=True, expect={"THE_KEY": {LABEL: 2}})
        after = dict(await _snapshot(engine))
    assert outcome["ok"] is True
    assert set(after) == {1, 2, 5, 6, 7}
    assert all(after[k] == before[k] for k in after)


@pytest.mark.asyncio
async def test_clearing_by_sealing_the_empty_value_seals_it_with_the_current_key(tmp_path: Path) -> None:
    async with _probe(tmp_path, _mix()) as engine:
        before = dict(await _snapshot(engine))
        outcome = await _run(engine, seal_empty("s"), clear=True, expect={"THE_KEY": {LABEL: 2}})
        after = dict(await _snapshot(engine))
    assert outcome["ok"] is True
    for key in (3, 4):
        assert after[key] != before[key]
        assert SCHEME.current.decrypt(after[key].encode()) == b"", "sealed with the current key, empty"
    assert all(after[k] == before[k] for k in (1, 2, 5, 6, 7))


@pytest.mark.asyncio
async def test_clearing_by_sealing_empty_json_seals_the_value_the_readers_expect(tmp_path: Path) -> None:
    async with _probe(tmp_path, {1: seal(OTHER, "x"), 2: seal(CURRENT, "{}")}) as engine:
        outcome = await _run(
            engine, seal_empty("s", empty=[], as_json=True), clear=True, expect={"THE_KEY": {LABEL: 1}},
        )
        after = dict(await _snapshot(engine))
    assert outcome["ok"] is True
    assert SCHEME.current.decrypt(after[1].encode()) == b"[]"


@pytest.mark.asyncio
async def test_the_check_passes_afterwards(tmp_path: Path) -> None:
    async with _probe(tmp_path, {1: seal(OTHER, "a"), 2: seal(OTHER, "b")}) as engine:
        failing = await check_keys_check(engine, {"THE_KEY": [_target()]})
        await _run(engine, set_null("n"), clear=True, expect={"THE_KEY": {LABEL: 2}})
        passing = await check_keys_check(engine, {"THE_KEY": [_target()]})
        listed = await _run(engine, set_null("n"))
    assert passing["ok"] is True
    assert passing["keys"]["THE_KEY"]["empty"] == [LABEL]
    assert listed["unreadable"] == {}


@pytest.mark.asyncio
async def test_a_composite_key_is_cleared_row_by_row(tmp_path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'pair.db'}")
    target = Target("check_pair", ("a", "b"), "secret", SCHEME)
    try:
        async with engine.begin() as conn:
            await conn.execute(sa.text("CREATE TABLE check_pair (a integer, b integer, secret text, PRIMARY KEY (a, b))"))
            rows = [(1, 1, seal(OTHER, "x")), (1, 2, seal(CURRENT, "y")), (2, 1, seal(OTHER, "z")), (2, 2, None)]
            await conn.execute(
                sa.text("INSERT INTO check_pair VALUES (:a, :b, :s)"), [{"a": a, "b": b, "s": s} for a, b, s in rows],
            )
        outcome = await execute(
            engine, {"K": [target]}, {"check_pair.secret": set_null("n")},
            clear=True, expect={"K": {"check_pair.secret": 2}},
        )
        async with engine.connect() as conn:
            left = {(r.a, r.b): r.secret for r in await conn.execute(sa.text("SELECT * FROM check_pair"))}
    finally:
        await engine.dispose()
    assert outcome["ok"] is True
    assert left[(1, 1)] is None
    assert left[(2, 1)] is None
    assert left[(1, 2)] == rows[1][2]
    assert left[(2, 2)] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "listed",
    [
        {"THE_KEY": {LABEL: 1}},  # fewer than there are
        {"THE_KEY": {LABEL: 3}},  # more than there are
        {"THE_KEY": {LABEL: 2, "check_probe.other": 1}},  # a column that is not a target
        {"OTHER_KEY": {LABEL: 2}},  # under another key
        {},  # none listed, two there
    ],
)
async def test_a_list_that_differs_from_what_is_there_rolls_back_and_changes_nothing(
    tmp_path: Path, listed: dict,
) -> None:
    async with _probe(tmp_path, _mix()) as engine:
        before = await _snapshot(engine)
        outcome = await _run(engine, set_null("n"), clear=True, expect=listed)
        assert await _snapshot(engine) == before
    assert outcome["ok"] is False
    assert "changed since it was listed" in outcome["error"]
    assert outcome["differs"]


@pytest.mark.asyncio
async def test_a_value_that_became_unreadable_after_the_list_is_not_cleared_unlisted(tmp_path: Path) -> None:
    async with _probe(tmp_path, _mix()) as engine:
        listed = (await _run(engine, set_null("n")))["unreadable"]
        async with engine.begin() as conn:
            await conn.execute(sa.text("UPDATE check_probe SET secret = :s WHERE id = 1"), {"s": seal(OTHER, "late")})
        before = await _snapshot(engine)
        outcome = await _run(engine, set_null("n"), clear=True, expect=listed)
        assert await _snapshot(engine) == before
    assert outcome["ok"] is False
    assert outcome["differs"] == {LABEL: {"listed": 2, "now": 3}}


@pytest.mark.asyncio
async def test_a_column_with_no_safe_clearing_is_reported_and_refused(tmp_path: Path) -> None:
    async with _probe(tmp_path, _mix()) as engine:
        before = await _snapshot(engine)
        listed = await _run(engine, cannot("Nothing safe to put there."))
        refused = await _run(
            engine, cannot("Nothing safe to put there."), clear=True, expect={"THE_KEY": {LABEL: 2}},
        )
        assert await _snapshot(engine) == before
    assert listed["cannot_clear"] == {LABEL: "Nothing safe to put there."}
    assert listed["unreadable"] == {"THE_KEY": {LABEL: 2}}
    assert refused["ok"] is False
    assert "cannot be cleared" in refused["error"]


@pytest.mark.asyncio
async def test_the_arguments_are_checked(tmp_path: Path) -> None:
    async with _probe(tmp_path, _mix()) as engine:
        before = await _snapshot(engine)
        assert (await _run(engine, set_null("n"), clear=True))["ok"] is False
        assert (await _run(engine, set_null("n"), expect={}))["ok"] is False
        for bad in ([], {"K": []}, {"K": {LABEL: "2"}}, {"K": {LABEL: -1}}, {"K": {LABEL: True}}):
            assert (await _run(engine, set_null("n"), clear=True, expect=bad))["ok"] is False
        assert await _snapshot(engine) == before


@pytest.mark.asyncio
async def test_no_value_and_no_key_appears_in_any_output(tmp_path: Path) -> None:
    rows = _mix()
    async with _probe(tmp_path, rows) as engine:
        listed = await _run(engine, set_null("n"))
        bad = await _run(engine, set_null("n"), clear=True, expect={"THE_KEY": {LABEL: 9}})
        done = await _run(engine, set_null("n"), clear=True, expect={"THE_KEY": {LABEL: 2}})
    shown = json.dumps([listed, bad, done])
    for secret in (CURRENT, PREVIOUS, OTHER, "left from another install", "opens with the current key"):
        assert secret not in shown
    for value in rows.values():
        if value:
            assert value not in shown


# ── the command ───────────────────────────────────────────────────


def _hold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "encryption_key", CURRENT)
    monkeypatch.setattr(settings, "encryption_key_previous", PREVIOUS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "name", "bad"),
    [
        ("encryption_key", ENV_KEY, ""),
        ("encryption_key", ENV_KEY, "openbao:secret/faden/mcp"),
        ("encryption_key_previous", f"{ENV_KEY}_PREVIOUS", "openbao:secret/faden/old"),
    ],
)
async def test_a_key_that_is_empty_or_a_placeholder_is_refused_before_anything_is_read(
    monkeypatch: pytest.MonkeyPatch, field: str, name: str, bad: str,
) -> None:
    _hold(monkeypatch)
    monkeypatch.setattr(settings, field, bad)
    for outcome in (
        await clear_unreadable.run(engine=None),  # no engine: nothing may be opened
        await clear_unreadable.run(clear=True, expect={}, engine=None),
        await check_keys.run(engine=None),
    ):
        assert outcome["ok"] is False
        assert outcome["refused"] == name
        assert name in outcome["error"]
        assert "secret/faden" not in json.dumps(outcome), "the value is never printed"


async def _database(tmp_path: Path, key: str) -> AsyncEngine:
    """The MCP tables with two servers: one sealed with *key*, one with CURRENT."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'mcp.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    for name, sealed_with in (("github", key), ("kept", CURRENT)):
        crypto.configure(sealed_with)
        async with engine.begin() as conn:
            await conn.execute(
                sa.insert(MCPServerModel).values(
                    id=uuid.uuid4(), name=name, tool_prefix=name, transport="streamable_http", url="http://x",
                    headers_json_encrypted={"Authorization": "Bearer t0ken"}, env_json_encrypted={"TOKEN": "abc"},
                ),
            )
    return engine


async def _read(engine: AsyncEngine, sql: str) -> list[Any]:
    async with engine.connect() as conn:
        return [tuple(row) for row in await conn.execute(sa.text(sql))]


@pytest.mark.asyncio
async def test_every_column_has_a_rule_the_tool_can_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    _hold(monkeypatch)
    found = clear_unreadable.targets(CURRENT, PREVIOUS)
    rules = clear_unreadable.rules(found)
    assert {t.label for t in found} == set(rules)
    assert {label: r.kind for label, r in rules.items()} == {label: "null" for label in rules}
    for target in found:
        assert Base.metadata.tables[target.table].columns[target.column].nullable


@pytest.mark.asyncio
async def test_the_command_lists_clears_and_the_check_passes_afterwards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = await _database(tmp_path, OTHER)  # the first server's credentials were sealed with another key
    try:
        _hold(monkeypatch)
        listed = await clear_unreadable.run(engine=engine)
        unreadable = listed["unreadable"]
        assert unreadable == {ENV_KEY: {"mcp_servers.headers_json_encrypted": 1, "mcp_servers.env_json_encrypted": 1}}
        assert set(listed["how"]) == set(unreadable[ENV_KEY])
        kept = await _read(engine, "SELECT headers_json_encrypted, env_json_encrypted FROM mcp_servers WHERE name = 'kept'")
        cleared = await clear_unreadable.run(clear=True, expect=unreadable, engine=engine)
        passing = await check_keys.run(engine=engine)
        again = await clear_unreadable.run(engine=engine)
        rows = await _read(engine, "SELECT name, headers_json_encrypted, env_json_encrypted FROM mcp_servers ORDER BY name")
    finally:
        await engine.dispose()
    assert cleared == {"ok": True, "cleared": unreadable}
    assert passing["ok"] is True, passing
    assert again["unreadable"] == {}
    assert rows[0] == ("github", None, None)
    assert rows[1][1:] == kept[0], "the server whose credentials open keeps them"
    assert "t0ken" not in json.dumps([listed, cleared])


@pytest.mark.asyncio
async def test_an_older_schema_without_the_servers_table_is_not_checked_and_an_empty_database_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}")
    try:
        _hold(monkeypatch)
        checked = await check_keys.run(engine=engine)
        listed = await clear_unreadable.run(engine=engine)
        cleared = await clear_unreadable.run(clear=True, expect={}, engine=engine)
    finally:
        await engine.dispose()
    assert checked["ok"] is True
    assert checked["keys"][ENV_KEY]["not_checked"] == [
        "mcp_servers.headers_json_encrypted", "mcp_servers.env_json_encrypted",
    ]
    assert listed["not_checked"] == checked["keys"][ENV_KEY]["not_checked"]
    assert cleared == {"ok": True, "cleared": {}}


def test_main_prints_one_json_line_last_and_exits_1_when_not_ok(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(settings, "encryption_key", "")
    assert clear_unreadable.main([]) == 1
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(last)["ok"] is False


@pytest.mark.parametrize("argv", [["--clear"], ["--expect", "{}"], ["--clear", "--expect", "{not json"], ["--nope"]])
def test_main_turns_a_wrong_command_line_into_the_json_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str],
) -> None:
    _hold(monkeypatch)
    assert clear_unreadable.main(argv) == 1
    outcome = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert outcome["ok"] is False
    assert outcome["error"]


def test_main_turns_any_exception_into_the_json_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    async def boom(**kwargs: Any) -> dict:
        raise ConnectionRefusedError("no database")

    monkeypatch.setattr(clear_unreadable, "run", boom)
    assert clear_unreadable.main([]) == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {
        "ok": False, "error": "ConnectionRefusedError: no database",
    }
