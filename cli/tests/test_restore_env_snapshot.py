"""The ``.env`` the backup check verifies is the one a restore puts in: the backup's ``.env.bak``.

The check (``backup.verify_backup``) verified the file the manifest names (``env_snapshot``), while a restore
put in ``.env.bak`` whatever the manifest said. The check refuses a manifest that names another file, so the
restore stops before anything changes.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from click.testing import CliRunner

from faden_cli.commands import restore
from faden_cli.core import backup, key_record
from faden_cli.core.env_gen import write_env_file


def _checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("name", ["other.env", "../.env", "sub/.env.bak", ".env"])
def test_the_check_refuses_a_manifest_that_names_another_env_file(tmp_path: Path, name: str) -> None:
    (tmp_path / ".env.bak").write_text("A=1\n", encoding="utf-8")
    manifest = {"env_snapshot": name, "env_sha256": _checksum(tmp_path / ".env.bak")}

    errors = backup.verify_backup(tmp_path, manifest)

    wanted = f"as the .env snapshot: a backup's is {backup.ENV_SNAPSHOT}"
    assert any(wanted in line for line in errors), errors


def test_the_check_verifies_the_env_bak_a_restore_puts_in(tmp_path: Path) -> None:
    (tmp_path / ".env.bak").write_text("A=1\n", encoding="utf-8")
    manifest = {"env_snapshot": ".env.bak", "env_sha256": _checksum(tmp_path / ".env.bak")}
    assert backup.verify_backup(tmp_path, manifest) == []

    (tmp_path / ".env.bak").write_text("A=2\n", encoding="utf-8")
    assert backup.verify_backup(tmp_path, manifest) == ["Checksum mismatch for .env.bak"]


def test_a_restore_of_a_manifest_that_names_another_env_file_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The named file passes its checksum; the restore stops before the databases or the .env change."""
    (tmp_path / ".env.bak").write_text("A=not-checked\n", encoding="utf-8")
    (tmp_path / "other.env").write_text("A=checked\n", encoding="utf-8")
    manifest = {"databases": {}, "env_snapshot": "other.env", "env_sha256": _checksum(tmp_path / "other.env")}
    prepared: list[object] = []
    monkeypatch.setattr(restore, "read_manifest", lambda path: manifest)
    monkeypatch.setattr(restore, "prepare_restore", lambda *a, **k: prepared.append(a))

    result = CliRunner().invoke(restore.restore_cmd, [str(tmp_path), "-y"])

    assert result.exit_code == 1, result.output
    assert "a backup's is .env.bak" in " ".join(result.output.split())
    assert prepared == [], "stopped before the databases were restored beside the live ones"


def test_the_backup_named_as_holding_a_key_holds_it_in_its_env_bak(tmp_path: Path) -> None:
    """Not in a file the manifest names: the message tells the administrator to look in .env.bak."""
    key = "FADEN_BACKEND_SETTINGS_MASTER_KEY"
    env = tmp_path / ".env"
    write_env_file(env, {key: "the-recorded-key"})
    key_record.save_from_env(env)
    folder = tmp_path / "backups" / "2026-12-01"
    folder.mkdir(parents=True)
    write_env_file(folder / "other.env", {key: "the-recorded-key"})
    (folder / "manifest.json").write_text('{"env_snapshot": "other.env"}', encoding="utf-8")
    write_env_file(folder / ".env.bak", {key: "another-key"})
    assert key_record.backup_holding(env, [key])[0] is None

    write_env_file(folder / ".env.bak", {key: "the-recorded-key"})
    assert key_record.backup_holding(env, [key])[0] == folder
