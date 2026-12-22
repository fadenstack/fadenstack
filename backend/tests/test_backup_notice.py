"""The console's notice of a failed, unencrypted or missing nightly backup (services/backup_notice.py).

The ``faden`` command records each backup in the audit trail (``source: cli``); the notice reads only that.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.containers import AuditEvent, AuditResult
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services import backup_notice
from faden_backend.services.extensions import registry

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


async def _event(
    session: AsyncSession, action: str, when: datetime, *, source: str = "cli", **meta: Any,
) -> None:
    session.add(AuditEvent(
        id=uuid.uuid4(), time=when, action=action, target_type="install", target_id="x",
        result=AuditResult.ALLOW, severity="high", metadata_json=json.dumps(meta), source=source,
    ))
    await session.flush()


def _codes(found: list[Any]) -> list[tuple[str, str]]:
    return [(n.code, n.severity) for n in found]


async def test_nothing_recorded_nothing_said(dbsession: AsyncSession) -> None:
    assert await backup_notice.notices(dbsession, now=NOW) == []


async def test_a_failed_nightly_backup_is_an_error_until_the_next_one_is_made(dbsession: AsyncSession) -> None:
    night = NOW - timedelta(hours=9)
    await _event(dbsession, "backup.create", night - timedelta(days=1), kind="nightly", encrypted_to="k1")
    await _event(dbsession, "backup.failed", night, kind="nightly", errors=["pg_dump failed for faden_backend"])
    await _event(dbsession, "backup.create", night + timedelta(hours=2), kind="manual", encrypted_to="k1")

    found = await backup_notice.notices(dbsession, now=NOW)
    assert _codes(found) == [("backup_nightly_failed", "error")]
    assert found[0].params == {"date": night.isoformat()}
    assert "pg_dump" not in repr(found), "the reason stays in the audit log and the server's log"

    await _event(dbsession, "backup.create", night + timedelta(days=1), kind="nightly", encrypted_to="k1")
    assert await backup_notice.notices(dbsession, now=NOW + timedelta(days=1)) == []


async def test_an_unencrypted_nightly_backup_and_one_that_kept_every_older_one(dbsession: AsyncSession) -> None:
    night = NOW - timedelta(hours=9)
    await _event(dbsession, "backup.create", night, kind="nightly", rotation_held=["FADEN_BACKEND_CREDENTIAL_PEPPER"])

    found = await backup_notice.notices(dbsession, now=NOW)
    assert _codes(found) == [("backup_nightly_kept_all", "warning"), ("backup_nightly_unencrypted", "warning")]
    assert found[0].params == {"date": night.isoformat(), "names": "FADEN_BACKEND_CREDENTIAL_PEPPER"}


async def test_a_night_without_a_backup_is_told_after_two_days(dbsession: AsyncSession) -> None:
    switched_on = NOW - timedelta(days=5)
    await _event(dbsession, "backup.schedule", switched_on, on=True, at="03:00", retain=7)
    assert _codes(await backup_notice.notices(dbsession, now=NOW)) == [("backup_nightly_missing", "warning")]

    last = NOW - timedelta(hours=47)
    await _event(dbsession, "backup.create", last, kind="nightly", encrypted_to="k1")
    assert await backup_notice.notices(dbsession, now=NOW) == []
    late = await backup_notice.notices(dbsession, now=NOW + timedelta(hours=2))
    assert _codes(late) == [("backup_nightly_missing", "warning")]
    assert late[0].params == {"date": last.isoformat()}


async def test_switched_off_no_night_is_missed(dbsession: AsyncSession) -> None:
    """Also when it was switched off with an earlier release: ``--off`` once more tells the console."""
    await _event(dbsession, "backup.create", NOW - timedelta(days=30), kind="nightly", encrypted_to="k1")
    assert _codes(await backup_notice.notices(dbsession, now=NOW)) == [("backup_nightly_missing", "warning")]

    await _event(dbsession, "backup.schedule", NOW - timedelta(days=1), on=False)
    assert await backup_notice.notices(dbsession, now=NOW) == []


async def test_only_what_the_faden_command_recorded_counts(dbsession: AsyncSession) -> None:
    await _event(dbsession, "backup.failed", NOW - timedelta(hours=1), source="api", kind="nightly")
    assert await backup_notice.notices(dbsession, now=NOW) == []


async def test_the_endpoint_says_it(
    fastapi_app: FastAPI, client: AsyncClient, dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "admin_notices", [])
    admin = User(id=uuid.uuid4(), email="admin@example.com", hashed_password="x",  # noqa: S106
                 is_active=True, is_verified=True, is_superuser=True)
    fastapi_app.dependency_overrides[current_active_user] = lambda: admin
    await _event(dbsession, "backup.failed", datetime.now(UTC) - timedelta(hours=1), kind="nightly")

    r = await client.get(fastapi_app.url_path_for("admin_notices"))

    assert [n["code"] for n in r.json()] == ["backup_nightly_failed"]
