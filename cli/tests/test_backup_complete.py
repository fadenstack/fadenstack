"""A backup holds every database, or it is none.

A database whose ``pg_dump`` failed was left out with a warning, and the backup said it was made: a restore of
it brought the install back without that database, and the rotation counted it as a whole one.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli.commands import backup as backup_command
from faden_cli.core import backup
from faden_cli.core.compose import ComposeContext

ERROR = (
    b"pg_dump: error: query failed: ERROR:  out of shared memory\n"
    b"HINT:  You might need to increase max_locks_per_transaction.\n"
    b"pg_dump: detail: Query was: LOCK TABLE public.request_log IN ACCESS SHARE MODE\n"
)


@pytest.fixture
def ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ComposeContext:
    """An install whose Postgres and volumes are answered here."""
    install = tmp_path / "fadenstack"
    install.mkdir()
    (install / ".env").write_text("VERSION=0.7.3\n", encoding="utf-8")
    monkeypatch.setattr(backup, "compose_up", lambda *_a, **_k: 0)
    monkeypatch.setattr(backup, "snapshot_volumes", lambda *_a, **_k: [])
    monkeypatch.setattr(backup, "get_migration_heads", lambda _ctx: {})
    monkeypatch.setattr(backup, "_docker_bin", lambda: "docker")
    return ComposeContext(env_file=install / ".env", project_dir=install)


def _pg(monkeypatch: pytest.MonkeyPatch, *, failing: dict[str, bytes]) -> None:
    """``psql`` lists three databases; ``pg_dump`` of the ones in *failing* fails with what is given."""

    def run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        if "psql" in cmd:
            return subprocess.CompletedProcess(cmd, 0, b"faden_backend\nfaden_gateway\nrag\n", b"")
        if cmd[-1] in failing:
            return subprocess.CompletedProcess(cmd, 1, b"half a dump", failing[cmd[-1]])
        return subprocess.CompletedProcess(cmd, 0, f"DUMP {cmd[-1]}".encode(), b"")

    monkeypatch.setattr(backup.subprocess, "run", run)


def _names(ctx: ComposeContext) -> list[str]:
    return sorted(p.name for p in (Path(str(ctx.project_dir)) / "backups").iterdir())


def _earlier(ctx: ComposeContext, count: int) -> list[str]:
    """Nightly backups of the days before, each with its manifest."""
    for day in range(1, count + 1):
        folder = Path(str(ctx.project_dir)) / "backups" / f"2026120{day}T030000Z"
        folder.mkdir(parents=True)
        (folder / "faden_backend.dump").write_bytes(b"DUMP")
        backup.write_manifest(
            folder, databases={"faden_backend": "faden_backend.dump"}, env_snapshot="", volumes=[],
            migration_heads={}, kind="nightly",
        )
    return _names(ctx)


def test_a_failed_dump_fails_the_backup_and_leaves_no_backup(
    ctx: ComposeContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pg(monkeypatch, failing={"faden_gateway": ERROR, "rag": b""})

    result = backup.create_backup(ctx, output_dir=Path(str(ctx.project_dir)) / "backups")

    assert not result.ok
    assert result.errors[:2] == [
        "pg_dump failed for faden_gateway: pg_dump: error: query failed: ERROR:  out of shared memory",
        "pg_dump failed for rag: exit code 1",
    ]
    assert "no backup was made" in result.errors[2]
    assert not result.backup_dir.exists() and _names(ctx) == [], "nothing incomplete is left"


@pytest.mark.parametrize(("said", "reason"), [
    (b"psql: FATAL:  sorry, too many clients already\nmore\n", "psql: FATAL:  sorry, too many clients already"),
    (b"", "exit code 2"),
])
def test_a_server_that_does_not_list_its_databases_fails_the_backup(
    said: bytes, reason: str, ctx: ComposeContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dumps would work: a fixed list was taken then, and a database it does not name was left out."""

    def run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        if "psql" in cmd:
            return subprocess.CompletedProcess(cmd, 2, b"", said)
        return subprocess.CompletedProcess(cmd, 0, b"DUMP", b"")

    before = _earlier(ctx, 3)
    monkeypatch.setattr(backup.subprocess, "run", run)

    result = backup.create_backup(
        ctx, output_dir=Path(str(ctx.project_dir)) / "backups", retain=3, kind="nightly",
    )

    assert not result.ok
    assert result.errors[0] == f"The databases could not be listed: {reason}"
    assert "no backup was made" in result.errors[1]
    assert _names(ctx) == before


def test_a_disk_without_room_is_said_the_same_way(
    ctx: ComposeContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _pg(monkeypatch, failing={})

    def full(path: Path, data: bytes) -> None:
        path.write_bytes(data[:2])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backup, "write_private", full)

    result = backup.create_backup(ctx, output_dir=Path(str(ctx.project_dir)) / "backups")

    assert not result.ok
    assert result.errors[0] == "pg_dump failed for faden_backend: No space left on device"
    assert _names(ctx) == [], "its room is free again"


def test_a_whole_backup_in_the_same_folder_is_never_removed(
    ctx: ComposeContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two runs in one second share a folder's name."""
    _pg(monkeypatch, failing={"rag": ERROR})
    output = Path(str(ctx.project_dir)) / "backups"
    monkeypatch.setattr(backup, "is_backup", lambda _folder: True)

    result = backup.create_backup(ctx, output_dir=output)

    assert not result.ok and result.backup_dir.is_dir()


def test_a_failed_nightly_removes_no_backup_from_before(
    ctx: ComposeContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _earlier(ctx, 3)
    output = Path(str(ctx.project_dir)) / "backups"

    for _ in range(4):
        _pg(monkeypatch, failing={"faden_gateway": ERROR})
        assert not backup.create_backup(ctx, output_dir=output, retain=3, kind="nightly").ok
        assert _names(ctx) == before, "a run that made nothing pushes nothing out"

    _pg(monkeypatch, failing={})
    result = backup.create_backup(ctx, output_dir=output, retain=3, kind="nightly")
    assert result.ok
    assert _names(ctx) == [*before[1:], result.backup_dir.name], "a whole one does"


def test_every_database_dumped_is_a_backup(ctx: ComposeContext, monkeypatch: pytest.MonkeyPatch) -> None:
    _pg(monkeypatch, failing={})

    result = backup.create_backup(ctx, output_dir=Path(str(ctx.project_dir)) / "backups")

    assert result.ok and set(result.databases) == {"faden_backend", "faden_gateway", "rag"}
    manifest = backup.read_manifest(result.backup_dir)
    assert manifest is not None and backup.verify_backup(result.backup_dir, manifest) == []


def test_the_command_ends_with_an_error(ctx: ComposeContext, monkeypatch: pytest.MonkeyPatch) -> None:
    """The nightly run ends as failed, the reason in its log; ``faden upgrade`` stops on the same result."""
    _pg(monkeypatch, failing={"faden_backend": ERROR})

    class _Config:
        install_path = Path(str(ctx.project_dir))

    monkeypatch.setattr(backup_command, "load_config", lambda: _Config())
    monkeypatch.setattr(backup_command, "build_context_from_config", lambda _cfg: ctx)

    result = CliRunner().invoke(backup_command.backup_cmd, ["-y"])

    assert result.exit_code == 1, result.output
    assert "pg_dump failed for faden_backend" in result.output
    assert "Backup created" not in result.output
