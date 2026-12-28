"""A restore reads the backup's ``.env.bak`` and key record once: it checks and puts in those bytes.

``read_env_snapshot`` reads them before anything stops and checks those bytes against the manifest's
checksums. A file that differs from its checksum stops the restore while nothing has changed, and a file
replaced later is not what goes in (ASVS 5.0 V15.4.2). The database steps are faked, as in
test_restore_rabbitmq.py.
"""

from __future__ import annotations

import errno
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli.commands import restore
from faden_cli.core import (
    backend_tool,
    backup,
    env_gen,
    key_record,
    provenance_keys,
    restore_swap,
    secret_files,
)
from faden_cli.core.backup import EnvSnapshot, Kept, Prepared

TAKEN = b"RABBITMQ_ADMIN_USER=admin\nRABBITMQ_API_PASS=checked-api\nFADEN_SOME_KEY=checked\n"
SWAPPED = b"RABBITMQ_ADMIN_USER=admin\nRABBITMQ_API_PASS=swapped-api\nFADEN_SOME_KEY=swapped\n"
LIVE = b"RABBITMQ_ADMIN_USER=admin\nRABBITMQ_API_PASS=live-api\n"
RECORD = b'{"checked": true}\n'
OTHER_RECORD = b'{"checked": false}\n'


def _checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manifest(**more: str) -> dict[str, str]:
    return {"env_snapshot": ".env.bak", "env_sha256": _checksum(TAKEN), **more}


# ── read_env_snapshot ──


def test_the_snapshot_is_read_as_its_checksum_says(tmp_path: Path) -> None:
    (tmp_path / ".env.bak").write_bytes(TAKEN)

    assert backup.read_env_snapshot(tmp_path, _manifest()) == EnvSnapshot(TAKEN, None)


def test_the_key_record_is_read_with_it_as_its_checksum_says(tmp_path: Path) -> None:
    (tmp_path / ".env.bak").write_bytes(TAKEN)
    (tmp_path / key_record.FILE).write_bytes(RECORD)

    taken = backup.read_env_snapshot(
        tmp_path, _manifest(key_record=key_record.FILE, key_record_sha256=_checksum(RECORD)),
    )

    assert taken == EnvSnapshot(TAKEN, RECORD)


def test_a_snapshot_that_differs_from_its_checksum_is_refused(tmp_path: Path) -> None:
    (tmp_path / ".env.bak").write_bytes(SWAPPED)

    with pytest.raises(backup.SnapshotChangedError):
        backup.read_env_snapshot(tmp_path, _manifest())


def test_a_key_record_that_differs_from_its_checksum_is_refused(tmp_path: Path) -> None:
    (tmp_path / ".env.bak").write_bytes(TAKEN)
    (tmp_path / key_record.FILE).write_bytes(OTHER_RECORD)

    with pytest.raises(backup.SnapshotChangedError):
        backup.read_env_snapshot(
            tmp_path, _manifest(key_record=key_record.FILE, key_record_sha256=_checksum(RECORD)),
        )


@pytest.mark.parametrize("name", ["../key-record.json", "sub/key-record.json", ""])
def test_a_key_record_that_is_not_a_file_of_the_backup_is_not_read(tmp_path: Path, name: str) -> None:
    (tmp_path / ".env.bak").write_bytes(TAKEN)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "key-record.json").write_bytes(RECORD)
    (tmp_path.parent / "key-record.json").write_bytes(RECORD)

    assert backup.read_env_snapshot(tmp_path, _manifest(key_record=name)) == EnvSnapshot(TAKEN, None)


def test_a_manifest_from_before_the_checksums_takes_the_files_as_they_are(tmp_path: Path) -> None:
    (tmp_path / ".env.bak").write_bytes(TAKEN)
    (tmp_path / key_record.FILE).write_bytes(RECORD)

    taken = backup.read_env_snapshot(tmp_path, {"env_snapshot": ".env.bak", "key_record": key_record.FILE})

    assert taken == EnvSnapshot(TAKEN, RECORD)


@pytest.mark.parametrize("manifest", [{}, {"env_snapshot": ""}])
def test_without_a_snapshot_in_the_manifest_nothing_is_read(tmp_path: Path, manifest: dict) -> None:
    (tmp_path / ".env.bak").write_bytes(TAKEN)

    assert backup.read_env_snapshot(tmp_path, manifest) is None


def test_a_missing_snapshot_reads_as_none(tmp_path: Path) -> None:
    assert backup.read_env_snapshot(tmp_path, {"env_snapshot": ".env.bak"}) is None


def test_a_missing_snapshot_that_has_a_checksum_is_refused(tmp_path: Path) -> None:
    with pytest.raises(backup.SnapshotChangedError):
        backup.read_env_snapshot(tmp_path, _manifest())


def test_a_missing_key_record_that_has_a_checksum_is_refused(tmp_path: Path) -> None:
    (tmp_path / ".env.bak").write_bytes(TAKEN)

    with pytest.raises(backup.SnapshotChangedError):
        backup.read_env_snapshot(
            tmp_path, _manifest(key_record=key_record.FILE, key_record_sha256=_checksum(RECORD)),
        )


def test_a_missing_key_record_without_a_checksum_reads_as_none(tmp_path: Path) -> None:
    (tmp_path / ".env.bak").write_bytes(TAKEN)

    taken = backup.read_env_snapshot(tmp_path, _manifest(key_record=key_record.FILE))

    assert taken == EnvSnapshot(TAKEN, None)


def test_a_snapshot_that_cannot_be_read_raises(tmp_path: Path) -> None:
    (tmp_path / ".env.bak").mkdir()

    with pytest.raises(OSError):
        backup.read_env_snapshot(tmp_path, {"env_snapshot": ".env.bak"})


# ── restore_env with what was read ──


def test_restore_env_puts_in_what_was_read_and_not_the_files(tmp_path: Path) -> None:
    folder = tmp_path / "backup"
    folder.mkdir()
    (folder / ".env.bak").write_bytes(SWAPPED)
    (folder / key_record.FILE).write_bytes(OTHER_RECORD)
    env_path = tmp_path / "install" / ".env"
    env_path.parent.mkdir()
    env_path.write_bytes(LIVE)

    taken = EnvSnapshot(TAKEN, RECORD)

    assert backup.restore_env(folder, env_path, key_record_file=key_record.FILE, taken=taken)

    assert env_path.read_bytes() == TAKEN
    assert key_record.path_for(env_path).read_bytes() == RECORD


def test_restore_env_without_a_record_read_leaves_none(tmp_path: Path) -> None:
    folder = tmp_path / "backup"
    folder.mkdir()
    (folder / key_record.FILE).write_bytes(OTHER_RECORD)
    env_path = tmp_path / "install" / ".env"
    env_path.parent.mkdir()
    key_record.path_for(env_path).write_bytes(OTHER_RECORD)

    assert backup.restore_env(folder, env_path, key_record_file=key_record.FILE, taken=EnvSnapshot(TAKEN))

    assert env_path.read_bytes() == TAKEN
    assert not key_record.path_for(env_path).exists()


def test_restore_env_renews_a_gate_token_in_what_was_read(tmp_path: Path) -> None:
    """The new gate token goes into the bytes the restore checked, not into a .env.bak replaced since."""
    folder = tmp_path / "backup"
    folder.mkdir()
    (folder / ".env.bak").write_bytes(SWAPPED + b"FADEN_LOKI_TOKEN=swapped\n")
    env_path = tmp_path / "install" / ".env"
    env_path.parent.mkdir()
    env_path.write_bytes(LIVE)

    assert backup.restore_env(folder, env_path, taken=EnvSnapshot(TAKEN + b"FADEN_LOKI_TOKEN=short\n"))

    written = env_path.read_bytes()
    assert written.startswith(TAKEN), "every other line as it was read"
    assert len(written.splitlines()) == len(TAKEN.splitlines()) + 1
    token = env_gen.read_env_file(env_path)["FADEN_LOKI_TOKEN"]
    assert token not in {"short", "swapped"}
    assert env_gen.usable_gate_token(token)

# ── faden restore ──


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """An install whose backup holds TAKEN; what the restore puts in and checks, in the state returned."""
    root = tmp_path / "install"
    root.mkdir()
    (root / ".env").write_bytes(LIVE)
    source = tmp_path / "backup"
    source.mkdir()
    (source / ".env.bak").write_bytes(TAKEN)
    (source / key_record.FILE).write_bytes(RECORD)
    ctx = SimpleNamespace(project_dir=root, env_file=root / ".env")
    manifest = {
        "databases": {"faden_backend": {}}, "volumes": [],
        **_manifest(key_record=key_record.FILE, key_record_sha256=_checksum(RECORD)),
    }
    state = SimpleNamespace(root=root, source=source, manifest=manifest, put_in=[], taking=[], started=[],
                            after_check=None, during_prepare=None)

    def fake_restore_env(_backup: Path, env_path: Path, *, taken: EnvSnapshot, **_: object) -> bool:
        state.put_in.append(taken)
        env_path.write_bytes(taken.env)
        return True

    def verify(_path: Path, _manifest: dict) -> list[str]:
        if state.after_check is not None:
            state.after_check()
        return []

    def prepare(*_a: object, **_k: object) -> Prepared:
        if state.during_prepare is not None:
            state.during_prepare()
        return Prepared(["faden_backend"], {"faden_backend": 1}, [], [])

    def up(_ctx: object, *, services: list[str] | None = None, **_: object) -> int:
        state.started.append(services)
        return 0

    def check(_install: Path, _env_path: Path, *, taking: dict[str, str]) -> None:
        state.taking.append(taking)

    swapped = [restore_swap.Swapped("faden_backend", True)]
    monkeypatch.setattr(restore, "load_config", lambda: SimpleNamespace(profiles=[]))
    monkeypatch.setattr(restore, "build_context_from_config", lambda cfg: ctx)
    monkeypatch.setattr(restore, "read_manifest", lambda path: manifest)
    monkeypatch.setattr(restore, "verify_backup", verify)
    monkeypatch.setattr(restore, "service_names", lambda ctx: ["nginx", "postgres", "rabbitmq", "backend"])
    monkeypatch.setattr(restore, "compose_stop", lambda *a, **k: 0)
    monkeypatch.setattr(restore, "compose_restart", lambda *a, **k: 0)
    monkeypatch.setattr(restore, "compose_up", up)
    monkeypatch.setattr(restore, "compose_ps", lambda ctx: [])
    monkeypatch.setattr(restore, "prepare_restore", prepare)
    monkeypatch.setattr(restore_swap, "swap_in", lambda *a, **k: swapped)
    monkeypatch.setattr(restore_swap, "swap_back", lambda *a, **k: [])
    monkeypatch.setattr(restore_swap, "drop_old", lambda *a, **k: [])
    monkeypatch.setattr(
        restore, "keep_before_restore",
        lambda *a, **k: Kept(work_dir=tmp_path / "kept", env_path=root / ".env", env=LIVE),
    )
    monkeypatch.setattr(restore, "restore_env", fake_restore_env)
    monkeypatch.setattr(restore, "_regenerate_rmq_definitions", lambda *a, **k: None, raising=False)
    monkeypatch.setattr(restore, "_sync_postgres_password", lambda *a, **k: None)
    monkeypatch.setattr(secret_files, "check", check)
    monkeypatch.setattr(env_gen, "fill_required_env", lambda *a, **k: [])
    monkeypatch.setattr(env_gen, "lost_data_keys", lambda *a, **k: [])  # its own test below
    monkeypatch.setattr(provenance_keys, "ensure_step", lambda *a, **k: None)
    monkeypatch.setattr(backend_tool, "record_event", lambda *a, **k: True)
    return state


def _run(install: SimpleNamespace, *more: str) -> Any:
    return CliRunner().invoke(restore.restore_cmd, [str(install.source), "-y", *more])


def test_files_replaced_after_the_read_are_not_what_goes_in(install: SimpleNamespace) -> None:
    """Replaced while the databases are restored beside the live ones: what goes in is what was checked."""

    def replace() -> None:
        (install.source / ".env.bak").write_bytes(SWAPPED)
        (install.source / key_record.FILE).write_bytes(OTHER_RECORD)

    install.during_prepare = replace

    result = _run(install)

    assert result.exit_code == 0, result.output
    assert install.put_in == [EnvSnapshot(TAKEN, RECORD)]
    assert (install.root / ".env").read_bytes() == TAKEN
    assert install.taking, "the made-up key check ran"
    assert all(taking["FADEN_SOME_KEY"] == "checked" for taking in install.taking)


@pytest.mark.parametrize(("name", "data"), [(".env.bak", SWAPPED), (key_record.FILE, OTHER_RECORD)])
def test_a_file_replaced_after_the_checksum_check_stops_the_restore_before_anything(
    install: SimpleNamespace, name: str, data: bytes,
) -> None:
    install.after_check = lambda: (install.source / name).write_bytes(data)

    result = _run(install)
    text = " ".join(result.output.split())

    assert result.exit_code == 1
    assert "could not be read as checked" in text and "Nothing was changed" in text
    assert install.started == [] and install.put_in == []
    assert (install.root / ".env").read_bytes() == LIVE


@pytest.mark.parametrize("name", [".env.bak", key_record.FILE])
def test_a_file_removed_after_the_checksum_check_stops_the_restore_before_anything(
    install: SimpleNamespace, name: str,
) -> None:
    install.after_check = (install.source / name).unlink

    result = _run(install)
    text = " ".join(result.output.split())

    assert result.exit_code == 1
    assert "could not be read as checked" in text and "Nothing was changed" in text
    assert install.started == [] and install.put_in == []
    assert (install.root / ".env").read_bytes() == LIVE


def test_a_snapshot_that_cannot_be_read_stops_the_restore_before_anything(install: SimpleNamespace) -> None:
    def unreadable() -> None:
        (install.source / ".env.bak").unlink()
        (install.source / ".env.bak").mkdir()

    install.after_check = unreadable

    result = _run(install)

    assert result.exit_code == 1
    assert "Nothing was changed" in " ".join(result.output.split())
    assert install.started == [] and install.put_in == []


def test_a_snapshot_that_is_not_utf8_stops_the_restore_before_anything(install: SimpleNamespace) -> None:
    del install.manifest["env_sha256"]
    (install.source / ".env.bak").write_bytes(b"FADEN_SOME_KEY=\xff\n")

    result = _run(install)
    text = " ".join(result.output.split())

    assert result.exit_code == 1
    assert "could not be read as checked" in text and "Nothing was changed" in text
    assert install.started == [] and install.put_in == []


def test_a_lost_key_is_checked_on_the_bytes_read(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[dict[str, str]] = []

    def lost(env: dict[str, str], *, profiles: list[str]) -> list[str]:
        seen.append(env)
        return []

    monkeypatch.setattr(env_gen, "lost_data_keys", lost)

    result = _run(install)

    assert result.exit_code == 0, result.output
    assert [env["FADEN_SOME_KEY"] for env in seen] == ["checked"]


def test_a_snapshot_the_manifest_names_but_the_backup_lacks_goes_back(install: SimpleNamespace) -> None:
    """A manifest from before the checksum: the swap is made, nothing is there to put in, it goes back."""
    del install.manifest["env_sha256"]
    (install.source / ".env.bak").unlink()

    result = _run(install)
    text = " ".join(result.output.split())

    assert result.exit_code == 1
    assert "No .env snapshot in backup" in text and "Not restored: .env" in text
    assert install.put_in == []
    assert (install.root / ".env").read_bytes() == LIVE


def test_with_skip_env_the_snapshot_is_not_read(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_a: object, **_k: object) -> EnvSnapshot:
        raise OSError(errno.EACCES, "read with --skip-env")

    monkeypatch.setattr(restore, "read_env_snapshot", refuse)
    monkeypatch.setattr(
        restore, "keep_before_restore", lambda *a, **k: Kept(work_dir=install.root.parent / "kept"),
    )

    result = _run(install, "--skip-env")

    assert result.exit_code == 0, result.output
    assert install.put_in == []
