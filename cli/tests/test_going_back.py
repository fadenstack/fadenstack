"""Going back from this release with an older faden: its code opens, checks and restores this release's backup.

Going back is ``faden restore`` of the upgrade's backup, then the older faden and its ``faden deploy`` (Help:
Upgrading, Going back; OpenBao plan 16, C1). An older faden's restore must still work, as a fallback. This
release changes the backups: the pre-upgrade backup is always encrypted (the backup key is made before it), the
key record goes in beside ``.env.bak`` with its checksum in the manifest, and the encrypted index names the
release. These tests run the real CLI of 0.7.4.1 (the release before this one), 0.7.4, 0.7.3 and 0.7.2, each
taken from its tag, in a process of its own on a backup this CLI made: ``faden restore --verify-only`` with
the recovery key left on the server, then that release's ``restore_env``. None of them knows the key record.
The databases' part of a restore (``pg_dump`` archives, the swap) is unchanged and is checked on the lab
server (gate G2).

After going back, the older faden leaves this release's key record beside the ``.env`` it put back: stale, and
this CLI writes it again from that ``.env`` once the keys open the data, when the install is upgraded forward.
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
from env_keys import DATA_KEY_LINES

from faden_cli.core import backup, backup_key, env_gen, key_check, key_record
from faden_cli.core.compose import ComposeContext

REPO = Path(__file__).resolve().parents[2]
REAL_RUN = subprocess.run  # before conftest's guard wraps it for each test
#: The release before this one first. 0.7.2 has no release marker of its own restore (0.7.3 added it).
RELEASES = ["0.7.4.1", "0.7.4", "0.7.3", "0.7.2"]


def _cli_of(release: str, tmp_path: Path) -> Path | None:
    """The CLI package of *release*, from its tag, in a folder of its own; ``None`` without git or the tag."""
    git = shutil.which("git")
    if git is None:
        return None
    # The package, and the PII catalogue it reads from the checkout when it carries no bundle.
    paths = ["cli/src/faden_cli", "pii/faden_pii/pii-catalog.json"]
    archive = REAL_RUN([git, "-C", str(REPO), "archive", f"v{release}", *paths], capture_output=True,
                       check=False)
    if archive.returncode != 0:
        return None
    target = tmp_path / f"faden-{release}"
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

assert faden_cli.__version__ == sys.argv[4], faden_cli.__file__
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


@pytest.fixture(params=RELEASES)
def older(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[str, Path]:
    """An older release and its CLI's package."""
    found = _cli_of(request.param, tmp_path)
    if found is None:
        pytest.skip(f"needs git and the v{request.param} tag")
    return request.param, found


def _made_by_this_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: str) -> tuple[Path, Path, bytes]:
    """An install of *release* upgraded by this CLI: its backup key, its record, its encrypted upgrade backup."""
    install = tmp_path / "fadenstack"
    install.mkdir()
    env = install / ".env"
    env.write_text(f"VERSION={release}\n{DATA_KEY_LINES}", encoding="utf-8")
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
    env_gen.set_env_values(env, {"VERSION": "0.7.5"})
    return install, result.backup_dir, backed_up


def test_an_older_faden_opens_checks_and_restores_this_releases_encrypted_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, older: tuple[str, Path],
) -> None:
    release, cli = older
    install, folder, backed_up = _made_by_this_release(tmp_path, monkeypatch, release)
    config = tmp_path / "faden.yaml"
    config.write_text(f"version: 1\ninstall_dir: {install.as_posix()}\ncompose_file: docker-compose.yaml\n",
                      encoding="utf-8")

    proc = REAL_RUN(
        [sys.executable, "-c", _SCRIPT, str(cli), str(folder), str(install), release],
        capture_output=True, text=True, check=False, env={**_environ(), "FADEN_CONFIG": str(config)},
    )

    assert proc.returncode == 0, proc.stderr
    answer = json.loads(proc.stdout.strip().splitlines()[-1])
    assert str(cli) in answer["file"], f"the {release} code ran, not this CLI's"
    output = " ".join(answer["output"].split())
    assert answer["exit"] == 0, output
    assert "Using the recovery key still on this server" in output and "Checksums OK." in output
    assert f"release {release}" in output
    assert answer["restored"] is True
    assert (install / ".env").read_bytes() == backed_up, "the backup's .env is back"

    # The older faden left this release's record: stale now, and written again once the keys open the data.
    assert key_record.state(install / ".env") == "stale"
    env_gen.set_env_values(install / ".env", {"FADEN_LOG_MAX_SIZE": "50m"})  # a write that keeps the keys
    key_check.check_and_record(install / ".env", [])  # conftest: the keys open the data
    assert key_record.state(install / ".env") == "fresh"


def _environ() -> dict[str, str]:
    import os  # noqa: PLC0415

    keep = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")
    return {name: os.environ[name] for name in keep if name in os.environ} | {"PYTHONIOENCODING": "utf-8"}


# ── After going back: which older commands work, and the way out ──
#
# A restore never unpacks files, so the release marker (.faden-release) still says what the upgrade unpacked,
# this release. 0.7.2's restore leaves it so; 0.7.2's `upgrade` and `deploy` read it and refuse the install as
# newer than themselves, while its `up`, `status`, `backup` and `restore` never read it. This faden's restore
# writes the backup's release into the marker (so do the restores of 0.7.3, 0.7.4 and 0.7.4.1), and a marker
# written by hand works the same.

_COMMANDS = r"""
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import faden_cli
from click.testing import CliRunner
from faden_cli.commands import deploy, up, upgrade
from faden_cli.core import backup, provenance_keys

assert faden_cli.__version__ == sys.argv[3], faden_cli.__file__
install = Path(sys.argv[2])
answers = {}
result = CliRunner().invoke(upgrade.upgrade_cmd, ["--dry-run", "-y"])
answers["upgrade"] = [result.exit_code, result.output]

def past_the_release_check(*_a, **_k):
    raise SystemExit(42)  # deploy's next step after its release check: nothing of the install is touched

deploy.unpack = past_the_release_check
result = CliRunner().invoke(deploy.deploy_cmd, [str(install), "--skip-doctor", "-y"])
answers["deploy"] = [result.exit_code, result.output + " EXC=" + repr(result.exception)]

up.compose_up = lambda *a, **k: 0
up.report_inactive_modules = lambda ctx: None
provenance_keys.ensure_step = lambda *a, **k: None
backup.keep_company_files = lambda *a, **k: None
result = CliRunner().invoke(up.up_cmd, [])
answers["up"] = [result.exit_code, result.output]
print(json.dumps(answers))
"""


def _gone_back(tmp_path: Path, release: str, marker: str) -> tuple[Path, Path]:
    """An install just restored to *release* on the deployment files this one unpacked, with *marker* as its marker."""
    install = tmp_path / "fadenstack"
    install.mkdir()
    (install / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (install / ".env").write_text(f"VERSION={release}\n{DATA_KEY_LINES}", encoding="utf-8")
    (install / ".faden-release").write_text(marker, encoding="utf-8")
    config = tmp_path / "faden.yaml"
    config.write_text(f"version: 1\ninstall_dir: {install.as_posix()}\ncompose_file: docker-compose.yaml\n"
                      "update_check: false\n", encoding="utf-8")
    return install, config


def _run(cli: Path, release: str, install: Path, config: Path) -> dict[str, tuple[int, str]]:
    proc = REAL_RUN(
        [sys.executable, "-c", _COMMANDS, str(cli), str(install), release],
        capture_output=True, text=True, check=False,
        env={**_environ(), "FADEN_CONFIG": str(config), "FADEN_NO_UPDATE_CHECK": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    answers = json.loads(proc.stdout.strip().splitlines()[-1])
    return {name: (code, " ".join(text.split())) for name, (code, text) in answers.items()}


def test_after_the_072_restore_its_upgrade_and_deploy_refuse_and_up_works(tmp_path: Path) -> None:
    from faden_cli.core import bundle  # noqa: PLC0415

    cli = _cli_of("0.7.2", tmp_path)
    if cli is None:
        pytest.skip("needs git and the v0.7.2 tag")
    install, config = _gone_back(tmp_path, "0.7.2",
                                 '{"version": "0.7.5", "unpacked_at": "2027-01-29T12:00:00+00:00"}\n')
    assert bundle.installed_release(install) == "0.7.5", "what this release's upgrade left, and 0.7.2's restore kept"

    answers = _run(cli, "0.7.2", install, config)

    code, text = answers["upgrade"]
    assert code == 1 and "This CLI (0.7.2) is older than the install (0.7.5)" in text
    code, text = answers["deploy"]
    assert code == 1 and "runs release 0.7.5; this CLI is 0.7.2" in text and "run: faden upgrade" in text
    assert answers["up"][0] == 0, answers["up"][1]


@pytest.mark.parametrize("how", ["this faden's restore", "by hand"])
def test_with_the_marker_naming_the_older_release_its_upgrade_and_deploy_work(
    tmp_path: Path, older: tuple[str, Path], how: str,
) -> None:
    from faden_cli.core import bundle  # noqa: PLC0415

    release, cli = older
    install, config = _gone_back(tmp_path, release, '{"version": "0.7.5"}\n')
    if how == "by hand":
        (install / bundle.MARKER).write_text(f'{{"version": "{release}"}}\n', encoding="utf-8")
    else:
        bundle.mark_release(install, release)  # what this faden's restore writes for its backup

    answers = _run(cli, release, install, config)

    code, text = answers["upgrade"]
    assert code == 0 and f"Release: {release} -> {release} (pull published images)" in text, text
    code, text = answers["deploy"]
    assert code == 42, f"deploy stopped before its release check passed: {text}"
    assert answers["up"][0] == 0, answers["up"][1]
