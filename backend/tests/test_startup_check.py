"""The backend exits before any worker starts when its master key does not open the stored session secret.

With several workers uvicorn started a worker that stopped in the lifespan again, so the container stayed
"running" and never healthy (OpenBao plan 16, round 6, V0c). The main process now checks once, before uvicorn:
the stored ``faden_backend.users_secret`` must open with ``FADEN_BACKEND_SETTINGS_MASTER_KEY`` (or the previous
key, mid-rotation), or the process exits 78 with the lifespan's message. What cannot be told there is left to
the lifespan: no master key, no database reachable, no row yet.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Coroutine
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from faden_backend import startup_check
from faden_backend.services.system_settings.crypto import SettingsCrypto
from faden_backend.settings import settings

KEY = startup_check.SECRET_ROW


@pytest.fixture
async def stored(_engine: AsyncEngine) -> AsyncGenerator[Callable[[str], Coroutine[Any, Any, None]]]:
    """Store a session secret sealed as given (committed: the check reads with its own engine); removed after."""

    async def put(ciphertext: str) -> None:
        async with _engine.begin() as conn:
            await conn.execute(text("DELETE FROM system_setting_secret WHERE key = :k"), {"k": KEY})
            await conn.execute(
                text("INSERT INTO system_setting_secret (key, ciphertext, nonce, kek_version) VALUES (:k, :c, '', '1')"),
                {"k": KEY, "c": ciphertext},
            )

    try:
        yield put
    finally:
        async with _engine.begin() as conn:
            await conn.execute(text("DELETE FROM system_setting_secret WHERE key = :k"), {"k": KEY})


@pytest.mark.anyio
async def test_a_secret_sealed_with_the_master_key_opens(stored: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "settings_master_key", "the-master-key-0123456789")
    await stored(SettingsCrypto("the-master-key-0123456789").encrypt("the session secret"))
    assert await startup_check.secret_opens() is True


@pytest.mark.anyio
async def test_a_secret_sealed_with_another_key_does_not(stored: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "settings_master_key", "the-master-key-0123456789")
    monkeypatch.setattr(settings, "settings_master_key_previous", "")
    await stored(SettingsCrypto("another-key-from-another-env").encrypt("the session secret"))
    assert await startup_check.secret_opens() is False


@pytest.mark.anyio
async def test_mid_rotation_the_previous_key_opens_it(stored: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "settings_master_key", "the-new-key-0123456789")
    monkeypatch.setattr(settings, "settings_master_key_previous", "the-old-key-0123456789")
    await stored(SettingsCrypto("the-old-key-0123456789").encrypt("the session secret"))
    assert await startup_check.secret_opens() is True


@pytest.mark.anyio
async def test_what_cannot_be_told_here_is_left_to_the_lifespan(
    stored: Any, monkeypatch: pytest.MonkeyPatch, _engine: AsyncEngine,
) -> None:
    monkeypatch.setattr(settings, "settings_master_key", "the-master-key-0123456789")
    async with _engine.begin() as conn:  # a first start: no row yet
        await conn.execute(text("DELETE FROM system_setting_secret WHERE key = :k"), {"k": KEY})
    assert await startup_check.secret_opens() is None
    monkeypatch.setattr(settings, "settings_master_key", "")
    assert await startup_check.secret_opens() is None, "no master key"
    monkeypatch.setattr(settings, "settings_master_key", "the-master-key-0123456789")
    monkeypatch.setattr(settings, "db_port", 1)  # nothing listens there
    monkeypatch.setattr(startup_check, "TIMEOUT_SECONDS", 3.0)
    assert await startup_check.secret_opens() is None, "no database reachable"


@pytest.mark.parametrize("key", ["the-master-key-0123456789", "x", "ü-non-ascii-key"])
def test_the_check_opens_exactly_what_settings_crypto_seals(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    """The check derives the Fernet itself (it stays out of the services package): it must be SettingsCrypto's."""
    monkeypatch.setattr(settings, "settings_master_key", key)
    monkeypatch.setattr(settings, "settings_master_key_previous", "")
    assert startup_check.opens(SettingsCrypto(key).encrypt("the session secret"))
    assert not startup_check.opens(SettingsCrypto(key + "-other").encrypt("the session secret"))
    assert not startup_check.opens("not a token")


@pytest.mark.parametrize(("answer", "exits"), [(False, True), (True, False), (None, False)])
def test_only_a_secret_that_does_not_open_ends_the_process(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], answer: bool | None, exits: bool,
) -> None:
    async def told() -> bool | None:
        return answer

    monkeypatch.setattr(startup_check, "secret_opens", told)
    if not exits:
        startup_check.stop_unless_secret_opens()
        return
    with pytest.raises(SystemExit) as stopped:
        startup_check.stop_unless_secret_opens()
    assert stopped.value.code == startup_check.EXIT_CODE == 78
    assert "The backend stops: the stored session secret (faden_backend.users_secret) does not open" in capsys.readouterr().err


def test_main_checks_before_uvicorn_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    import faden_backend.__main__ as entry

    order: list[str] = []
    monkeypatch.setattr(startup_check, "stop_unless_secret_opens", lambda: order.append("check"))
    monkeypatch.setattr(entry, "set_multiproc_dir", lambda: order.append("multiproc"))
    monkeypatch.setattr(entry.uvicorn, "run", lambda *a, **k: order.append("uvicorn"))
    monkeypatch.setattr("faden_backend.published_secrets.refuse_published_secrets", lambda s: None)
    entry.main()
    assert order == ["check", "multiproc", "uvicorn"]
