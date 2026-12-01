"""Going back from this release with the 0.7.2 faden: its code opens, checks and restores this release's backup.

Going back is the older faden plus ``faden restore`` of the upgrade's backup, on the newer compose file (Help:
Upgrading, Going back; OpenBao plan 16, C1). This release changes the backups: the pre-upgrade backup is
always encrypted (the backup key is made before it), the key record goes in beside ``.env.bak`` with its
checksum in the manifest, and the encrypted index names the release. These tests run the real 0.7.2 CLI,
taken from the ``v0.7.2`` tag, in a process of its own on a backup this CLI made: ``faden restore
--verify-only`` with the recovery key left on the server, then 0.7.2's ``restore_env``. The databases' part
of a restore (``pg_dump`` archives, the swap) is unchanged and is checked on the lab server (gate G2).

After going back, 0.7.2 leaves this release's key record beside the ``.env`` it put back: stale, and this CLI
writes it again from that ``.env`` once the keys open the data, when the install is upgraded forward.
"""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

from faden_cli.core import backup, backup_key, env_gen, key_check, key_record
from faden_cli.core.compose import ComposeContext

REPO = Path(__file__).resolve().parents[2]
REAL_RUN = subprocess.run  # before conftest's guard wraps it for each test


def _cli_072(tmp_path: Path) -> Path | None:
    """The 0.7.2 CLI's package, from the tag, in a folder of its own; ``None`` without git or the tag."""
    git = shutil.which("git")
    if git is None:
        return None
    # The package, and the PII catalogue it reads from the checkout when it carries no bundle.
    paths = ["cli/src/faden_cli", "pii/faden_pii/pii-catalog.json"]
    archive = REAL_RUN([git, "-C", str(REPO), "archive", "v0.7.2", *paths], capture_output=True,
                       check=False)
    if archive.returncode != 0:
        return None
    target = tmp_path / "faden-0.7.2"
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(target, filter="data")
    return target / "cli" / "src"


_SCRIPT = r"""
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import faden_cli
from click.testing import CliRunner
from faden_cli.commands import restore
from faden_cli.core import backup, backup_crypto, backup_key

assert faden_cli.__version__ == "0.7.2", faden_cli.__file__
folder, install = Path(sys.argv[2]), Path(sys.argv[3])
result = CliRunner().invoke(restore.restore_cmd, [str(folder), "--verify-only"])
key = backup_crypto.RecoveryKey.from_text(
    backup_key.pending(install).read_text(encoding="utf-8").strip().splitlines()[-1])
opened = backup_crypto.open_backup(folder, key)
manifest = backup.read_manifest(opened)
restored = backup.restore_env(opened, install / ".env")
backup_crypto.close_backup(folder)
print(json.dumps({"exit": result.exit_code, "output": result.output, "file": faden_cli.__file__,
                  "verify": backup.verify_backup(opened, manifest) if opened.exists() else "closed",
                  "restored": restored}))
"""


@pytest.fixture
def cli_072(tmp_path: Path) -> Path:
    found = _cli_072(tmp_path)
    if found is None:
        pytest.skip("needs git and the v0.7.2 tag")
    return found


def _made_by_this_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, bytes]:
    """An install of 0.7.2 upgraded by this CLI: its backup key, its record, its encrypted upgrade backup."""
    install = tmp_path / "fadenstack"
    install.mkdir()
    env = install / ".env"
    env.write_text("VERSION=0.7.2\nFADEN_BACKEND_SETTINGS_MASTER_KEY=master\nFADEN_GATEWAY_ENCRYPTION_KEY=chat\n",
                   encoding="utf-8")
    key_record.save_from_env(env)
    backup_key.create(install, unattended=True)  # what `faden upgrade -y` does before its backup (D48)

    def dumps(folder: Path, **_: Any) -> dict[str, str]:
        (folder / "faden_backend.dump").write_bytes(b"PGDMP")
        return {"faden_backend": "faden_backend.dump"}

    monkeypatch.setattr(backup, "compose_up", lambda *a, **k: 0)
    monkeypatch.setattr(backup, "dump_databases", dumps)
    monkeypatch.setattr(backup, "snapshot_volumes", lambda folder, **_: [])
    monkeypatch.setattr(backup, "get_migration_heads", lambda ctx: {"faden_backend": "abc"})
    result = backup.create_backup(ComposeContext(env_file=env, project_dir=install), output_dir=install / "backups",
                                  kind="upgrade")
    assert result.ok and result.encrypted_to and result.key_record == key_record.FILE
    backed_up = env.read_bytes()
    # The upgrade moves .env on to this release.
    env_gen.set_env_values(env, {"VERSION": "0.7.3"})
    return install, result.backup_dir, backed_up


def test_the_072_faden_opens_checks_and_restores_this_releases_encrypted_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cli_072: Path,
) -> None:
    install, folder, backed_up = _made_by_this_release(tmp_path, monkeypatch)
    config = tmp_path / "faden.yaml"
    config.write_text(f"version: 1\ninstall_dir: {install.as_posix()}\ncompose_file: docker-compose.yaml\n",
                      encoding="utf-8")

    proc = REAL_RUN(
        [sys.executable, "-c", _SCRIPT, str(cli_072), str(folder), str(install)],
        capture_output=True, text=True, check=False, env={**_environ(), "FADEN_CONFIG": str(config)},
    )

    assert proc.returncode == 0, proc.stderr
    answer = json.loads(proc.stdout.strip().splitlines()[-1])
    assert str(cli_072) in answer["file"], "the 0.7.2 code ran, not this CLI's"
    output = " ".join(answer["output"].split())
    assert answer["exit"] == 0, output
    assert "Using the recovery key still on this server" in output and "Checksums OK." in output
    assert "Backup of release 0.7.2" in output
    assert answer["restored"] is True
    assert (install / ".env").read_bytes() == backed_up, "the backup's .env is back"

    # 0.7.2 left this release's record: stale now, and written again once the keys open the data.
    assert key_record.state(install / ".env") == "stale"
    env_gen.set_env_values(install / ".env", {"FADEN_LOG_MAX_SIZE": "50m"})  # a write that keeps the keys
    key_check.check_and_record(install / ".env", [])  # conftest: the keys open the data
    assert key_record.state(install / ".env") == "fresh"


def _environ() -> dict[str, str]:
    import os  # noqa: PLC0415

    keep = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
    return {name: os.environ[name] for name in keep if name in os.environ} | {"PYTHONIOENCODING": "utf-8"}
