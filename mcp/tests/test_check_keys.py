"""``python -m faden_mcp.tools.check_keys``: does the key in .env open what the database stores?

It reads sealed values with the current key and, while a rotation is unfinished, the previous one, and says
per ``.env`` key which columns opened, were empty or did not open. It never writes or locks.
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
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.ext.compiler import compiles

from faden_mcp.db import crypto
from faden_mcp.db.models.mcp import Base, MCPServerModel
from faden_mcp.settings import settings
from faden_mcp.tools import check_keys
from faden_mcp.tools.key_check import MAX_TOKENS, check, verdict
from faden_mcp.tools.key_rotation import Scheme, Target

CURRENT = "the-current-key-0123456789"
PREVIOUS = "the-previous-key-abcdef01"
OTHER = "a-key-from-another-install-98765"
SCHEME = Scheme(crypto.derive_fernet(CURRENT, "probe"), crypto.derive_fernet(PREVIOUS, "probe"))
ENV_KEY = "FADEN_MCP_ENCRYPTION_KEY"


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
        for key, value in rows.items():
            await conn.execute(sa.text("INSERT INTO check_probe VALUES (:i, :s)"), {"i": key, "s": value})
    try:
        yield engine
    finally:
        await engine.dispose()


async def _snapshot(engine: AsyncEngine) -> list[tuple[int, str | None]]:
    async with engine.connect() as conn:
        return [tuple(row) for row in await conn.execute(sa.text("SELECT id, secret FROM check_probe ORDER BY id"))]


def _target(**kwargs: Any) -> Target:
    return Target("check_probe", ("id",), "secret", SCHEME, **kwargs)


async def _check(engine: AsyncEngine, *targets: Target) -> dict[str, list[str]]:
    return (await check(engine, {"THE_KEY": targets}))["THE_KEY"]


@pytest.mark.asyncio
async def test_the_right_key_opens(tmp_path: Path) -> None:
    async with _probe(tmp_path, {1: seal(CURRENT, "one")}) as engine:
        before = await _snapshot(engine)
        result = await _check(engine, _target())
        assert result == {"opened": ["check_probe.secret"], "empty": [], "failed": [], "optional_failed": [], "not_checked": []}
        assert verdict({"THE_KEY": result})["ok"] is True
        assert await _snapshot(engine) == before, "the check writes nothing"


@pytest.mark.asyncio
async def test_the_wrong_key_fails_and_names_the_column(tmp_path: Path) -> None:
    async with _probe(tmp_path, {1: seal(OTHER, "one"), 2: seal(OTHER, "two")}) as engine:
        result = await _check(engine, _target())
    assert result["failed"] == ["check_probe.secret"]
    assert result["opened"] == []
    outcome = verdict({"THE_KEY": result})
    assert outcome["ok"] is False
    assert "THE_KEY" in outcome["error"]
    assert "check_probe.secret" in outcome["error"]


@pytest.mark.asyncio
async def test_the_previous_key_opens_during_an_unfinished_rotation(tmp_path: Path) -> None:
    async with _probe(tmp_path, {1: seal(PREVIOUS, "one")}) as engine:
        result = await _check(engine, _target())
    assert result["opened"] == ["check_probe.secret"]
    assert result["failed"] == []


@pytest.mark.asyncio
async def test_a_column_without_tokens_passes(tmp_path: Path) -> None:
    async with _probe(tmp_path, {}) as engine:
        assert (await _check(engine, _target()))["empty"] == ["check_probe.secret"]
    # Nothing but NULL and plain text is no token either: there is nothing to open.
    plain = tmp_path / "plain"
    plain.mkdir()
    async with _probe(plain, {1: None, 2: "typed before it was sealed"}) as engine:
        result = await _check(engine, _target(plaintext_ok=True))
    assert result["empty"] == ["check_probe.secret"]
    assert verdict({"THE_KEY": result})["ok"] is True


@pytest.mark.asyncio
async def test_one_unreadable_old_value_before_a_good_one_passes(tmp_path: Path) -> None:
    rows = {1: seal(OTHER, "left from an older install"), 2: seal(CURRENT, "good")}
    async with _probe(tmp_path, rows) as engine:
        result = await _check(engine, _target())
    assert result["opened"] == ["check_probe.secret"]
    assert result["failed"] == []


@pytest.mark.asyncio
async def test_only_the_first_hundred_sealed_values_are_tried(tmp_path: Path) -> None:
    shut = seal(OTHER, "x")
    rows = {i: shut for i in range(1, MAX_TOKENS + 1)} | {MAX_TOKENS + 1: seal(CURRENT, "late")}
    async with _probe(tmp_path, rows) as engine:
        assert (await _check(engine, _target()))["failed"] == ["check_probe.secret"]


@pytest.mark.asyncio
async def test_an_optional_column_that_nothing_opens_is_reported_and_does_not_fail(tmp_path: Path) -> None:
    async with _probe(tmp_path, {1: seal(OTHER, "not ours")}) as engine:
        result = await _check(engine, _target(optional=True))
    assert result["optional_failed"] == ["check_probe.secret"]
    assert result["failed"] == []
    assert verdict({"THE_KEY": result})["ok"] is True


@pytest.mark.asyncio
async def test_the_check_takes_no_lock(tmp_path: Path) -> None:
    async with _probe(tmp_path, {1: seal(CURRENT, "one")}) as engine:
        seen: list[str] = []

        def spy(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
            seen.append(statement.upper())

        event.listen(engine.sync_engine, "before_cursor_execute", spy)
        await _check(engine, _target())
    assert any("CHECK_PROBE" in sql for sql in seen)
    assert not any("FOR UPDATE" in sql for sql in seen)


# ── the command ───────────────────────────────────────────────────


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
    monkeypatch.setattr(settings, "encryption_key", CURRENT)
    monkeypatch.setattr(settings, field, bad)
    outcome = await check_keys.run(engine=None)  # no engine: nothing may be opened
    assert outcome["ok"] is False
    assert name in outcome["error"]
    assert "secret/faden" not in outcome["error"], "the value is never printed"


async def _mcp_database(tmp_path: Path, key: str) -> AsyncEngine:
    """The MCP tables with one server whose headers and environment were sealed with *key*."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'mcp.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    crypto.configure(key)
    async with engine.begin() as conn:
        await conn.execute(
            sa.insert(MCPServerModel).values(
                id=uuid.uuid4(), name="github", tool_prefix="github", transport="streamable_http", url="http://x",
                headers_json_encrypted={"Authorization": "Bearer t0ken"}, env_json_encrypted={"TOKEN": "abc"},
            ),
        )
    return engine


@pytest.mark.asyncio
async def test_the_command_passes_when_the_key_opens_the_stored_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = await _mcp_database(tmp_path, PREVIOUS)  # sealed before a rotation, still open with the second key
    try:
        monkeypatch.setattr(settings, "encryption_key", CURRENT)
        monkeypatch.setattr(settings, "encryption_key_previous", PREVIOUS)
        outcome = await check_keys.run(engine=engine)
    finally:
        await engine.dispose()
    assert outcome["ok"] is True, outcome
    assert set(outcome["keys"][ENV_KEY]["opened"]) == {
        "mcp_servers.headers_json_encrypted", "mcp_servers.env_json_encrypted",
    }
    assert "error" not in outcome


@pytest.mark.asyncio
async def test_the_command_fails_and_names_the_key_and_columns_when_the_key_is_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = await _mcp_database(tmp_path, OTHER)
    try:
        monkeypatch.setattr(settings, "encryption_key", CURRENT)
        monkeypatch.setattr(settings, "encryption_key_previous", "")
        outcome = await check_keys.run(engine=engine)
    finally:
        await engine.dispose()
    assert outcome["ok"] is False
    assert set(outcome["keys"][ENV_KEY]["failed"]) == {
        "mcp_servers.headers_json_encrypted", "mcp_servers.env_json_encrypted",
    }
    assert ENV_KEY in outcome["error"]
    assert "mcp_servers.headers_json_encrypted" in outcome["error"]
    for key in (CURRENT, OTHER):
        assert key not in json.dumps(outcome)


def test_main_prints_one_json_line_last_and_exits_1_when_not_ok(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(settings, "encryption_key", "")
    assert check_keys.main() == 1
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(last)["ok"] is False


def test_main_turns_any_exception_into_the_json_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    async def boom(engine: Any = None) -> dict:
        raise ConnectionRefusedError("no database")

    monkeypatch.setattr(check_keys, "run", boom)
    assert check_keys.main() == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {
        "ok": False, "error": "ConnectionRefusedError: no database",
    }
