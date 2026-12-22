"""``python -m faden_backend.tools.check_keys``: do the keys in .env open what the database stores?

It reads sealed values with the current key and, while a rotation is unfinished, the previous one, and says
per ``.env`` key which columns opened, were empty or did not open. It never writes or locks.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from faden_backend.services.system_settings.crypto import SettingsCrypto, fernet_for
from faden_backend.settings import settings
from faden_backend.tools import check_keys
from faden_backend.tools.key_check import MAX_TOKENS, check, verdict
from faden_backend.tools.key_rotation import Scheme, Target

CURRENT = "the-current-master-key-0123456789"
PREVIOUS = "the-previous-master-key-abcdef01"
OTHER = "a-key-from-another-install-98765"
SCHEME = Scheme(fernet_for(CURRENT), fernet_for(PREVIOUS))


def seal(key: str, value: str) -> str:
    return SettingsCrypto(key).encrypt(value)


class _Joined:
    """An engine look-alike that runs the job in a savepoint of the test's own connection."""

    def __init__(self, connection: AsyncConnection) -> None:
        self._connection = connection

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncConnection]:
        nested = await self._connection.begin_nested()
        try:
            yield self._connection
        except BaseException:
            await nested.rollback()
            raise
        await nested.commit()


@pytest.fixture
async def probe(dbsession: AsyncSession) -> AsyncIterator[AsyncConnection]:
    """A scratch table of sealed values, in the test's own transaction."""
    connection = await dbsession.connection()
    await connection.execute(text("CREATE TABLE check_probe (id integer PRIMARY KEY, secret text)"))
    yield connection


async def _fill(connection: AsyncConnection, values: dict[int, str | None]) -> None:
    for key, value in values.items():
        await connection.execute(
            text("INSERT INTO check_probe (id, secret) VALUES (:i, :s)"), {"i": key, "s": value},
        )


async def _snapshot(connection: AsyncConnection) -> list[tuple[int, str | None]]:
    rows = await connection.execute(text("SELECT id, secret FROM check_probe ORDER BY id"))
    return [(row.id, row.secret) for row in rows]


def _target(**kwargs: Any) -> Target:
    return Target("check_probe", ("id",), "secret", SCHEME, **kwargs)


async def _check(connection: AsyncConnection, *targets: Target) -> dict[str, list[str]]:
    result = await check(_Joined(connection), {"THE_KEY": targets})  # type: ignore[arg-type]
    return result["THE_KEY"]


async def test_the_right_key_opens(probe: AsyncConnection) -> None:
    await _fill(probe, {1: seal(CURRENT, "one")})
    before = await _snapshot(probe)
    result = await _check(probe, _target())
    assert result == {"opened": ["check_probe.secret"], "empty": [], "failed": [], "optional_failed": [], "not_checked": []}
    assert verdict({"THE_KEY": result})["ok"] is True
    assert await _snapshot(probe) == before, "the check writes nothing"


async def test_the_wrong_key_fails_and_names_the_column(probe: AsyncConnection) -> None:
    await _fill(probe, {1: seal(OTHER, "one"), 2: seal(OTHER, "two")})
    result = await _check(probe, _target())
    assert result["failed"] == ["check_probe.secret"]
    assert result["opened"] == []
    outcome = verdict({"THE_KEY": result})
    assert outcome["ok"] is False
    assert "THE_KEY" in outcome["error"]
    assert "check_probe.secret" in outcome["error"]


async def test_the_previous_key_opens_during_an_unfinished_rotation(probe: AsyncConnection) -> None:
    await _fill(probe, {1: seal(PREVIOUS, "one")})
    result = await _check(probe, _target())
    assert result["opened"] == ["check_probe.secret"]
    assert result["failed"] == []


async def test_a_column_without_tokens_passes(probe: AsyncConnection) -> None:
    assert (await _check(probe, _target()))["empty"] == ["check_probe.secret"]
    # Nothing but NULL and plain text is no token either: there is nothing to open.
    await _fill(probe, {1: None, 2: "typed before it was sealed"})
    result = await _check(probe, _target(plaintext_ok=True))
    assert result["empty"] == ["check_probe.secret"]
    assert verdict({"THE_KEY": result})["ok"] is True


async def test_one_unreadable_old_value_before_a_good_one_passes(probe: AsyncConnection) -> None:
    await _fill(probe, {1: seal(OTHER, "left from an older install"), 2: seal(CURRENT, "good")})
    result = await _check(probe, _target())
    assert result["opened"] == ["check_probe.secret"]
    assert result["failed"] == []


async def test_only_the_first_hundred_sealed_values_are_tried(probe: AsyncConnection) -> None:
    shut = seal(OTHER, "x")
    await _fill(probe, {i: shut for i in range(1, MAX_TOKENS + 1)} | {MAX_TOKENS + 1: seal(CURRENT, "late")})
    assert (await _check(probe, _target()))["failed"] == ["check_probe.secret"]


async def test_an_optional_column_that_nothing_opens_is_reported_and_does_not_fail(
    probe: AsyncConnection,
) -> None:
    await _fill(probe, {1: seal(OTHER, "not ours")})
    result = await _check(probe, _target(optional=True))
    assert result["optional_failed"] == ["check_probe.secret"]
    assert result["failed"] == []
    assert verdict({"THE_KEY": result})["ok"] is True


async def test_the_check_takes_no_lock(probe: AsyncConnection) -> None:
    await _fill(probe, {1: seal(CURRENT, "one")})
    seen: list[str] = []

    def spy(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        seen.append(statement.upper())

    event.listen(probe.sync_engine, "before_cursor_execute", spy)
    try:
        await _check(probe, _target())
    finally:
        event.remove(probe.sync_engine, "before_cursor_execute", spy)
    assert any("CHECK_PROBE" in sql for sql in seen)
    assert not any("FOR UPDATE" in sql for sql in seen)


# ── the command ───────────────────────────────────────────────────


@pytest.mark.parametrize("bad", ["", "openbao:secret/faden/master"])
async def test_a_key_that_is_empty_or_a_placeholder_is_refused_before_anything_is_read(
    monkeypatch: pytest.MonkeyPatch, bad: str,
) -> None:
    monkeypatch.setattr(settings, "settings_master_key", bad)
    outcome = await check_keys.run(engine=None)  # no engine: nothing may be opened
    assert outcome["ok"] is False
    assert "FADEN_BACKEND_SETTINGS_MASTER_KEY" in outcome["error"]
    assert "secret/faden" not in outcome["error"], "the value is never printed"


async def test_a_previous_key_that_is_a_placeholder_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "settings_master_key", CURRENT)
    monkeypatch.setattr(settings, "settings_master_key_previous", "openbao:secret/faden/old")
    outcome = await check_keys.run(engine=None)
    assert outcome["ok"] is False
    assert "FADEN_BACKEND_SETTINGS_MASTER_KEY_PREVIOUS" in outcome["error"]


async def _real_columns(dbsession: AsyncSession, sealed_with: str) -> AsyncConnection:
    from faden_backend.db.models.system_settings import SystemSettingSecret  # noqa: PLC0415

    # Another test's rows in this transaction-scoped database are not ours to judge.
    for table in ("system_setting_secret", "machine_ca", "machine_tls_client", "ray_cluster_ca"):
        await dbsession.execute(text(f"DELETE FROM {table}"))  # noqa: S608 - fixed names
    await dbsession.execute(text("UPDATE llm_providers SET api_key_encrypted = NULL"))
    dbsession.add(SystemSettingSecret(key="hf.token", ciphertext=seal(sealed_with, "hf_x")))
    await dbsession.flush()
    return await dbsession.connection()


async def test_the_command_passes_when_the_key_opens_the_stored_secrets(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = await _real_columns(dbsession, CURRENT)
    monkeypatch.setattr(settings, "settings_master_key", CURRENT)
    monkeypatch.setattr(settings, "settings_master_key_previous", "")
    outcome = await check_keys.run(engine=_Joined(connection))  # type: ignore[arg-type]
    assert outcome["ok"] is True, outcome
    keys = outcome["keys"]["FADEN_BACKEND_SETTINGS_MASTER_KEY"]
    assert keys["opened"] == ["system_setting_secret.ciphertext"]
    assert "machine_ca.key_sealed" in keys["empty"]
    assert keys["failed"] == []
    assert "error" not in outcome


async def test_the_command_fails_and_names_the_key_and_column_when_the_key_is_another(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = await _real_columns(dbsession, OTHER)
    monkeypatch.setattr(settings, "settings_master_key", CURRENT)
    monkeypatch.setattr(settings, "settings_master_key_previous", "")
    outcome = await check_keys.run(engine=_Joined(connection))  # type: ignore[arg-type]
    assert outcome["ok"] is False
    assert outcome["keys"]["FADEN_BACKEND_SETTINGS_MASTER_KEY"]["failed"] == ["system_setting_secret.ciphertext"]
    assert "FADEN_BACKEND_SETTINGS_MASTER_KEY" in outcome["error"]
    assert "system_setting_secret.ciphertext" in outcome["error"]
    assert CURRENT not in json.dumps(outcome)
    assert OTHER not in json.dumps(outcome)


def test_main_prints_one_json_line_last_and_exits_1_when_not_ok(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(settings, "settings_master_key", "")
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
