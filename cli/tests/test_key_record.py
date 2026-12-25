"""The key record (``.faden-keys.json``): no ``.env`` writer may silently lose or replace a key that seals data.

Every ``faden`` command that wrote ``.env`` filled a missing key with a new random one, so a line deleted by
hand, an ``.env`` written anew or put back from an older backup left the stored data unreadable with nothing
said. The record lists each sealing key, the pepper and every provenance key version by fingerprint; every
writer but the three allowed ones refuses to create, replace or remove one, and names the backup to take
``.env`` from (OpenBao plan 16, R0; 15 V0b). Without a record the first-creation paths stay, so an install
from 0.4.x without a pepper or provenance keys still upgrades (C12).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from env_keys import DATA_KEY_LINES, DATA_KEYS

from faden_cli.commands import up as up_module
from faden_cli.core import compose, env_gen, key_check, key_record, provenance_keys
from faden_cli.core.key_record import KeyRecordError

MASTER = "FADEN_BACKEND_SETTINGS_MASTER_KEY"
CHAT = "FADEN_GATEWAY_ENCRYPTION_KEY"
PEPPER = "FADEN_BACKEND_CREDENTIAL_PEPPER"
HASH = provenance_keys.HASH_KEYS

ENV = (
    "POSTGRES_PASSWORD=pw\n"
    f"{MASTER}=master-value-0123456789abcdef\n"
    f"{CHAT}=chat-value-0123456789abcdef\n"
    f"{PEPPER}=pepper-value-0123456789abcdef\n"
    f"{HASH}=1:AAAA,2:BBBB\n"
    # Langfuse's keys seal its data too: env_gen.lost_data_keys stops a write without them. Not in the record.
    "LANGFUSE_SALT=salt-value-0123456789abcdef\n"
    f"LANGFUSE_ENCRYPTION_KEY={'ab' * 32}\n"
    "FADEN_LOG_MAX_SIZE=50m\n"
)


def _install(tmp_path: Path, env: str = ENV, *, record: bool = True) -> Path:
    install = tmp_path / "install"
    install.mkdir()
    env_path = install / ".env"
    env_path.write_bytes(env.encode("utf-8"))
    if record:
        key_record.save_from_env(env_path)
    return env_path


def _env(env_path: Path) -> dict[str, str]:
    return env_gen.read_env_file(env_path)


# ── The record itself ─────────────────────────────────────────────


def test_the_record_holds_fingerprints_and_never_a_value(tmp_path: Path) -> None:
    env_path = _install(tmp_path)
    text = key_record.path_for(env_path).read_text(encoding="utf-8")
    doc = json.loads(text)

    assert set(doc["keys"]) == {MASTER, CHAT, PEPPER}, "MCP's key is not in this .env, so not recorded"
    assert doc["keys"][MASTER] == key_record.fingerprint("master-value-0123456789abcdef")
    assert all(len(fp) == key_record.FINGERPRINT_HEX for fp in doc["keys"].values())
    assert set(doc["versions"][HASH]) == {"1", "2"}
    for value in ("master-value", "chat-value", "pepper-value", "AAAA", "BBBB"):
        assert value not in text
    assert key_record.state(env_path) == "fresh"


def test_an_add_on_key_is_recorded_once_registered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from faden_cli.core import registry  # noqa: PLC0415

    monkeypatch.setattr(registry, "RECORDED_KEYS", [])
    registry.extend_recorded_keys(["FADEN_AUTH_SECRETS_KEY"])
    env_path = _install(tmp_path, ENV + "FADEN_AUTH_SECRETS_KEY=auth-key\nFADEN_EE_LICENSE=licence\n")

    keys = json.loads(key_record.path_for(env_path).read_text(encoding="utf-8"))["keys"]
    assert "FADEN_AUTH_SECRETS_KEY" in keys and "FADEN_EE_LICENSE" not in keys
    with pytest.raises(ValueError, match="Not an .env key"):
        registry.extend_recorded_keys(["lower-case"])


# ── The guard: create, replace, remove ────────────────────────────


def test_a_sealing_key_deleted_by_hand_is_refused_never_generated(tmp_path: Path) -> None:
    """15 V0b: a key gone from .env on an install with data makes the CLI refuse, never generate.

    A key that seals data stops the write before the record is asked (env_gen.DataKeysLost). The record adds
    the pepper, which a ``.env`` from before it rightly lacks, and names the backup to take ``.env`` from.
    """
    env_path = _install(tmp_path)
    backups = env_path.parent / "backups" / "20261130T030000Z"
    backups.mkdir(parents=True)
    (backups / "manifest.json").write_text("{}", encoding="utf-8")
    env_path.write_text(ENV.replace(f"{MASTER}=master-value-0123456789abcdef\n", ""), encoding="utf-8")
    before = env_path.read_bytes()
    with pytest.raises(env_gen.DataKeysLost, match=MASTER):
        env_gen.fill_required_env(env_path)
    assert env_path.read_bytes() == before, "nothing written"

    env_path.write_text(ENV.replace(f"{PEPPER}=pepper-value-0123456789abcdef\n", ""), encoding="utf-8")
    before = env_path.read_bytes()
    with pytest.raises(KeyRecordError) as refused:
        env_gen.fill_required_env(env_path)

    assert env_path.read_bytes() == before, "nothing written"
    message = refused.value.message
    assert f"create {PEPPER}, which the key record lists but .env lacks" in message
    assert str(backups) in message, "names the backup to take .env from"
    assert "pepper-value" not in message and "master-value" not in message


@pytest.mark.parametrize(
    ("gone", "name"),
    [(f"{CHAT}=chat-value-0123456789abcdef\n", CHAT), (f"{HASH}=1:AAAA,2:BBBB\n", HASH)],
    ids=["sealing-key", "provenance-versions"],
)
def test_no_write_goes_on_while_env_lacks_a_recorded_key(tmp_path: Path, gone: str, name: str) -> None:
    """15 V0b: with a recorded key gone from .env, a write of anything else (`faden tune`, `module`, `ports`) is
    refused too, until the value is back: the install cannot start without it, and nothing goes on as if."""
    env_path = _install(tmp_path)
    env_path.write_text(ENV.replace(gone, ""), encoding="utf-8")
    before = env_path.read_bytes()

    with pytest.raises(KeyRecordError) as refused:
        env_gen.set_env_values(env_path, {"FADEN_LOG_MAX_SIZE": "100m"})

    assert env_path.read_bytes() == before, "nothing written"
    message = refused.value.message
    assert f"go on without {name}, which the key record lists but .env lacks" in message
    assert "Nothing was changed" in message
    with pytest.raises(KeyRecordError, match=f"go on without {name}"):
        key_record.require_recorded(env_path)
    env_path.write_text(ENV, encoding="utf-8")  # the value put back: writes go on
    key_record.require_recorded(env_path)
    env_gen.set_env_values(env_path, {"FADEN_LOG_MAX_SIZE": "100m"})


def test_a_recorded_key_is_neither_replaced_nor_removed(tmp_path: Path) -> None:
    env_path = _install(tmp_path)
    before = env_path.read_bytes()

    with pytest.raises(KeyRecordError, match=f"replace {CHAT}"):
        env_gen.set_env_values(env_path, {CHAT: "another-value"})
    without = {k: v for k, v in _env(env_path).items() if k != PEPPER}
    with pytest.raises(KeyRecordError, match=f"remove {PEPPER}"):
        env_gen.write_env_file(env_path, without)
    assert env_path.read_bytes() == before


def test_a_provenance_version_may_be_added_but_never_dropped(tmp_path: Path) -> None:
    env_path = _install(tmp_path)

    with pytest.raises(KeyRecordError, match="remove version 2 of FADEN_PROVENANCE_HASH_KEYS"):
        env_gen.set_env_values(env_path, {HASH: "1:AAAA"})
    with pytest.raises(KeyRecordError, match="change version 1"):
        env_gen.set_env_values(env_path, {HASH: "1:CCCC,2:BBBB"})
    # Every version kept, one added: not refused (only ensure adds one, but the guard does not mind).
    env_gen.set_env_values(env_path, {HASH: "1:AAAA,2:BBBB,3:DDDD"})


def test_writes_that_leave_the_keys_alone_pass_and_keep_the_record_fresh(tmp_path: Path) -> None:
    env_path = _install(tmp_path)

    env_gen.set_env_values(env_path, {"FADEN_LOG_MAX_SIZE": "100m"})
    env_gen.write_env_file(env_path, {**_env(env_path), "FADEN_DATA_DIR": ""})
    env_gen.fill_required_env(env_path)

    assert _env(env_path)["FADEN_LOG_MAX_SIZE"] == "100m"
    assert key_record.state(env_path) == "fresh", "each write carries the record to the new .env"


def test_a_change_outside_faden_leaves_the_record_stale_until_a_key_check(tmp_path: Path) -> None:
    """An older faden's restore or a hand edit: the record is stale, and only a passing key check renews it."""
    env_path = _install(tmp_path)
    older = ENV.replace("chat-value-0123456789abcdef", "older-chat-value")  # a backup from before a rotation
    env_path.write_text(older, encoding="utf-8")
    assert key_record.state(env_path) == "stale"

    env_gen.set_env_values(env_path, {"FADEN_LOG_MAX_SIZE": "75m"})  # leaves the chat key as .env has it
    assert key_record.state(env_path) == "stale", "a write does not make a stale record fresh"

    key_check.check_and_record(env_path, [])  # conftest: every service's keys open its data
    assert key_record.state(env_path) == "fresh"
    keys = json.loads(key_record.path_for(env_path).read_text(encoding="utf-8"))["keys"]
    assert keys[CHAT] == key_record.fingerprint("older-chat-value")


def test_a_failing_key_check_writes_no_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = _install(tmp_path, record=False)
    monkeypatch.setattr(key_check, "run", lambda *a, **k: key_check.Result(failed=["faden-backend: x"]))
    assert not key_check.check_and_record(env_path, []).ok
    assert key_record.state(env_path) == "missing"
    monkeypatch.setattr(key_check, "run", lambda *a, **k: key_check.Result(no_tool=["faden-backend"]))
    assert not key_check.check_and_record(env_path, []).complete
    assert key_record.state(env_path) == "missing", "an image without the check proves nothing"


def test_an_unreadable_record_refuses_writes(tmp_path: Path) -> None:
    env_path = _install(tmp_path)
    key_record.path_for(env_path).write_text("{not json", encoding="utf-8")
    with pytest.raises(KeyRecordError, match="does not read"):
        env_gen.set_env_values(env_path, {"FADEN_LOG_MAX_SIZE": "1m"})
    assert key_record.state(env_path) == "unreadable"


# ── The three writers allowed to change a recorded key ────────────


def test_the_allowed_writers_change_keys_and_the_record_follows(tmp_path: Path) -> None:
    env_path = _install(tmp_path)

    env_gen.rewrite_env(env_path, set_values={MASTER: "rotated-master", f"{MASTER}_PREVIOUS": "x"}, keys_changed=True)
    env_gen.rewrite_env(env_path, set_values={HASH: "1:AAAA,2:BBBB,3:EEEE"}, keys_changed=True)

    doc = json.loads(key_record.path_for(env_path).read_text(encoding="utf-8"))
    assert doc["keys"][MASTER] == key_record.fingerprint("rotated-master")
    assert set(doc["versions"][HASH]) == {"1", "2", "3"}
    assert key_record.state(env_path) == "fresh"
    # And the guard holds the new value from now on.
    with pytest.raises(KeyRecordError):
        env_gen.set_env_values(env_path, {MASTER: "master-value-0123456789abcdef"})


def test_a_restore_merge_keeps_every_recorded_version(tmp_path: Path) -> None:
    """``keep_after_restore``: the install's versions after the backup's; the record keeps them all."""
    env_path = _install(tmp_path)
    before = _env(env_path)
    env_path.write_text(ENV.replace("1:AAAA,2:BBBB", "1:AAAA"), encoding="utf-8")  # the backup's .env

    provenance_keys.keep_after_restore(env_path, before)

    assert _env(env_path)[HASH] == "1:AAAA,2:BBBB"
    versions = json.loads(key_record.path_for(env_path).read_text(encoding="utf-8"))["versions"][HASH]
    assert versions == {"1": key_record.fingerprint("AAAA"), "2": key_record.fingerprint("BBBB")}


def test_rotation_updates_the_record_through_the_allowed_writer(tmp_path: Path) -> None:
    from faden_cli.core import secret_rotation as rotation  # noqa: PLC0415

    env_path = _install(tmp_path)

    class Ops:
        def __init__(self) -> None:
            self.env_path = env_path

        def unhealthy(self, services: list[str]) -> list[str]:
            return []

        def backup(self) -> str:
            return "backup"

        def maintenance(self):  # noqa: ANN202
            from contextlib import nullcontext  # noqa: PLC0415

            return nullcontext()

        def restart(self, services: list[str]) -> bool:
            return True

        def wait_until_healthy(self) -> bool:
            return True

        def run_job(self, job: rotation.Job, *, skip_unreadable: bool) -> rotation.JobResult:
            return rotation.JobResult(ok=True)

    plan = rotation.make_plan(_env(env_path), [], ["chat"])
    rotation.rotate(Ops(), plan, new_key=lambda: "new-chat-key", say=lambda _line: None)

    assert _env(env_path)[CHAT] == "new-chat-key"
    keys = json.loads(key_record.path_for(env_path).read_text(encoding="utf-8"))["keys"]
    assert keys[CHAT] == key_record.fingerprint("new-chat-key")
    assert key_record.state(env_path) == "fresh"


# ── Without a record: today's first-creation paths (C12) ──────────


def test_an_install_from_0_4_without_pepper_or_provenance_keys_gets_them_and_then_its_record(tmp_path: Path) -> None:
    """0.4.2 and 0.4.3 have no pepper, 0.4.x no provenance keys; the upgrade creates them on purpose.

    Their ``.env`` holds the keys that seal data (tests/env_keys.py), without which the write stops.
    """
    env_path = _install(tmp_path, "POSTGRES_PASSWORD=pw\n" + DATA_KEY_LINES + "VERSION=0.4.3\n", record=False)

    env_gen.fill_required_env(env_path)
    done = provenance_keys.ensure(env_path.parent, env_path)

    env = _env(env_path)
    assert env[PEPPER] == DATA_KEYS[MASTER], "the machines' hashes were keyed with the master key: kept so"
    assert env[CHAT] == DATA_KEYS[CHAT]
    assert set(done.made) == set(provenance_keys.VERSIONED_KEYS) and done.issued == "there was none"
    assert key_record.state(env_path) == "missing", "nothing recorded before the key check"

    key_check.check_and_record(env_path, [])

    doc = json.loads(key_record.path_for(env_path).read_text(encoding="utf-8"))
    assert {MASTER, CHAT, PEPPER} <= set(doc["keys"])
    assert set(doc["versions"]) == set(provenance_keys.VERSIONED_KEYS)


# ── Placeholders (a later release's ``openbao:``) count as present ──


def test_a_placeholder_is_present_for_every_writer(tmp_path: Path) -> None:
    placeholder = f"openbao:faden/kv/core/keys/{MASTER}"
    env_path = _install(
        tmp_path,
        f"POSTGRES_PASSWORD=pw\n{MASTER}={placeholder}\n{CHAT}=openbao:faden/kv/core/keys/{CHAT}\n"
        f"LANGFUSE_SALT=salt\nLANGFUSE_ENCRYPTION_KEY={'ab' * 32}\n"
        f"{HASH}=openbao:faden/kv/core/keys/{HASH}\n"
        f"{provenance_keys.SIGNING_KEY}=openbao:faden/kv/core/keys/{provenance_keys.SIGNING_KEY}\n"
        f"{provenance_keys.SIGNING_CERTS}=openbao:faden/kv/core/keys/{provenance_keys.SIGNING_CERTS}\n",
    )

    env_gen.fill_required_env(env_path)
    env = _env(env_path)
    assert env[MASTER] == placeholder and env[CHAT].startswith("openbao:")
    assert provenance_keys.signer_due(env_path.parent, env) is None, "not due: kept in OpenBao"
    done = provenance_keys.ensure(env_path.parent, env_path)
    assert done.made == [provenance_keys.WATERMARK_KEYS] and not done.problems and done.issued is None
    assert _env(env_path)[HASH].startswith("openbao:"), "never parsed, merged or replaced"
    before = _env(env_path)
    env_path.write_text(env_path.read_text(encoding="utf-8").replace(f"{HASH}=openbao", f"{HASH}=x-openbao"),
                        encoding="utf-8")
    assert provenance_keys.keep_after_restore(env_path, before) == []
    rewritten = dict(env)
    env_gen.write_env_file(env_path, rewritten, preserve_secrets=True)
    assert _env(env_path)[MASTER] == placeholder


def test_a_placeholder_is_refused_by_the_rotation_and_shown_in_the_status(tmp_path: Path) -> None:
    from faden_cli.core import secret_rotation as rotation  # noqa: PLC0415

    env = {MASTER: f"openbao:faden/kv/core/keys/{MASTER}", CHAT: "chat"}
    with pytest.raises(rotation.RotationError, match=f"{MASTER} is kept in OpenBao"):
        rotation.make_plan(env, [], ["settings"])
    rotation.make_plan(env, [], ["chat"])  # the other key is not held there
    state = next(s for s in rotation.key_states(env, []) if s.scope.name == "settings")
    assert state.present and state.in_openbao


# ── Commands that write .env anew ─────────────────────────────────


def test_up_env_gen_refuses_on_a_recorded_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = _install(tmp_path)
    before = env_path.read_bytes()
    monkeypatch.setattr(
        up_module, "load_config", lambda: SimpleNamespace(install_dir=str(env_path.parent), profiles=[]),
    )

    result = CliRunner().invoke(up_module.up_cmd, ["--env-gen"])

    assert result.exit_code == 1
    assert "--env-gen writes .env anew" in result.output and MASTER in result.output
    assert env_path.read_bytes() == before


def test_deploy_force_env_refuses_on_a_recorded_install(tmp_path: Path) -> None:
    from faden_cli.commands import deploy  # noqa: PLC0415

    env_path = _install(tmp_path)
    (env_path.parent / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    before = env_path.read_bytes()

    result = CliRunner().invoke(deploy.deploy_cmd, [str(env_path.parent), "--force-env", "--skip-doctor", "-y"])

    assert result.exit_code == 1, result.output
    assert "--force-env writes .env anew" in result.output
    assert env_path.read_bytes() == before


def test_regeneration_is_allowed_without_a_record(tmp_path: Path) -> None:
    env_path = _install(tmp_path, record=False)
    key_record.refuse_regeneration(env_path, "--force-env", instead="")  # nothing raised


def test_a_missing_recorded_key_is_named_before_compose_starts(tmp_path: Path) -> None:
    env_path = _install(tmp_path)
    compose_file = env_path.parent / "docker-compose.yaml"
    compose_file.write_text("secrets:\n  k:\n    file: ./secrets/FADEN_GATEWAY_ENCRYPTION_KEY\n", encoding="utf-8")
    env_path.write_text(ENV.replace(f"{MASTER}=master-value-0123456789abcdef\n", ""), encoding="utf-8")
    ctx = compose.ComposeContext(compose_files=[compose_file], env_file=env_path, project_dir=env_path.parent)

    assert compose._missing_hint(ctx, [MASTER, "FADEN_MCP_ENCRYPTION_KEY"]).startswith(  # noqa: SLF001
        f"the key record lists {MASTER}"
    )
    assert "faden upgrade" in compose._missing_hint(ctx, ["FADEN_MCP_ENCRYPTION_KEY"])  # noqa: SLF001


# ── faden up writes a missing or stale record, once the keys open the data ──


def _up(env_path: Path, monkeypatch: pytest.MonkeyPatch, *args: str):  # noqa: ANN202
    ctx = compose.ComposeContext(env_file=env_path, project_dir=env_path.parent)
    monkeypatch.setattr(up_module, "load_config", lambda: SimpleNamespace(install_dir=str(env_path.parent), profiles=[]))
    monkeypatch.setattr(up_module, "build_context_from_config", lambda cfg: ctx)
    monkeypatch.setattr(up_module, "compose_up", lambda *a, **k: 0)
    monkeypatch.setattr(up_module, "report_inactive_modules", lambda ctx: None)
    monkeypatch.setattr(provenance_keys, "ensure_step", lambda *a, **k: None)
    return CliRunner().invoke(up_module.up_cmd, list(args))


def test_up_writes_the_record_an_install_lacks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = _install(tmp_path, record=False)
    result = _up(env_path, monkeypatch)
    assert result.exit_code == 0, result.output
    assert key_record.state(env_path) == "fresh"


def test_up_refuses_when_the_keys_do_not_open_the_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = _install(tmp_path)
    env_path.write_text(ENV.replace("chat-value", "typed-by-hand"), encoding="utf-8")  # stale now
    monkeypatch.setattr(key_check, "run", lambda *a, **k: key_check.Result(
        failed=[f"faden-gateway: {CHAT} does not open what it sealed (chat_message.content)"]))

    result = _up(env_path, monkeypatch)

    assert result.exit_code == 1
    assert "do not open the data they sealed" in result.output and ".env.bak" in result.output
    assert key_record.state(env_path) == "stale", "never written from keys that do not open the data"


def test_up_of_named_services_or_with_a_fresh_record_runs_no_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_path = _install(tmp_path)
    monkeypatch.setattr(key_check, "run", lambda *a, **k: pytest.fail("no key check"))
    assert _up(env_path, monkeypatch).exit_code == 0
    env_path.write_text(ENV + "# edited\n", encoding="utf-8")
    assert _up(env_path, monkeypatch, "faden-backend").exit_code == 0


def test_doctor_reports_the_record_the_keys_and_the_backup_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from faden_cli.commands import doctor  # noqa: PLC0415
    from faden_cli.core import settings  # noqa: PLC0415

    env_path = _install(tmp_path)
    cfg = SimpleNamespace(install_dir=str(env_path.parent), env_path=env_path, install_path=env_path.parent,
                          profiles=[])
    monkeypatch.setattr(settings, "load_config", lambda: cfg)

    assert doctor._keys_check(docker_running=True) is True  # noqa: SLF001
    out = " ".join(capsys.readouterr().out.split())
    assert "Key record (.faden-keys.json): written for the .env there is" in out
    assert "Keys open the stored data: faden-backend, faden-gateway" in out
    assert "Backups are not encrypted" in out

    monkeypatch.setattr(key_check, "run", lambda *a, **k: key_check.Result(failed=["faden-backend: K does not open"]))
    assert doctor._keys_check(docker_running=True) is False  # noqa: SLF001
    assert "K does not open" in capsys.readouterr().out
