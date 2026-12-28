"""A sealing key's file in ``secrets/`` is never written over with another value that is kept nowhere.

The file holds the key the services last started with. After a rotation no backup holds that key until the next
one, and a line put back from an older backup used to reach the file with the next compose command: data sealed
since the rotation no longer opened. A value made up for a lost line (MCP's key while MCP is off, a published key
with ``FADEN_ALLOW_PUBLISHED_KEYS``) did the same. Now the write stops and names the file (ASVS 5.0 V13.3.1); a
rotation (the old value kept as ``..._PREVIOUS``) and a restore (the old files kept to put back) go on.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from faden_cli.commands import restore as restore_cmd
from faden_cli.core import backup, compose, key_record, secret_files
from faden_cli.core.compose import ComposeContext
from faden_cli.core.env_gen import write_env_file

SHARED = Path(__file__).resolve().parents[2] / "shared"
MASTER, CHAT, MCP, PEPPER = (
    "FADEN_BACKEND_SETTINGS_MASTER_KEY", "FADEN_GATEWAY_ENCRYPTION_KEY", "FADEN_MCP_ENCRYPTION_KEY",
    "FADEN_BACKEND_CREDENTIAL_PEPPER",
)
KEYS = {MASTER: "master-key-now", CHAT: "chat-key-now", MCP: "mcp-key-now", PEPPER: "pepper-now"}


def _install(tmp_path: Path, values: dict[str, str]) -> ComposeContext:
    """An install whose compose file mounts the keys as files, with its files written from *values*."""
    (tmp_path / "docker-compose.yaml").write_text(
        (SHARED / "docker-compose.yaml").read_text(encoding="utf-8"), encoding="utf-8",
    )
    write_env_file(tmp_path / ".env", values)
    ctx = ComposeContext(
        compose_files=[tmp_path / "docker-compose.yaml"], env_file=tmp_path / ".env", project_dir=tmp_path,
    )
    ctx.write_secret_files()
    return ctx


def _file(tmp_path: Path, name: str) -> str:
    return (tmp_path / "secrets" / name).read_text(encoding="utf-8")


def _edit_by_hand(env: Path, values: dict[str, str]) -> None:
    """.env as an editor leaves it: no CLI writer, so no key record guard."""
    env.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")


@pytest.mark.parametrize("key", [MASTER, CHAT, MCP, PEPPER])
def test_a_line_put_back_from_an_older_backup_does_not_reach_the_file(tmp_path: Path, key: str) -> None:
    """The case after a rotation: .env gets the old key back by hand; the file keeps the one data is sealed with."""
    _install(tmp_path, KEYS)
    write_env_file(tmp_path / ".env", {**KEYS, key: "key-before-the-rotation", "OTHER": "x"})
    before = {p.name: p.read_bytes() for p in (tmp_path / "secrets").iterdir()}

    with pytest.raises(secret_files.KeyFileDiffers) as caught:
        secret_files.write(tmp_path, tmp_path / ".env")

    assert caught.value.names == [key]
    text = str(caught.value)
    assert str(tmp_path / "secrets" / key) in text and "Nothing was written" in text
    assert "copy the file's content into .env" in text
    assert KEYS[key] not in text and "key-before-the-rotation" not in text, "a key is never shown"
    assert {p.name: p.read_bytes() for p in (tmp_path / "secrets").iterdir()} == before, "no file changed"


def test_every_compose_command_stops_before_it_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []
    monkeypatch.setattr(compose, "_run", lambda cmd, **_k: ran.append(cmd))
    ctx = _install(tmp_path, KEYS)
    write_env_file(tmp_path / ".env", {**KEYS, MASTER: "a-new-master-key"})

    with pytest.raises(SystemExit) as caught:
        compose.up(ctx)

    assert caught.value.code == 1 and ran == []
    assert _file(tmp_path, MASTER) == "master-key-now"


@pytest.mark.parametrize("command", ["stop", "down", "logs"])
def test_a_command_that_starts_nothing_goes_on_with_the_files_as_they_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], command: str,
) -> None:
    """`faden logs`, `faden down` and a backup's `config` are not stopped: the running containers keep their files."""
    ran: list[list[str]] = []
    monkeypatch.setattr(compose, "_run", lambda cmd, **_k: ran.append(cmd) or SimpleNamespace(returncode=0))
    ctx = _install(tmp_path, KEYS)
    write_env_file(tmp_path / ".env", {**KEYS, MASTER: "a-new-master-key"})

    getattr(compose, command)(ctx)

    assert len(ran) == 1 and command in ran[0]
    assert _file(tmp_path, MASTER) == "master-key-now", "left as it is"
    said = " ".join(capsys.readouterr().out.split())
    assert "left as they are" in said and "a-new-master-key" not in said and "master-key-now" not in said


def test_a_rotation_writes_the_new_key_while_env_keeps_the_old_one(tmp_path: Path) -> None:
    _install(tmp_path, KEYS)
    write_env_file(tmp_path / ".env", {**KEYS, CHAT: "chat-key-new", CHAT + "_PREVIOUS": "chat-key-now"})

    secret_files.write(tmp_path, tmp_path / ".env")

    assert _file(tmp_path, CHAT) == "chat-key-new" and _file(tmp_path, CHAT + "_PREVIOUS") == "chat-key-now"
    # Its last step drops the previous key: the key file holds the new one by then.
    write_env_file(tmp_path / ".env", {**KEYS, CHAT: "chat-key-new"})
    secret_files.write(tmp_path, tmp_path / ".env")
    assert _file(tmp_path, CHAT) == "chat-key-new" and _file(tmp_path, CHAT + "_PREVIOUS") == ""


def test_the_master_keys_old_value_kept_as_the_pepper_counts_as_kept(tmp_path: Path) -> None:
    """A rotation of an install from before the pepper: the pepper takes the master key's old value."""
    _install(tmp_path, {k: v for k, v in KEYS.items() if k != PEPPER})
    write_env_file(tmp_path / ".env", {**KEYS, MASTER: "master-key-new", PEPPER: "master-key-now"})

    secret_files.write(tmp_path, tmp_path / ".env")

    assert _file(tmp_path, MASTER) == "master-key-new"


def test_a_key_the_record_does_not_list_is_written_as_before(tmp_path: Path) -> None:
    """The provenance signer is issued anew by the CLI itself; its versions are the record's business."""
    _install(tmp_path, {**KEYS, "FADEN_PROVENANCE_SIGNING_KEY": "signer-one"})
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_PROVENANCE_SIGNING_KEY": "signer-two"})

    secret_files.write(tmp_path, tmp_path / ".env")

    assert _file(tmp_path, "FADEN_PROVENANCE_SIGNING_KEY") == "signer-two"


def test_a_first_write_and_an_empty_file_take_the_value(tmp_path: Path) -> None:
    write_env_file(tmp_path / ".env", KEYS)
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / MCP).write_bytes(b"")

    secret_files.write(tmp_path, tmp_path / ".env")

    assert _file(tmp_path, MCP) == "mcp-key-now" and _file(tmp_path, MASTER) == "master-key-now"


# ── A restore: the backup's keys go in, the server's own are kept to go back ──


def test_what_a_restore_kept_may_be_replaced(tmp_path: Path) -> None:
    ctx = _install(tmp_path, KEYS)
    ctx.kept_key_files = {MASTER: "master-key-now"}
    write_env_file(tmp_path / ".env", {**KEYS, MASTER: "the-backups-master-key"})

    ctx.write_secret_files()

    assert _file(tmp_path, MASTER) == "the-backups-master-key"


def test_a_restore_keeps_the_key_files_and_puts_them_back(tmp_path: Path) -> None:
    ctx = _install(tmp_path, KEYS)
    kept = backup.keep_before_restore(
        ctx, {"env_snapshot": True}, tmp_path / "work", db_only=False, skip_env=False, volumes=[],
    )
    assert kept.key_files[MASTER] == b"master-key-now" and kept.key_files.get("NOT_A_KEY") is None
    assert (tmp_path / "work" / "key-files.before" / MASTER).read_bytes() == b"master-key-now", "on disk"

    # The backup's .env goes in, and its keys reach the files; then the restore goes back.
    write_env_file(tmp_path / ".env", {**KEYS, MASTER: "the-backups-master-key"})
    ctx.kept_key_files = {MASTER: "master-key-now"}
    ctx.write_secret_files()
    assert backup.put_back(kept, ctx) == []

    assert _file(tmp_path, MASTER) == "master-key-now"
    assert (tmp_path / ".env").read_text(encoding="utf-8").count("master-key-now") == 1, ".env went back too"


def test_a_restore_does_not_keep_the_key_files_when_env_stays(tmp_path: Path) -> None:
    ctx = _install(tmp_path, KEYS)
    kept = backup.keep_before_restore(
        ctx, {"env_snapshot": True}, tmp_path / "work", db_only=False, skip_env=True, volumes=[],
    )
    assert kept.key_files == {} and not (tmp_path / "work" / "key-files.before").exists()


def test_a_restore_refuses_a_key_made_up_for_a_line_the_backup_lacks(tmp_path: Path) -> None:
    """MCP was used and is off now; the backup's .env lacks its key, and the restore's .env got a new one."""
    _install(tmp_path, KEYS)
    source = tmp_path / "backup"
    source.mkdir()
    backup_env = {k: v for k, v in KEYS.items() if k != MCP}
    write_env_file(source / ".env.bak", {**backup_env, MASTER: "the-backups-master-key"})
    write_env_file(tmp_path / ".env", {**backup_env, MASTER: "the-backups-master-key", MCP: "made-up-after-restore"})

    with pytest.raises(secret_files.KeyFileDiffers) as caught:
        restore_cmd._refuse_made_up_keys(tmp_path, tmp_path / ".env", (source / ".env.bak").read_bytes())

    assert caught.value.names == [MCP], "the backup's own master key may replace the file's"


def test_a_restore_takes_the_backups_keys(tmp_path: Path) -> None:
    _install(tmp_path, KEYS)
    source = tmp_path / "backup"
    source.mkdir()
    write_env_file(source / ".env.bak", {**KEYS, MASTER: "the-backups-master-key"})
    write_env_file(tmp_path / ".env", {**KEYS, MASTER: "the-backups-master-key"})

    restore_cmd._refuse_made_up_keys(tmp_path, tmp_path / ".env", (source / ".env.bak").read_bytes())


# ── Where the right value is: the messages ──


def test_the_key_records_refusal_names_the_file_that_holds_the_recorded_value(tmp_path: Path) -> None:
    _install(tmp_path, KEYS)
    key_record.save_from_env(tmp_path / ".env")
    _edit_by_hand(tmp_path / ".env", {k: v for k, v in KEYS.items() if k != PEPPER})

    with pytest.raises(key_record.KeyRecordError) as caught:
        key_record.require_recorded(tmp_path / ".env")

    text = caught.value.message
    assert f"{tmp_path / 'secrets'} holds the recorded value of {PEPPER}" in text
    assert "from the .env of a backup" not in text and "pepper-now" not in text


def test_the_key_records_refusal_names_a_backup_when_the_file_holds_another_value(tmp_path: Path) -> None:
    _install(tmp_path, KEYS)
    key_record.save_from_env(tmp_path / ".env")
    (tmp_path / "secrets" / PEPPER).write_text("another-pepper", encoding="utf-8")
    _edit_by_hand(tmp_path / ".env", {k: v for k, v in KEYS.items() if k != PEPPER})

    with pytest.raises(key_record.KeyRecordError) as caught:
        key_record.require_recorded(tmp_path / ".env")

    assert "holds the recorded value" not in caught.value.message
    assert f"Put the recorded value of {PEPPER} back into .env from the .env of a backup" in caught.value.message
