"""``faden restore`` refuses a backup of a release newer than the CLI (OpenBao plan 16, D46).

Going back is the older faden restoring a backup taken before the upgrade. The other way round, an older
faden restoring a newer release's backup, puts a ``.env`` it does not know in place and starts the newer
images with this faden's writers on it. The manifest's ``release`` (the install's ``VERSION``) decides, never
``faden_version`` (an upgrade's backup is taken by the newer faden and holds the release before); a manifest
without one passes. An encrypted backup says its release in its clear index, so the refusal comes before the
recovery key is asked for.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from faden_cli import __version__
from faden_cli.commands import restore
from faden_cli.core import backup, backup_crypto


def _backup(tmp_path: Path, release: str, *, faden_version: str = __version__) -> Path:
    folder = tmp_path / "backup"
    folder.mkdir()
    (folder / "x.dump").write_bytes(b"DUMP")
    backup.write_manifest(folder, databases={"x": "x.dump"}, env_snapshot="", volumes=[], migration_heads={},
                          release=release)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    manifest["faden_version"] = faden_version
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return folder


@pytest.fixture
def nothing_runs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(restore, "load_config", lambda: pytest.fail("refused before the install is touched"))
    monkeypatch.setattr(restore, "compose_up", lambda *a, **k: calls.append("up") or 0)
    return calls


def test_a_backup_of_a_newer_release_is_refused_before_anything(
    tmp_path: Path, nothing_runs: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_cli.core import update_check  # noqa: PLC0415

    monkeypatch.setattr(update_check, "installer", lambda: "pipx")
    folder = _backup(tmp_path, "99.0.0")

    result = CliRunner().invoke(restore.restore_cmd, [str(folder), "-y"])

    assert result.exit_code == 1
    text = " ".join(result.output.split())
    assert f"This backup is of release 99.0.0, newer than this faden ({__version__}): nothing was changed" in text
    assert "fadenstack==99.0.0" in text
    assert "Checksums" not in text and nothing_runs == []


@pytest.mark.parametrize("release", ["", __version__, "0.6.0", "not-a-version"])
def test_the_same_an_older_or_no_release_passes_the_check(tmp_path: Path, release: str) -> None:
    folder = _backup(tmp_path, release, faden_version="99.0.0")  # the CLI that took it does not count

    result = CliRunner().invoke(restore.restore_cmd, [str(folder), "--verify-only"])

    assert result.exit_code == 0, result.output
    assert "Checksums OK." in result.output


def test_an_encrypted_newer_backup_is_refused_before_the_key_is_asked(tmp_path: Path, nothing_runs: list[str]) -> None:
    folder = tmp_path / "encrypted"
    folder.mkdir()
    (folder / "manifest.json.fenc").write_bytes(b"sealed")
    (folder / backup_crypto.INDEX).write_text(json.dumps({
        "format": backup_crypto.FORMAT, "kind": "upgrade", "release": "99.0.0", "key_id": "abc", "files": 1,
    }), encoding="utf-8")

    result = CliRunner().invoke(restore.restore_cmd, [str(folder), "-y"], input="")

    assert result.exit_code == 1
    assert "newer than this faden" in result.output and "Recovery key" not in result.output
