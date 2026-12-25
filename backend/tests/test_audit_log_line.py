"""An audit event's log line stays below Docker's 16 KiB split, so it keeps its mark.

Docker's json-file log driver splits a log line above 16 KiB into parts, and only the first part would carry
the ``AUDIT {`` mark that Alloy labels and the console's log viewer filters by. The log line is cut to
``chain.LOG_LINE_MAX_BYTES``; the file copy ``audit.jsonl`` keeps the whole event.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from faden_backend.db.models.containers import AuditEvent, AuditResult
from faden_backend.services.audit import chain

DOCKER_SPLIT_BYTES = 16 * 1024
#: Quotes and non-ASCII letters: each takes more than one byte in the JSON line.
LONG = '{"note":"\u00e4\u00f6\u00fc \u201cquoted\u201d"}' * 3000


def _event(**fields: Any) -> AuditEvent:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "time": datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
        "actor_email": "pat@example.com",
        "action": "auth.sign_in.failed",
        "target_type": "user",
        "target_id": "pat@example.com",
        "result": AuditResult.DENY,
        "severity": "warning",
        "metadata_json": json.dumps({"reason": "bad_password"}),
        "client_ip": "192.0.2.7",
        "request_id": "req-1",
        "user_agent": "curl/8",
        "source": "backend",
        "prev_hash": "a" * 64,
        "hash": "b" * 64,
    }
    values.update(fields)
    return AuditEvent(**values)


def _size(line: str) -> int:
    return len(line.encode("utf-8"))


def test_a_short_event_is_logged_whole() -> None:
    event = _event()
    assert chain.log_line(event) == chain.copy_line(event)


def test_long_metadata_is_cut_and_the_line_names_what_was_cut() -> None:
    event = _event(metadata_json=LONG)
    assert _size(chain.copy_line(event)) > DOCKER_SPLIT_BYTES
    line = chain.log_line(event)
    assert _size(line) <= chain.LOG_LINE_MAX_BYTES
    body = json.loads(line)
    assert body["cut"] == ["metadata_json"]
    assert LONG.startswith(body["metadata_json"])
    assert len(body["metadata_json"]) > 100
    assert body["hash"] == event.hash
    assert body["id"] == str(event.id)
    assert body["actor_email"] == event.actor_email


def test_every_field_too_long_still_fits() -> None:
    event = _event(**dict.fromkeys(
        (
            "actor_email", "action", "target_type", "target_id", "severity", "metadata_json", "client_ip",
            "request_id", "user_agent", "source",
        ),
        LONG,
    ))
    line = chain.log_line(event)
    assert _size(line) <= chain.LOG_LINE_MAX_BYTES
    body = json.loads(line)
    assert len(body["cut"]) == 10
    for name in ("id", "time", "result", "prev_hash", "hash"):
        assert body[name] == chain.canonical(event).get(name, event.hash)


def test_the_cut_ends_on_a_whole_character() -> None:
    cut = chain._cut  # noqa: SLF001
    assert cut("\u00e4" * 100, 9) == "\u00e4" * 3  # '"' + 3 x 2 bytes + '"' = 8
    assert cut('"' * 100, 10) == '"' * 4  # each quote is two bytes as JSON
    assert cut("short", 512) == "short"


def test_the_log_gets_the_cut_line_and_the_file_copy_the_whole_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    log = MagicMock()
    monkeypatch.setattr(chain, "logger", log)
    monkeypatch.setattr(chain._settings, "audit_dir", tmp_path)  # noqa: SLF001
    event = _event(metadata_json=LONG)
    chain._copy(event)  # noqa: SLF001
    template, logged = log.info.call_args.args
    assert template == "AUDIT %s"
    assert logged == chain.log_line(event)
    assert _size("AUDIT " + logged) < DOCKER_SPLIT_BYTES
    assert (tmp_path / "audit.jsonl").read_text(encoding="utf-8") == chain.copy_line(event) + "\n"


@pytest.fixture
async def own_trail(_engine: AsyncEngine, tmp_path: Path) -> AsyncGenerator[Path]:
    """The trail as the running app has it: committed on its own, copied to a folder; cleaned up after."""
    factory = async_sessionmaker(_engine, expire_on_commit=False)
    chain.configure(factory, tmp_path)
    try:
        yield tmp_path
    finally:
        chain.configure(None, None)
        async with factory() as session:
            await session.execute(delete(AuditEvent))
            await session.commit()


@pytest.mark.anyio
async def test_a_long_event_is_one_marked_line_and_the_chain_and_file_keep_it_whole(
    _engine: AsyncEngine, own_trail: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    log = MagicMock()
    monkeypatch.setattr(chain, "logger", log)
    metadata = json.dumps({"note": "\u00e4\u00f6\u00fc \u201cquoted\u201d " * 3000}, ensure_ascii=False)
    await chain.append(chain.NewEvent("thing.make", "thing", "1", AuditResult.ALLOW, metadata_json=metadata))

    factory = async_sessionmaker(_engine, expire_on_commit=False)
    async with factory() as session:
        event = (await session.execute(select(AuditEvent).where(AuditEvent.action == "thing.make"))).scalar_one()
        assert (await chain.verify(session, own_trail)).ok
    # The chain keeps the whole event.
    assert event.metadata_json == metadata
    assert chain.event_hash(event) == event.hash

    # The log gets it as one marked line, below Docker's split.
    logged = [call.args[1] for call in log.info.call_args_list if call.args[:1] == ("AUDIT %s",)]
    assert len(logged) == 1
    line = "AUDIT " + logged[0]
    assert line.startswith("AUDIT {")
    assert "\n" not in line
    assert _size(line) < DOCKER_SPLIT_BYTES
    assert json.loads(logged[0])["hash"] == event.hash
    assert json.loads(logged[0])["cut"] == ["metadata_json"]

    # The file copy keeps the whole event.
    copy = (own_trail / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    whole = json.loads(copy[-1])
    assert whole["metadata_json"] == metadata
    assert whole["hash"] == event.hash
