"""Backups in OpenBao plan 16, R0: the key record travels with ``.env``.

- A failed dump fails the whole backup: test_backup_complete.py covers that. Here every database dumps.
- The key record (``.faden-keys.json``) goes into every backup beside ``.env.bak``, checked like it, and a
  restore puts it back with ``.env`` (core/key_record.py).
- An encrypted backup names its release in the clear, so a faden older than it refuses it before the key.
- A nightly backup without a backup key says, in its log and in the audit trail, that it is not encrypted.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli.core import backup, backup_crypto, backup_key, key_record
from faden_cli.core.compose import ComposeContext


def _install(tmp_path: Path, *, record: bool) -> tuple[Path, ComposeContext]:
    install = tmp_path / "fadenstack"
    install.mkdir()
    env = install / ".env"
    env.write_text("VERSION=0.7.3\nFADEN_BACKEND_SETTINGS_MASTER_KEY=master\n", encoding="utf-8")
    if record:
        key_record.save_from_env(env)
    return install, ComposeContext(env_file=env, project_dir=install)


@pytest.fixture
def no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    def volumes(folder: Path, **_: Any) -> list[str]:
        (folder / "faden_audit.tar.gz").write_bytes(b"AUDIT")
        return ["faden_audit.tar.gz"]

    monkeypatch.setattr(backup, "compose_up", lambda *_a, **_k: 0)
    monkeypatch.setattr(backup, "snapshot_volumes", volumes)
    monkeypatch.setattr(backup, "get_migration_heads", lambda _ctx: {})
    monkeypatch.setattr(backup, "_docker_bin", lambda: "docker")


def _pg(monkeypatch: pytest.MonkeyPatch, *, failing: set[str]) -> None:
    """``psql`` lists three databases; ``pg_dump`` of the ones in *failing* fails."""

    def run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        if "psql" in cmd:
            return subprocess.CompletedProcess(cmd, 0, b"faden_backend\nfaden_gateway\nrag\n", b"")
        db = cmd[-1]
        if db in failing:
            return subprocess.CompletedProcess(cmd, 1, b"", b'pg_dump: error: query failed: out of shared memory\n')
        return subprocess.CompletedProcess(cmd, 0, f"DUMP {db}".encode(), b"")

    monkeypatch.setattr(backup.subprocess, "run", run)


def test_every_database_dumped_is_a_backup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_docker: None) -> None:
    install, ctx = _install(tmp_path, record=False)
    _pg(monkeypatch, failing=set())
    result = backup.create_backup(ctx, output_dir=install / "backups")
    assert result.ok and set(result.databases) == {"faden_backend", "faden_gateway", "rag"}


def test_the_key_record_goes_into_the_backup_and_back_with_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_docker: None,
) -> None:
    install, ctx = _install(tmp_path, record=True)
    _pg(monkeypatch, failing=set())
    recorded = key_record.path_for(ctx.env_file).read_bytes()  # type: ignore[arg-type]

    result = backup.create_backup(ctx, output_dir=install / "backups")

    folder = result.backup_dir
    manifest = backup.read_manifest(folder)
    assert manifest is not None and manifest["key_record"] == key_record.FILE
    assert (folder / key_record.FILE).read_bytes() == recorded
    assert backup.verify_backup(folder, manifest) == []
    (folder / key_record.FILE).write_text("{}", encoding="utf-8")
    assert backup.verify_backup(folder, manifest) == [f"Checksum mismatch for {key_record.FILE}"]
    (folder / key_record.FILE).write_bytes(recorded)

    # The install moves on (a hand edit), then the backup is restored: .env and its record as they were.
    ctx.env_file.write_text("VERSION=0.7.3\nFADEN_BACKEND_SETTINGS_MASTER_KEY=other\n", encoding="utf-8")  # type: ignore[union-attr]
    key_record.path_for(ctx.env_file).write_text('{"format": 1, "keys": {}}', encoding="utf-8")  # type: ignore[arg-type]
    assert backup.restore_env(folder, ctx.env_file, key_record_file=manifest["key_record"])  # type: ignore[arg-type]
    assert key_record.path_for(ctx.env_file).read_bytes() == recorded  # type: ignore[arg-type]
    assert key_record.state(ctx.env_file) == "fresh"  # type: ignore[arg-type]


def test_a_backup_without_a_record_leaves_the_install_without_one_after_its_restore(tmp_path: Path) -> None:
    """The live record describes the databases a restore replaces; the key check writes the restored one's."""
    install, ctx = _install(tmp_path, record=True)
    folder = tmp_path / "old-backup"
    folder.mkdir()
    (folder / ".env.bak").write_text("VERSION=0.7.2\nFADEN_BACKEND_SETTINGS_MASTER_KEY=old\n", encoding="utf-8")

    assert backup.restore_env(folder, ctx.env_file, key_record_file="")  # type: ignore[arg-type]

    assert not key_record.path_for(ctx.env_file).exists()  # type: ignore[arg-type]


def test_a_restore_keeps_the_live_record_and_its_go_back_puts_it_back(tmp_path: Path) -> None:
    install, ctx = _install(tmp_path, record=True)
    live_env, live_record = ctx.env_file.read_bytes(), key_record.path_for(ctx.env_file).read_bytes()  # type: ignore[union-attr,arg-type]
    manifest = {"env_snapshot": ".env.bak"}

    kept = backup.keep_before_restore(ctx, manifest, tmp_path / "kept", db_only=False, skip_env=False, volumes=[])
    ctx.env_file.write_text("RESTORED=1\n", encoding="utf-8")  # type: ignore[union-attr]
    key_record.path_for(ctx.env_file).unlink()  # type: ignore[arg-type]

    assert backup.put_back(kept, ctx) == []
    assert ctx.env_file.read_bytes() == live_env  # type: ignore[union-attr]
    assert key_record.path_for(ctx.env_file).read_bytes() == live_record  # type: ignore[arg-type]
    assert (tmp_path / "kept" / f"{key_record.FILE}.before").read_bytes() == live_record


def test_an_encrypted_backup_names_its_release_in_the_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_docker: None,
) -> None:
    install, ctx = _install(tmp_path, record=True)
    _pg(monkeypatch, failing=set())
    backup_key.create(install, unattended=True)

    result = backup.create_backup(ctx, output_dir=install / "backups", kind="upgrade")

    index = backup_crypto.read_index(result.backup_dir)
    assert index is not None and index["release"] == "0.7.3" and index["kind"] == "upgrade"
    assert (result.backup_dir / (key_record.FILE + backup_crypto.SUFFIX)).is_file(), "encrypted like the rest"
    assert not (result.backup_dir / key_record.FILE).exists()


def test_a_nightly_backup_without_a_key_warns_in_its_log_and_the_audit_trail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_cli.commands import backup as backup_cmd  # noqa: PLC0415
    from faden_cli.core import backend_tool  # noqa: PLC0415

    install, ctx = _install(tmp_path, record=False)
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(backup_cmd, "load_config", lambda: SimpleNamespace(install_path=install))
    monkeypatch.setattr(backup_cmd, "build_context_from_config", lambda cfg: ctx)
    monkeypatch.setattr(
        backup_cmd, "create_backup",
        lambda *a, **k: backup.BackupResult(backup_dir=install / "backups" / "x", databases={"a": "a.dump"}),
    )
    monkeypatch.setattr(backend_tool, "record_event", lambda *a, **k: events.append({"args": a, **k}) or True)

    result = CliRunner().invoke(backup_cmd.backup_cmd, ["--kind", "nightly", "-y"])

    assert result.exit_code == 0, result.output
    assert "This nightly backup is NOT encrypted" in result.output
    assert events[0]["severity"] == "high" and "not encrypted" in events[0]["metadata"]["warning"]

    events.clear()
    result = CliRunner().invoke(backup_cmd.backup_cmd, ["--kind", "manual", "-y"])
    assert "NOT encrypted" not in result.output and events[0]["severity"] == "normal"
    assert json.dumps(events[0]["metadata"])  # counts and ids only
