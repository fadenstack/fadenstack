"""Files that hold keys, and the upgrade's backup, are on disk before anything relies on them.

A rename is atomic but not durable: after a power loss a filesystem such as XFS can show the renamed ``.env``
with no content, and every key of the install is gone. So the files that hold keys (``.env``, the key record,
the backup key and the recovery key left on the server) are written staged, flushed and fsynced, then renamed,
and on POSIX their folder is fsynced. A backup is fsynced, every file and folder of it, before it is reported
made: the upgrade's backup is its way back, and the upgrade replaces files and images right after it. A
restore fsyncs the restored ``.env`` and key record before it drops the databases it replaced.

The fsyncs are recorded through a stand-in for ``os`` in ``private_files``; POSIX is simulated where the tests
run on Windows (a folder cannot be opened there to fsync it, so the code skips it on Windows).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from faden_cli.core import backup, backup_key, env_gen, key_record, private_files
from faden_cli.core.compose import ComposeContext

from env_keys import DATA_KEY_LINES

_DIR_FD = -4242


class _Os:
    """``os`` as ``private_files`` sees it: fsyncs recorded (never run), folders opened as a token."""

    def __init__(self, log: list[tuple[str, str]]) -> None:
        self._log = log
        self._names: dict[int, str] = {}
        self._dir = ""

    def __getattr__(self, name: str) -> Any:
        return getattr(os, name)

    def open(self, path: str, flags: int, mode: int = 0o777) -> int:
        if Path(path).is_dir():
            self._dir = Path(path).name
            return _DIR_FD
        fd = os.open(path, flags, mode)
        self._names[fd] = Path(path).name
        return fd

    def fsync(self, fd: int) -> None:
        self._log.append(("fsync-dir", self._dir) if fd == _DIR_FD else ("fsync", self._names.get(fd, "?")))

    def close(self, fd: int) -> None:
        if fd != _DIR_FD:
            os.close(fd)

    def fchmod(self, fd: int, mode: int) -> None:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """What happened, in order: ``fsync`` of a file, ``replace`` of a staged file, ``fsync-dir`` of a folder."""
    events: list[tuple[str, str]] = []
    monkeypatch.setattr(private_files, "os", _Os(events))
    monkeypatch.setattr(private_files, "_posix", lambda: True)
    real_replace = Path.replace

    def replace(self: Path, target: Path) -> Path:
        events.append(("replace", self.name))
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    return events


def _durable(log: list[tuple[str, str]], name: str, folder: str) -> bool:
    """Whether *name* was fsynced staged, then renamed into place, then its folder fsynced, in that order."""
    staged = f"{name}.writing"
    try:
        synced = log.index(("fsync", staged))
        renamed = log.index(("replace", staged))
        folder_synced = log.index(("fsync-dir", folder), renamed)
    except ValueError:
        return False
    return synced < renamed < folder_synced


def test_a_key_file_is_fsynced_before_its_rename_and_its_folder_after(
    tmp_path: Path, log: list[tuple[str, str]],
) -> None:
    private_files.write_durable(tmp_path / ".env", b"A=1\n")

    assert log == [("fsync", ".env.writing"), ("replace", ".env.writing"), ("fsync-dir", tmp_path.name)]
    assert (tmp_path / ".env").read_bytes() == b"A=1\n"


def test_on_windows_the_folder_is_not_opened(tmp_path: Path, log: list[tuple[str, str]],
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(private_files, "_posix", lambda: False)
    private_files.write_durable(tmp_path / ".env", b"A=1\n")
    assert log == [("fsync", ".env.writing"), ("replace", ".env.writing")]


@pytest.mark.parametrize(
    ("write", "names"),
    [
        (lambda d: env_gen.set_env_values(d / ".env", {"A": "2"}), [".env"]),
        (lambda d: env_gen.write_env_file(d / ".env", {"A": "2"}), [".env"]),
        (lambda d: key_record.save_from_env(d / ".env"), [key_record.FILE]),
        (lambda d: backup_key.create(d, unattended=True), [backup_key.PENDING_FILE, backup_key.PUBLIC_FILE]),
    ],
    ids=["set_env_values", "write_env_file", "key_record", "backup_key"],
)
def test_every_file_holding_a_key_is_written_durably(
    tmp_path: Path, log: list[tuple[str, str]], write: Any, names: list[str],
) -> None:
    (tmp_path / ".env").write_text("A=1\n", encoding="utf-8")
    write(tmp_path)
    for name in names:
        assert _durable(log, name, tmp_path.name), (name, log)


def test_a_restore_writes_env_and_its_record_durably(tmp_path: Path, log: list[tuple[str, str]]) -> None:
    folder = tmp_path / "backup"
    folder.mkdir()
    (folder / ".env.bak").write_text("A=backup\n", encoding="utf-8")
    (folder / key_record.FILE).write_text('{"format": 1}\n', encoding="utf-8")
    install = tmp_path / "install"
    install.mkdir()
    (install / ".env").write_text("A=live\n", encoding="utf-8")

    backup.restore_env(folder, install / ".env", key_record_file=key_record.FILE)

    assert _durable(log, ".env", "install") and _durable(log, key_record.FILE, "install")


def test_sync_tree_fsyncs_every_file_then_each_folder_from_the_deepest(
    tmp_path: Path, log: list[tuple[str, str]],
) -> None:
    root = tmp_path / "20261201T120000Z"
    (root / "tls-material" / "tls").mkdir(parents=True)
    for rel in ("a.dump", ".env.bak", "tls-material/tls/edge.crt"):
        (root / rel).write_bytes(b"x")

    private_files.sync_tree(root)

    assert {name for what, name in log if what == "fsync"} == {"a.dump", ".env.bak", "edge.crt"}
    assert [name for what, name in log if what == "fsync-dir"] == [
        "tls", "tls-material", "20261201T120000Z", tmp_path.name,
    ]


# ── The backup, on disk before it is reported made ────────────────


@pytest.fixture
def no_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    def dumps(folder: Path, **_: Any) -> dict[str, str]:
        (folder / "faden_backend.dump").write_bytes(b"PGDMP")
        return {"faden_backend": "faden_backend.dump"}

    monkeypatch.setattr(backup, "compose_up", lambda *a, **k: 0)
    monkeypatch.setattr(backup, "dump_databases", dumps)
    monkeypatch.setattr(backup, "snapshot_volumes", lambda folder, **_: [])
    monkeypatch.setattr(backup, "get_migration_heads", lambda ctx: {})


def test_a_backup_is_fsynced_whole_after_encryption_and_before_rotation(
    tmp_path: Path, log: list[tuple[str, str]], no_docker: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    install = tmp_path / "fadenstack"
    install.mkdir()
    (install / ".env").write_text("VERSION=0.7.2\nFADEN_BACKEND_SETTINGS_MASTER_KEY=m\n", encoding="utf-8")
    key_record.save_from_env(install / ".env")
    backup_key.create(install, unattended=True)
    log.clear()
    real_rotate = backup.rotate_backups
    monkeypatch.setattr(backup, "rotate_backups", lambda *a, **k: log.append(("rotate", "")) or real_rotate(*a, **k))

    result = backup.create_backup(ComposeContext(env_file=install / ".env", project_dir=install),
                                  output_dir=install / "backups", kind="upgrade")

    assert result.ok and result.encrypted_to
    files = {p.name for p in result.backup_dir.rglob("*") if p.is_file()}
    assert {"faden_backend.dump.fenc", ".env.bak.fenc", f"{key_record.FILE}.fenc", "manifest.json.fenc",
            "backup.json"} <= files
    synced = {name for what, name in log if what == "fsync"}
    assert files <= synced, files - synced
    rotate = log.index(("rotate", ""))
    assert log.index(("fsync-dir", result.backup_dir.name)) < rotate
    assert log.index(("fsync-dir", "backups")) < rotate, "the folder that holds it too"


def test_the_upgrades_backup_is_on_disk_before_any_file_or_image_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_docker: None,
) -> None:
    from click.testing import CliRunner  # noqa: PLC0415

    from faden_cli.commands import deploy, up  # noqa: PLC0415
    from faden_cli.commands import upgrade as upgrade_module  # noqa: PLC0415
    from faden_cli.core import bootstrap, bundle, clickhouse, compose  # noqa: PLC0415

    shared = tmp_path / "shared"
    (shared / "rabbitmq").mkdir(parents=True)
    (shared / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (shared / ".env").write_text("VERSION=0.7.1\n" + DATA_KEY_LINES, encoding="utf-8")
    (shared / bundle.MARKER).write_text('{"version": "0.7.1"}\n', encoding="utf-8")
    config = tmp_path / "faden.yaml"
    config.write_text(f"version: 1\ninstall_dir: {shared.as_posix()}\ncompose_file: docker-compose.yaml\n",
                      encoding="utf-8")
    monkeypatch.setenv("FADEN_CONFIG", str(config))
    order: list[str] = []
    real_sync = private_files.sync_tree
    monkeypatch.setattr(private_files, "sync_tree", lambda root: order.append("backup on disk") or real_sync(root))
    monkeypatch.setattr(upgrade_module, "unpack", lambda d: order.append("files replaced") or [])
    monkeypatch.setattr(compose, "pull", lambda ctx: order.append("images pulled") or 0)
    monkeypatch.setattr(upgrade_module, "accept_preview", lambda *a, **k: None)
    monkeypatch.setattr(upgrade_module, "_required_first", lambda release: None)
    monkeypatch.setattr(compose, "has_nvidia_gpu", lambda: False)
    monkeypatch.setattr(compose, "foreign_containers", lambda ctx: [])
    monkeypatch.setattr(compose, "service_names", lambda ctx: [])
    monkeypatch.setattr(upgrade_module, "compose_up", lambda *a, **k: 0)
    monkeypatch.setattr(clickhouse, "drop_stale_logs", lambda ctx: [])
    monkeypatch.setattr(bootstrap, "wait_for_backend", lambda *a, **k: True)
    monkeypatch.setattr(deploy, "_sync_postgres_password", lambda *a, **k: None)
    monkeypatch.setattr(deploy, "retire_fixed_logins", lambda *a, **k: [])
    monkeypatch.setattr(up, "_not_healthy", lambda ctx: [])
    monkeypatch.setattr(backup.subprocess, "run", lambda cmd, **_: subprocess.CompletedProcess(cmd, 1, b"", b""))

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    assert result.exit_code == 0, result.output
    assert order[:3] == ["backup on disk", "files replaced", "images pulled"], order


def test_a_failed_fsync_leaves_the_old_env_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A full disk shows at the flush: the staged file goes, ``.env`` stays as it was."""
    env_path = tmp_path / ".env"
    env_path.write_text("A=1\n", encoding="utf-8")

    def full(_fd: int) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(private_files, "os", SimpleNamespace(**{**vars(os), "fsync": full}))
    with pytest.raises(OSError, match="No space"):
        env_gen.set_env_values(env_path, {"A": "2"})
    assert env_path.read_text(encoding="utf-8") == "A=1\n"
    assert not (tmp_path / ".env.writing").exists()


# ── Certificate material, the release marker, and what else an install needs ──


@pytest.fixture
def modes(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The mode each ``write_durable`` call asked for, by file name (what the file gets on POSIX)."""
    asked: dict[str, int] = {}
    real = private_files.write_durable

    def spy(path: Path, data: bytes, *, mode: int = private_files.PRIVATE_FILE) -> Path:
        asked[Path(path).name] = mode
        return real(path, data, mode=mode)

    monkeypatch.setattr(private_files, "write_durable", spy)
    return asked


def test_the_ca_and_the_served_certificate_are_written_durably_with_their_modes(
    tmp_path: Path, log: list[tuple[str, str]], modes: dict[str, int],
) -> None:
    from faden_cli.core import tls  # noqa: PLC0415

    tls.ensure_ca(tmp_path)
    tls.generate(tmp_path)

    assert _durable(log, tls.CA_KEY_FILE, tls.CA_DIR) and _durable(log, tls.CA_CERT_FILE, tls.CA_DIR)
    assert _durable(log, tls.KEY_FILE, tls.TLS_DIR) and _durable(log, tls.CERT_FILE, tls.TLS_DIR)
    assert modes[tls.CA_KEY_FILE] == 0o600 and modes[tls.KEY_FILE] == 0o600, "keys owner-only"
    assert modes[tls.CERT_FILE] == 0o644, "certificates readable, as before"
    if os.name != "nt":
        assert (tmp_path / tls.CA_DIR / tls.CA_KEY_FILE).stat().st_mode & 0o777 == 0o600
        assert (tmp_path / tls.TLS_DIR / tls.CERT_FILE).stat().st_mode & 0o777 == 0o644


def test_a_restore_writes_the_certificate_material_durably_with_its_modes(
    tmp_path: Path, log: list[tuple[str, str]], modes: dict[str, int],
) -> None:
    folder = tmp_path / "backup"
    for rel in ("tls/edge.crt", "tls-ca/ca.key"):
        (folder / "tls-material" / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / "tls-material" / rel).write_bytes(b"PEM")
    install = tmp_path / "install"
    install.mkdir()

    assert backup.restore_tls(folder, install, ["tls/edge.crt", "tls-ca/ca.key"]) == ["tls/edge.crt", "tls-ca/ca.key"]

    assert _durable(log, "edge.crt", "tls") and _durable(log, "ca.key", "tls-ca")
    assert modes == {"edge.crt": 0o644, "ca.key": 0o600}


def test_what_a_restore_keeps_is_on_disk_before_the_backups_files_go_in(
    tmp_path: Path, log: list[tuple[str, str]],
) -> None:
    install = tmp_path / "install"
    install.mkdir()
    (install / ".env").write_text("A=live\n", encoding="utf-8")
    key_record.save_from_env(install / ".env")
    ctx = ComposeContext(env_file=install / ".env", project_dir=install)
    log.clear()

    backup.keep_before_restore(ctx, {"env_snapshot": ".env.bak"}, tmp_path / "kept", db_only=False, skip_env=False,
                               volumes=[])

    assert ("fsync", ".env.before") in log and ("fsync", f"{key_record.FILE}.before") in log
    assert ("fsync-dir", "kept") in log


def test_the_release_marker_is_durable_and_written_after_the_files_it_names(
    tmp_path: Path, log: list[tuple[str, str]], modes: dict[str, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_cli.core import bundle  # noqa: PLC0415

    shipped = tmp_path / "bundle"
    (shipped / "loki").mkdir(parents=True)
    (shipped / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (shipped / "loki" / "local-config.yaml").write_text("x: 1\n", encoding="utf-8")
    monkeypatch.setattr(bundle, "bundled_files", lambda: shipped)
    install = tmp_path / "install"

    written = bundle.unpack(install)

    assert {"docker-compose.yaml", "loki/local-config.yaml"} <= set(written)
    marker = log.index(("fsync", f"{bundle.MARKER}.writing"))
    assert log.index(("fsync", "docker-compose.yaml")) < marker, "the files on disk before the marker"
    assert log.index(("fsync", "local-config.yaml")) < marker
    assert log.index(("fsync-dir", "loki")) < marker
    assert _durable(log, bundle.MARKER, "install") and modes[bundle.MARKER] == 0o644
    log.clear()
    bundle.mark_release(install, "0.7.2")
    assert _durable(log, bundle.MARKER, "install")
    assert bundle.installed_release(install) == "0.7.2"


def test_rabbitmqs_users_are_written_in_place_then_synced(tmp_path: Path, log: list[tuple[str, str]]) -> None:
    from faden_cli.core import rmq  # noqa: PLC0415

    rmq.write_definitions(tmp_path, admin_user="admin", admin_pass="a", backend_pass="b", api_pass="c",
                          pii_pass=None)

    assert ("fsync", "definitions.json") in log and ("fsync", "10-faden.conf") in log
    assert ("fsync-dir", "rabbitmq") in log
    assert not any(what == "replace" for what, _ in log), "in place: compose mounts the files one by one"


@pytest.mark.parametrize("which", ["bootstrap credentials", "faden.yaml", "nightly backup units"])
def test_the_other_files_an_install_needs_are_written_durably(
    tmp_path: Path, log: list[tuple[str, str]], modes: dict[str, int], monkeypatch: pytest.MonkeyPatch,
    which: str,
) -> None:
    if which == "bootstrap credentials":
        from faden_cli.core import bootstrap  # noqa: PLC0415

        monkeypatch.setattr(bootstrap, "write_durable", private_files.write_durable)  # the spy, as imported there
        bootstrap.save_credentials_file({"email": "a@example.com", "password": "pw"}, tmp_path)
        assert _durable(log, ".bootstrap-credentials", tmp_path.name)
        assert modes[".bootstrap-credentials"] == 0o600
    elif which == "faden.yaml":
        from faden_cli.core import settings  # noqa: PLC0415

        config = tmp_path / "faden.yaml"
        monkeypatch.setenv("FADEN_CONFIG", str(config))
        settings.save_config(settings.FadenConfig())
        assert _durable(log, "faden.yaml", tmp_path.name) and modes["faden.yaml"] == settings.CONFIG_MODE
        if os.name != "nt":
            config.chmod(0o600)
            settings.save_config(settings.FadenConfig())
            assert modes["faden.yaml"] == 0o600, "a faden.yaml that exists keeps its mode"
    else:
        from faden_cli.core import schedule  # noqa: PLC0415

        units = tmp_path / "units"
        monkeypatch.setattr(schedule, "_systemd_user", lambda: True)
        monkeypatch.setattr(schedule, "_unit_dir", lambda: units)
        monkeypatch.setattr(schedule, "remove_job", lambda unit: False)
        monkeypatch.setattr(schedule, "_linger", lambda: True)
        monkeypatch.setattr(schedule, "_run", lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, "", ""))
        job = schedule.Job(unit="faden-backup", description="x", args=("backup", "-y"), hour=3, minute=0,
                           log=tmp_path / "backup.log")
        schedule.install_job(job)
        names = [p.name for p in units.iterdir()]
        assert names and all(_durable(log, name, "units") for name in names), log
        assert all(modes[name] == schedule.UNIT_MODE for name in names)


def test_a_restores_go_back_puts_certificates_and_rabbitmqs_users_back_durably(
    tmp_path: Path, log: list[tuple[str, str]], modes: dict[str, int],
) -> None:
    install = tmp_path / "install"
    for folder in ("rabbitmq", "tls", "tls-ca"):
        (install / folder).mkdir(parents=True)
    kept = backup.Kept(
        work_dir=tmp_path / "kept", install_dir=install,
        rabbitmq_path=install / backup.RABBITMQ_DEFINITIONS, rabbitmq=b"{}", rabbitmq_mode=0o644,
        tls={"tls-ca/ca.key": b"KEY", "tls/edge.crt": b"CRT"},
    )

    assert backup.put_back(kept, ComposeContext(project_dir=install)) == []

    assert _durable(log, "ca.key", "tls-ca") and _durable(log, "edge.crt", "tls")
    assert modes == {"ca.key": 0o600, "edge.crt": 0o644}
    assert ("fsync", "definitions.json") in log and ("fsync-dir", "rabbitmq") in log
