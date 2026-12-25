"""``faden upgrade`` in OpenBao plan 16, R0.

- The backup key is made before the pre-upgrade backup, so the backup that going back restores is encrypted;
  unattended (``-y``) its recovery key stays on the server with a warning and the upgrade goes on (D48).
- The health gate fails the upgrade (exit 1) with the steps to go back, where it used to warn and say
  "Upgrade complete": the backend not healthy, the services not up, or a key that does not open its data.
- A passing key check writes the key record; a key the record lists but ``.env`` lacks stops the upgrade
  before its backup, and a 0.4.x install without a pepper or provenance keys still upgrades (C12).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli.commands import upgrade as upgrade_module
from faden_cli.core import backup_key, bootstrap, bundle, clickhouse, compose, key_check, key_record

from env_keys import DATA_KEY_LINES, DATA_KEYS

ENV = (
    "VERSION=0.7.1\nPOSTGRES_PASSWORD=pw\nRABBITMQ_ADMIN_USER=admin\nRABBITMQ_ADMIN_PASS=a\n"
    "RABBITMQ_BACKEND_PASS=b\nRABBITMQ_API_PASS=c\n" + DATA_KEY_LINES
)


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A release install of 0.7.1 whose Docker is answered here; ``state.backups`` holds what each backup saw."""
    shared = tmp_path / "shared"
    (shared / "rabbitmq").mkdir(parents=True)
    (shared / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (shared / ".env").write_text(ENV, encoding="utf-8")
    (shared / bundle.MARKER).write_text('{"version": "0.7.1"}\n', encoding="utf-8")
    config = tmp_path / "faden.yaml"
    config.write_text(f"version: 1\ninstall_dir: {shared.as_posix()}\ncompose_file: docker-compose.yaml\n",
                      encoding="utf-8")
    monkeypatch.setenv("FADEN_CONFIG", str(config))
    state = SimpleNamespace(shared=shared, env=shared / ".env", backups=[], healthy=True, up_rc=0)

    def create_backup(ctx: object, *, output_dir: Path, kind: str, **_: Any) -> SimpleNamespace:
        state.backups.append({"encrypted_to": backup_key.recipient(shared) is not None, "kind": kind})
        folder = output_dir / "20261201T120000Z"
        folder.mkdir(parents=True)
        return SimpleNamespace(ok=True, errors=[], backup_dir=folder)

    monkeypatch.setattr(upgrade_module, "create_backup", create_backup)
    monkeypatch.setattr(upgrade_module, "unpack", lambda d: [])
    monkeypatch.setattr(upgrade_module, "accept_preview", lambda *a, **k: None)
    monkeypatch.setattr(upgrade_module, "_required_first", lambda release: None)
    monkeypatch.setattr(compose, "has_nvidia_gpu", lambda: False)
    monkeypatch.setattr(compose, "foreign_containers", lambda ctx: [])
    monkeypatch.setattr(compose, "pull", lambda ctx: 0)
    monkeypatch.setattr(compose, "service_names", lambda ctx: [])
    # PostgreSQL starts for the key check; up_rc is what the restart of the services after it returns.
    monkeypatch.setattr(
        upgrade_module, "compose_up", lambda *a, **k: 0 if k.get("services") == ["postgres"] else state.up_rc,
    )
    monkeypatch.setattr(clickhouse, "drop_stale_logs", lambda ctx: [])
    monkeypatch.setattr(bootstrap, "wait_for_backend", lambda *a, **k: state.healthy)
    from faden_cli.commands import deploy, up  # noqa: PLC0415

    monkeypatch.setattr(deploy, "_sync_postgres_password", lambda *a, **k: None)
    monkeypatch.setattr(deploy, "retire_fixed_logins", lambda *a, **k: [])
    monkeypatch.setattr(up, "_not_healthy", lambda ctx: ["faden-backend (unhealthy)"])
    return state


def _text(result: Any) -> str:
    return " ".join(result.output.split())


def test_unattended_the_backup_key_is_made_before_the_backup_and_its_recovery_key_waits(
    install: SimpleNamespace,
) -> None:
    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    assert result.exit_code == 0, result.output
    assert install.backups == [{"encrypted_to": True, "kind": "upgrade"}], "the upgrade's backup is encrypted"
    assert backup_key.pending(install.shared) is not None, "the recovery key stays on the server (D48)"
    assert "faden backup key confirm" in _text(result)
    assert "Upgrade complete." in _text(result)


def test_at_the_terminal_the_recovery_key_is_kept_off_the_server_first(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    shown: list[str] = []
    monkeypatch.setattr(backup_key, "ceremony", lambda key, install_dir, write_to=None: shown.append(key.id))

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["--no-build", "--skip-doctor"], input="y\ny\n\n")

    assert result.exit_code == 0, result.output
    assert len(shown) == 1 and backup_key.pending(install.shared) is None
    assert install.backups[0]["encrypted_to"]


def test_at_the_terminal_a_no_still_encrypts_the_backup(install: SimpleNamespace) -> None:
    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["--no-build", "--skip-doctor"], input="y\nn\n\n")

    assert result.exit_code == 0, result.output
    assert install.backups[0]["encrypted_to"] and backup_key.pending(install.shared) is not None


def test_an_install_with_a_key_is_not_asked_again(install: SimpleNamespace) -> None:
    backup_key.create(install.shared, unattended=True)
    backup_key.pending(install.shared).unlink()  # type: ignore[union-attr]
    public = (install.shared / backup_key.PUBLIC_FILE).read_bytes()

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    assert result.exit_code == 0 and (install.shared / backup_key.PUBLIC_FILE).read_bytes() == public


def test_a_passing_upgrade_writes_the_key_record(install: SimpleNamespace) -> None:
    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    assert result.exit_code == 0, result.output
    assert key_record.state(install.env) == "fresh"
    assert "the key record is up to date" in _text(result)


@pytest.mark.parametrize(
    ("break_it", "said"),
    [
        (lambda s, mp: setattr(s, "healthy", False), "The backend did not become healthy within 120 s"),
        (lambda s, mp: setattr(s, "up_rc", 1), "docker compose up failed (exit code 1): faden-backend (unhealthy)"),
        (
            lambda s, mp: mp.setattr(key_check, "run", lambda *a, **k: key_check.Result(
                failed=["faden-backend: FADEN_BACKEND_SETTINGS_MASTER_KEY does not open what it sealed (x.y)"])),
            "The keys in .env do not open the data they sealed",
        ),
    ],
    ids=["backend-unhealthy", "compose-up-failed", "key-check-failed"],
)
def test_the_health_gate_fails_the_upgrade_with_the_steps_to_go_back(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, break_it: Any, said: str,
) -> None:
    from faden_cli.core import update_check  # noqa: PLC0415

    monkeypatch.setattr(update_check, "installer", lambda: "pipx")
    break_it(install, monkeypatch)

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    text = _text(result)
    assert result.exit_code == 1, result.output
    assert said in text
    assert "Upgrade complete" not in text
    assert "To go back to 0.7.1, restore the upgrade's backup with this faden, then install 0.7.1's" in text
    # This faden's restore first (it names 0.7.1 in the release marker again), then the older faden and its deploy.
    flat = "".join(result.output.split())
    restore_at = flat.index(f"fadenrestore{install.shared / 'backups' / '20261201T120000Z'}")
    pipx_at = flat.index("pipxinstall--forcefadenstack==0.7.1", restore_at)
    assert flat.index("fadendeploy", pipx_at) > pipx_at
    assert key_record.state(install.env) == "missing", "no record from a failed gate"


def test_a_recorded_key_missing_from_env_stops_the_upgrade_before_its_backup(install: SimpleNamespace) -> None:
    """15 V0b through the upgrade: nothing generated, no backup, no change.

    The pepper: a sealing key's line lost stops the upgrade before the record is read (``DataKeysLost``).
    """
    install.env.write_text(ENV + "FADEN_BACKEND_CREDENTIAL_PEPPER=pepper\n", encoding="utf-8")
    key_record.save_from_env(install.env)
    install.env.write_text(ENV, encoding="utf-8")  # the pepper's line deleted by hand
    before = install.env.read_bytes()

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    assert result.exit_code == 1
    assert "create FADEN_BACKEND_CREDENTIAL_PEPPER, which the key record lists but .env lacks" in _text(result)
    assert install.backups == [] and install.env.read_bytes() == before


def test_with_mcp_off_a_recorded_mcp_key_missing_from_env_stops_the_upgrade(install: SimpleNamespace) -> None:
    """Help, Upgrading, step 5: with MCP off, a missing MCP key is made new only while the key record does not list
    it. Once it does, the write is refused (key_record.guard) and ``.env`` stays as it was."""
    key_record.save_from_env(install.env)
    install.env.write_text(
        "".join(line for line in ENV.splitlines(keepends=True) if not line.startswith("FADEN_MCP_ENCRYPTION_KEY=")),
        encoding="utf-8",
    )
    before = install.env.read_bytes()

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    assert result.exit_code == 1
    assert "FADEN_MCP_ENCRYPTION_KEY, which the key record lists but .env lacks" in _text(result)
    assert install.backups == [] and install.env.read_bytes() == before


def test_a_retention_loki_cannot_keep_stops_the_upgrade_before_anything(install: SimpleNamespace) -> None:
    """0 typed into .env by hand would keep every log for ever; a word would stop Loki after the upgrade."""
    install.env.write_text(ENV + "FADEN_LOG_RETENTION_DAYS=0\n", encoding="utf-8")
    before = install.env.read_bytes()

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    assert result.exit_code == 1
    assert "FADEN_LOG_RETENTION_DAYS='0' in .env is not a whole number of days" in _text(result)
    assert install.backups == [] and install.env.read_bytes() == before


def test_an_install_from_0_4_without_pepper_or_provenance_keys_upgrades(install: SimpleNamespace) -> None:
    """C12: 0.7.x upgrades from 0.4.0; 0.4.2 and 0.4.3 have no pepper, 0.4.x no provenance keys."""
    install.env.write_text(ENV.replace("VERSION=0.7.1", "VERSION=0.4.3"), encoding="utf-8")
    (install.shared / bundle.MARKER).write_text('{"version": "0.4.3"}\n', encoding="utf-8")

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    assert result.exit_code == 0, result.output
    env = dict(line.split("=", 1) for line in install.env.read_text(encoding="utf-8").splitlines()
               if "=" in line and not line.startswith("#"))
    assert env["FADEN_BACKEND_CREDENTIAL_PEPPER"] == DATA_KEYS["FADEN_BACKEND_SETTINGS_MASTER_KEY"], (
        "the machines' hashes stay valid"
    )
    assert env["FADEN_PROVENANCE_HASH_KEYS"].startswith("1:") and env["FADEN_PROVENANCE_WATERMARK_KEYS"]
    record = key_record.load(install.env)
    assert record is not None and key_record.state(install.env) == "fresh"
    assert {"FADEN_BACKEND_SETTINGS_MASTER_KEY", "FADEN_BACKEND_CREDENTIAL_PEPPER"} <= set(record.keys)
    assert set(record.versions) == {"FADEN_PROVENANCE_HASH_KEYS", "FADEN_PROVENANCE_WATERMARK_KEYS"}
