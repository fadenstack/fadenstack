"""The backend does not replace a session secret it cannot open.

A stored ``faden_backend.users_secret`` that the settings crypto cannot open means the stored data was sealed
with another key. Seeding a new secret would sign everyone out and hide that; the backend stops instead and
writes nothing.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.services.system_settings.crypto import SettingsCrypto
from faden_backend.settings import settings
from faden_backend.web.lifespan import _seed_secrets

KEY_A = "the-key-the-data-was-sealed-with-0123"
KEY_B = "another-master-key-in-the-env-9876543"


def _app(session: AsyncSession) -> Any:
    @asynccontextmanager
    async def factory() -> AsyncIterator[AsyncSession]:
        yield session  # the test's own transaction: a commit here is kept inside it, then rolled back

    return SimpleNamespace(state=SimpleNamespace(db_session_factory=factory))


async def _rows(session: AsyncSession) -> dict[str, str]:
    result = await session.execute(
        text("SELECT key, ciphertext FROM system_setting_secret WHERE key IN ('faden_backend.users_secret', 'faden_gateway.jwt_secret') ORDER BY key"),
    )
    return {row.key: row.ciphertext for row in result}


async def test_a_secret_sealed_with_another_key_stops_the_start_and_is_left_alone(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await dbsession.execute(text("DELETE FROM system_setting_secret"))
    sealed = SettingsCrypto(KEY_A).encrypt("the-session-secret")
    await dbsession.execute(
        text(
            "INSERT INTO system_setting_secret (key, ciphertext, nonce, kek_version) "
            "VALUES ('faden_backend.users_secret', :c, '', 1)"
        ),
        {"c": sealed},
    )
    monkeypatch.setattr(settings, "settings_master_key", KEY_B)
    monkeypatch.setattr(settings, "settings_master_key_previous", "")

    with pytest.raises(RuntimeError) as stopped:
        await _seed_secrets(_app(dbsession))

    message = str(stopped.value)
    assert "FADEN_BACKEND_SETTINGS_MASTER_KEY" in message
    assert "sealed with another key" in message
    assert "faden secrets rotate" in message
    assert KEY_A not in message
    assert KEY_B not in message
    assert await _rows(dbsession) == {"faden_backend.users_secret": sealed}, "nothing was written"


async def test_a_secret_sealed_with_the_previous_key_still_opens_and_is_kept(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await dbsession.execute(text("DELETE FROM system_setting_secret"))
    await dbsession.execute(
        text(
            "INSERT INTO system_setting_secret (key, ciphertext, nonce, kek_version) "
            "VALUES ('faden_backend.users_secret', :c, '', 1)"
        ),
        {"c": SettingsCrypto(KEY_A).encrypt("the-session-secret")},
    )
    monkeypatch.setattr(settings, "settings_master_key", KEY_B)
    monkeypatch.setattr(settings, "settings_master_key_previous", KEY_A)
    monkeypatch.setattr(settings, "users_secret", "", raising=False)

    await _seed_secrets(_app(dbsession))

    rows = await _rows(dbsession)
    assert set(rows) == {"faden_backend.users_secret", "faden_gateway.jwt_secret"}
    assert {SettingsCrypto(KEY_B).decrypt(value) for value in rows.values()} == {"the-session-secret"}


async def test_without_a_row_a_secret_is_generated(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await dbsession.execute(text("DELETE FROM system_setting_secret"))
    monkeypatch.setattr(settings, "settings_master_key", KEY_B)
    monkeypatch.setattr(settings, "settings_master_key_previous", "")
    monkeypatch.setattr(settings, "users_secret", "", raising=False)

    await _seed_secrets(_app(dbsession))

    rows = await _rows(dbsession)
    assert set(rows) == {"faden_backend.users_secret", "faden_gateway.jwt_secret"}
    assert len({SettingsCrypto(KEY_B).decrypt(value) for value in rows.values()}) == 1
