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

from faden_cli.core import backup, backup_crypto, backup_key, env_gen, key_record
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


#: Gate tokens set by hand that a gate does not start with: too short; base64 as openssl writes it; quoted
#: (read_env_file keeps the quotes, and so does the file the gate reads).
_UNUSABLE = ["set-by-hand", "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789+/AbCdEfGh==", '"' + "q" * 50 + '"']


#: Every line ending str.splitlines splits on, as read_env_file reads .env: a renewal keeps each (F64).
_ENDINGS = ["\n", "\r\n", "\r", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


@pytest.mark.parametrize("ending", _ENDINGS)
@pytest.mark.parametrize("token", _UNUSABLE)
def test_a_gate_token_the_gates_refuse_goes_in_as_a_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str, ending: str,
) -> None:
    """The live .env never holds it: every command that starts services stops on it, going back too."""
    _, ctx = _install(tmp_path, record=True)
    folder = tmp_path / "backup"
    folder.mkdir()
    kept = "q" * 64
    lines = ["VERSION=0.7.5", "FADEN_BACKEND_SETTINGS_MASTER_KEY=master", f"FADEN_LOKI_TOKEN={token}",
             f"FADEN_PROMETHEUS_TOKEN={kept}"]
    (folder / ".env.bak").write_bytes(ending.join([*lines, ""]).encode("utf-8"))
    key_record.save_from_env(folder / ".env.bak")
    said: list[str] = []
    monkeypatch.setattr(backup, "warning", said.append)

    assert backup.restore_env(folder, ctx.env_file, key_record_file=key_record.FILE)  # type: ignore[arg-type]

    restored = ctx.env_file.read_bytes().decode("utf-8").split(ending)  # type: ignore[union-attr]
    renewed = restored[2].removeprefix("FADEN_LOKI_TOKEN=")
    assert renewed != token and env_gen.usable_gate_token(renewed)
    assert [restored[0], restored[1], restored[3], restored[4]] == [*lines[:2], lines[3], ""], "byte for byte"
    assert env_gen.read_env_file(ctx.env_file).keys() == {line.partition("=")[0] for line in lines}  # type: ignore[arg-type]
    assert key_record.state(ctx.env_file) == "fresh", "the record follows the renewed .env"  # type: ignore[arg-type]
    assert len(said) == 1 and "FADEN_LOKI_TOKEN" in said[0] and "It seals nothing" in said[0]
    assert token not in said[0] and renewed not in said[0]


def test_a_stale_record_stays_stale_with_a_new_gate_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the key check that opens the stored data makes a record fresh again (key_record.carry)."""
    _, ctx = _install(tmp_path, record=True)
    folder = tmp_path / "backup"
    folder.mkdir()
    env = folder / ".env.bak"
    env.write_bytes(b"VERSION=0.7.5\nFADEN_BACKEND_SETTINGS_MASTER_KEY=master\nFADEN_LOKI_TOKEN=short\n")
    key_record.save_from_env(env)
    env.write_bytes(env.read_bytes() + b"# changed after its record was written\n")
    monkeypatch.setattr(backup, "warning", lambda _text: None)

    assert backup.restore_env(folder, ctx.env_file, key_record_file=key_record.FILE)  # type: ignore[arg-type]

    assert env_gen.usable_gate_token(env_gen.read_env_file(ctx.env_file)["FADEN_LOKI_TOKEN"])  # type: ignore[arg-type]
    assert key_record.state(ctx.env_file) == "stale"  # type: ignore[arg-type]


_GOOD = "q" * 64


@pytest.mark.parametrize(("text", "renewed"), [
    (f"FADEN_LOKI_TOKEN=short\nFADEN_LOKI_TOKEN={_GOOD}\n", []),
    (f"FADEN_LOKI_TOKEN={_GOOD}\nFADEN_LOKI_TOKEN=short\n", ["FADEN_LOKI_TOKEN"]),
    ("export FADEN_LOKI_TOKEN=short\n", []),
    ("# FADEN_LOKI_TOKEN=short\n", []),
    ("FADEN_LOKI_TOKEN=\nFADEN_PROMETHEUS_TOKEN\n", []),
    ("FADEN_LOKI_TOKEN=short\nFADEN_LOKI_TOKEN\n", []),
    ("FADEN_PROMETHEUS_TOKEN=short\r\n  FADEN_PROMETHEUS_TOKEN  \r\n", []),
    ("  FADEN_LOKI_TOKEN = short  \n", ["FADEN_LOKI_TOKEN"]),
    ("FADEN_PROMETHEUS_TOKEN=a=b\x85FADEN_LOKI_TOKEN=short", ["FADEN_PROMETHEUS_TOKEN", "FADEN_LOKI_TOKEN"]),
    (f"FADEN_LOKI_TOKEN=short\x0cFADEN_GATEWAY_ENCRYPTION_KEY=x\u2028FADEN_PROMETHEUS_TOKEN={_GOOD}",
     ["FADEN_LOKI_TOKEN"]),
])
def test_a_renewal_reads_env_as_read_env_file_reads_it(text: str, renewed: list[str]) -> None:
    """Set twice, the last line counts; an export or comment line is no key; only a renewed line changes."""
    data = text.encode("utf-8")

    new, keys = env_gen.renew_gate_tokens(data)

    assert keys == renewed
    before, after = key_record.parse_env(data), key_record.parse_env(new)
    assert after.keys() == before.keys()
    assert {k: v for k, v in after.items() if k not in keys} == {
        k: v for k, v in before.items() if k not in keys
    }
    assert all(env_gen.usable_gate_token(after[key]) for key in keys)
    old_lines, new_lines = text.splitlines(keepends=True), new.decode("utf-8").splitlines(keepends=True)
    assert len(new_lines) == len(old_lines)
    changed = sum(a != b for a, b in zip(old_lines, new_lines, strict=True))
    assert changed == len(keys), "only the renewed lines"


def test_a_renewal_leaves_an_env_that_is_not_utf_8_as_it_is() -> None:
    data = b"FADEN_LOKI_TOKEN=short\n\xff\n"
    assert env_gen.renew_gate_tokens(data) == (data, [])


def test_a_usable_gate_token_goes_in_as_it_is(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, ctx = _install(tmp_path, record=False)
    folder = tmp_path / "backup"
    folder.mkdir()
    text = "VERSION=0.7.5\nFADEN_LOKI_TOKEN=" + "q" * 64 + "\n# FADEN_PROMETHEUS_TOKEN=short\n"
    data = text.encode("utf-8")
    (folder / ".env.bak").write_bytes(data)
    said: list[str] = []
    monkeypatch.setattr(backup, "warning", said.append)

    assert backup.restore_env(folder, ctx.env_file)  # type: ignore[arg-type]

    assert ctx.env_file.read_bytes() == data and said == []  # type: ignore[union-attr]


@pytest.mark.parametrize("name", ["../outside", "..", "sub/record", "..\\outside", "C:outside", "/etc/hostname"])
def test_a_manifest_that_names_a_record_outside_the_backup_is_refused_and_not_read(
    tmp_path: Path, name: str,
) -> None:
    """With or without a checksum: verify_backup refuses the name, and restore_env never reads that file."""
    install, ctx = _install(tmp_path, record=True)
    folder = tmp_path / "crafted" / "backup"
    folder.mkdir(parents=True)
    (folder / ".env.bak").write_text("VERSION=0.7.2\n", encoding="utf-8")
    (tmp_path / "crafted" / "outside").write_text("not a key record\n", encoding="utf-8")

    for manifest in ({"key_record": name}, {"key_record": name, "key_record_sha256": "0" * 64}):
        assert any("not a file of the backup" in e for e in backup.verify_backup(folder, manifest)), manifest
    assert backup.restore_env(folder, ctx.env_file, key_record_file=name)  # type: ignore[arg-type]
    assert not key_record.path_for(ctx.env_file).exists(), "no record taken from outside the backup"  # type: ignore[arg-type]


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


# ── No rotation while .env disagrees with the key record (round 6, finding 1) ──

MASTER = "FADEN_BACKEND_SETTINGS_MASTER_KEY"


def _old_backup(install: Path, name: str, master: str | None, kind: str = "nightly") -> Path:
    """An unencrypted backup made earlier: its manifest and the .env.bak it holds (*master*: its key, or none)."""
    folder = install / "backups" / name
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({"kind": kind, "env_snapshot": ".env.bak"}), encoding="utf-8")
    (folder / ".env.bak").write_text("VERSION=0.7.3\n" + (f"{MASTER}={master}\n" if master else ""), encoding="utf-8")
    return folder


@pytest.mark.parametrize(
    ("env", "said"),
    [("VERSION=0.7.3\n", f".env lacks {MASTER}"), (f"VERSION=0.7.3\n{MASTER}=another\n", f"another value of {MASTER}")],
    ids=["key-missing", "key-replaced"],
)
def test_a_backup_while_env_disagrees_with_the_record_rotates_nothing_and_names_the_backup_that_holds_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_docker: None, capsys: pytest.CaptureFixture[str],
    env: str, said: str,
) -> None:
    """Night by night, rotation would remove every backup whose .env.bak still holds the recorded key."""
    install, ctx = _install(tmp_path, record=True)
    _pg(monkeypatch, failing=set())
    older = [_old_backup(install, "20261130T030000Z", "master"), _old_backup(install, "20261201T030000Z", "master"),
             _old_backup(install, "20261202T030000Z", "another")]
    (install / ".env").write_text(env, encoding="utf-8")  # by hand, as an older release or an operator did

    result = backup.create_backup(ctx, output_dir=install / "backups", kind="nightly", retain=1)

    out = " ".join(capsys.readouterr().out.split())
    assert result.ok and result.backup_dir.is_dir(), "the backup itself is kept"
    assert result.rotation_held == [MASTER]
    assert all(folder.is_dir() for folder in older), "no older backup rotated away"
    assert "No older backup was rotated away" in out and said in out
    assert "20261201T030000Z" in out, "the newest whose .env.bak holds the recorded value"
    assert "master" not in out.replace(".faden", "").replace("Master", ""), "names only, never a value"


def test_a_backup_while_env_agrees_rotates_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_docker: None,
) -> None:
    install, ctx = _install(tmp_path, record=True)
    _pg(monkeypatch, failing=set())
    older = [_old_backup(install, "20261130T030000Z", "master"), _old_backup(install, "20261201T030000Z", "master")]

    result = backup.create_backup(ctx, output_dir=install / "backups", kind="nightly", retain=1)

    assert result.ok and result.rotation_held == []
    assert not any(folder.exists() for folder in older), "rotated as before"


def test_an_encrypted_backup_keeps_the_keys_fingerprints_in_the_clear_to_be_found_by(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_docker: None, capsys: pytest.CaptureFixture[str],
) -> None:
    install, ctx = _install(tmp_path, record=True)
    _pg(monkeypatch, failing=set())
    backup_key.create(install, unattended=True)
    made = backup.create_backup(ctx, output_dir=install / "backups", kind="manual")
    made.backup_dir = made.backup_dir.rename(install / "backups" / "20261130T120000Z")  # folders are named by the second
    index = backup_crypto.read_index(made.backup_dir)
    assert index is not None and index["key_fingerprints"]["keys"] == {MASTER: key_record.fingerprint("master")}
    assert "master" not in json.dumps(index).replace(MASTER, ""), "fingerprints, never a key"
    # A newer encrypted backup from before indexes kept fingerprints cannot tell, and is counted.
    newer = install / "backups" / "29991231T000000Z"
    newer.mkdir()
    (newer / backup_crypto.INDEX).write_text(json.dumps({"format": 1, "kind": "manual"}), encoding="utf-8")
    (install / ".env").write_text("VERSION=0.7.3\n", encoding="utf-8")
    capsys.readouterr()

    held = backup.create_backup(ctx, output_dir=install / "backups", kind="nightly")

    out = " ".join(capsys.readouterr().out.split())
    assert held.rotation_held == [MASTER]
    assert made.backup_dir.name in out and "opens with the recovery key" in out
    assert "1 newer encrypted backup(s) cannot say without the recovery key" in out


def test_backup_exits_1_with_the_backup_kept_while_rotation_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The nightly unit shows failed, and the audit trail says why: an admin sees it."""
    from faden_cli.commands import backup as backup_cmd  # noqa: PLC0415
    from faden_cli.core import backend_tool  # noqa: PLC0415

    install, ctx = _install(tmp_path, record=True)
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(backup_cmd, "load_config", lambda: SimpleNamespace(install_path=install))
    monkeypatch.setattr(backup_cmd, "build_context_from_config", lambda cfg: ctx)
    monkeypatch.setattr(backup_cmd, "create_backup", lambda *a, **k: backup.BackupResult(
        backup_dir=install / "backups" / "20261203T030000Z", databases={"a": "a.dump"}, rotation_held=[MASTER]))
    monkeypatch.setattr(backend_tool, "record_event", lambda *a, **k: events.append({"args": a, **k}) or True)

    result = CliRunner().invoke(backup_cmd.backup_cmd, ["--kind", "nightly", "-y"])

    flat = " ".join(result.output.split())
    assert result.exit_code == 1
    assert "The backup was kept (20261203T030000Z), but no older backup was rotated away" in flat and MASTER in flat
    assert events[0]["severity"] == "high" and events[0]["metadata"]["rotation_held"] == [MASTER]


def test_a_record_that_does_not_read_holds_the_rotation_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_docker: None, capsys: pytest.CaptureFixture[str],
) -> None:
    """Which backups still hold the keys cannot be told: every one is kept, and it says why."""
    install, ctx = _install(tmp_path, record=True)
    _pg(monkeypatch, failing=set())
    older = _old_backup(install, "20261130T030000Z", "master")
    key_record.path_for(install / ".env").write_text("{not json", encoding="utf-8")

    result = backup.create_backup(ctx, output_dir=install / "backups", kind="nightly", retain=1)

    out = " ".join(capsys.readouterr().out.split())
    assert result.ok and result.rotation_held == [key_record.UNREADABLE] and older.is_dir()
    assert "the key record" in out and "does not read" in out and "every backup is kept" in out
