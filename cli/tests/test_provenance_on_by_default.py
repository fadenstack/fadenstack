"""Provenance is on by default (decision D11): content the platform generates is marked as AI-generated.

``faden deploy`` switches it on for a new install, and ``faden upgrade`` for an existing one, unless an
administrator switched it off: ``faden module disable provenance`` says what that loses, asks, and records in
faden.yaml who did it and when. ``faden module enable provenance`` removes the record. ``faden doctor`` and
``faden status`` name marking that is off in .env without that record, and say how to settle it.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from env_keys import DATA_KEY_LINES

from faden_cli.commands import deploy, doctor
from faden_cli.commands import module as module_cmd
from faden_cli.commands import status as status_cmd
from faden_cli.commands import upgrade as upgrade_module
from faden_cli.core import bootstrap, clickhouse, compose, detect
from faden_cli.core.env_gen import read_env_file
from faden_cli.core.registry import MODULES
from faden_cli.core.settings import FadenConfig

TOKENS = MODULES["provenance"].service_token_keys
OFF = {"provenance": {"by": "ops", "at": "2026-10-01T09:00:00+00:00"}}


def _said(result: Any) -> str:
    """The command's output in one line: the console wraps long lines."""
    return " ".join(result.output.split())


# ── Deploy ────────────────────────────────────────────────────────


def test_a_new_install_runs_it() -> None:
    assert deploy.deploy_profiles(FadenConfig(), "") == {"provenance"}
    assert deploy.deploy_profiles(FadenConfig(), "pii") == {"pii", "provenance"}


def test_a_deploy_leaves_it_off_where_an_administrator_switched_it_off() -> None:
    cfg = FadenConfig(profiles=["mcp"], modules_switched_off=dict(OFF))
    assert deploy.deploy_profiles(cfg, "") == {"mcp"}
    assert cfg.modules_switched_off == OFF


def test_asked_for_by_name_it_runs_and_the_record_goes() -> None:
    cfg = FadenConfig(modules_switched_off=dict(OFF))
    assert deploy.deploy_profiles(cfg, "provenance") == {"provenance"}
    assert cfg.modules_switched_off == {}


def test_only_modules_on_by_default_are_switched_on() -> None:
    assert module_cmd.default_modules(FadenConfig()) == ["provenance"]
    assert module_cmd.default_modules(FadenConfig(profiles=["provenance"])) == []
    assert module_cmd.default_modules(FadenConfig(modules_switched_off=dict(OFF))) == []


# ── faden module disable / enable ────────────────────────────────


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An install with provenance on, and the config that points at it."""
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / ".env").write_text(
        "POSTGRES_PASSWORD=keep-me\nFADEN_GATEWAY_PROVENANCE_ENABLED=true\nFADEN_BACKEND_PROVENANCE_ENABLED=true\n",
        encoding="utf-8",
    )
    config = tmp_path / "faden.yaml"
    config.write_text(
        yaml.safe_dump({"install_dir": str(shared), "profiles": ["provenance"]}), encoding="utf-8",
    )
    monkeypatch.setenv("FADEN_CONFIG", str(config))
    monkeypatch.setattr(module_cmd.getpass, "getuser", lambda: "ops")
    return shared


def _config(install: Path) -> dict[str, Any]:
    return yaml.safe_load((install.parent / "faden.yaml").read_text(encoding="utf-8"))


def test_switching_it_off_warns_asks_and_records_who_and_when(install: Path) -> None:
    result = CliRunner().invoke(module_cmd.module_group, ["disable", "provenance"], input="y\n")

    assert result.exit_code == 0, result.output
    said = _said(result)
    assert "no longer be marked as AI-generated (EU AI Act Art. 50(2))" in said
    assert "Switch off provenance?" in said
    config = _config(install)
    assert config["profiles"] == []
    record = config["modules_switched_off"]["provenance"]
    assert record["by"] == "ops"
    assert datetime.fromisoformat(record["at"]).tzinfo is not None
    env = read_env_file(install / ".env")
    assert env["FADEN_GATEWAY_PROVENANCE_ENABLED"] == env["FADEN_BACKEND_PROVENANCE_ENABLED"] == "false"


def test_declined_nothing_changes(install: Path) -> None:
    before_env = (install / ".env").read_text(encoding="utf-8")

    result = CliRunner().invoke(module_cmd.module_group, ["disable", "pii", "provenance"], input="n\n")

    assert result.exit_code == 1
    assert _config(install)["profiles"] == ["provenance"]
    assert "modules_switched_off" not in _config(install)
    assert (install / ".env").read_text(encoding="utf-8") == before_env


def test_yes_switches_it_off_without_asking(install: Path) -> None:
    result = CliRunner().invoke(module_cmd.module_group, ["disable", "provenance", "--yes"])

    assert result.exit_code == 0, result.output
    assert "Art. 50(2)" in _said(result), "still said"
    assert "Switch off provenance?" not in _said(result)
    assert _config(install)["modules_switched_off"]["provenance"]["by"] == "ops"


def test_another_module_is_switched_off_without_a_question_or_a_record(install: Path) -> None:
    result = CliRunner().invoke(module_cmd.module_group, ["disable", "pii"])

    assert result.exit_code == 0, result.output
    assert "Switch off" not in _said(result)
    assert not _config(install).get("modules_switched_off")


def test_switching_it_on_again_removes_the_record(install: Path) -> None:
    CliRunner().invoke(module_cmd.module_group, ["disable", "provenance", "--yes"])
    listed = CliRunner().invoke(module_cmd.module_group, ["list"])
    assert "by ops" in _said(listed)

    result = CliRunner().invoke(module_cmd.module_group, ["enable", "provenance"])

    assert result.exit_code == 0, result.output
    config = _config(install)
    assert config["profiles"] == ["provenance"]
    assert config["modules_switched_off"] == {}
    assert read_env_file(install / ".env")["FADEN_GATEWAY_PROVENANCE_ENABLED"] == "true"


def test_without_a_login_name_the_account_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_name() -> str:
        raise OSError("no login name")

    monkeypatch.setattr(module_cmd.getpass, "getuser", no_name)
    monkeypatch.setenv("USERNAME", "svc-faden")
    assert module_cmd.record_switched_off(FadenConfig(), "provenance")["by"] == "svc-faden"


# ── faden doctor / faden status ──────────────────────────────────

UNRECORDED = "AI marking: off without a recorded decision"
FIX = (
    "To switch it on: faden module enable provenance, then faden up. "
    "To keep it off on record: faden module disable provenance."
)


def _env(install: Path, text: str) -> None:
    (install / ".env").write_text("POSTGRES_PASSWORD=keep-me\n" + text, encoding="utf-8")


def _doctor_marking(capsys: pytest.CaptureFixture[str]) -> tuple[bool, str]:
    ok = doctor._marking_check()  # noqa: SLF001
    return ok, " ".join(capsys.readouterr().out.split())


def test_doctor_says_marking_is_switched_on(install: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ok, said = _doctor_marking(capsys)
    assert ok
    assert "AI marking: switched on in .env" in said


@pytest.mark.parametrize("value", ['"true"', "TRUE", "1", "yes", "on"])
def test_a_value_the_services_read_as_true_is_on(
    install: Path, capsys: pytest.CaptureFixture[str], value: str,
) -> None:
    _env(install, f"FADEN_GATEWAY_PROVENANCE_ENABLED={value}\nFADEN_BACKEND_PROVENANCE_ENABLED=true\n")
    assert _doctor_marking(capsys) == (True, "✓ AI marking: switched on in .env")


@pytest.mark.parametrize(
    ("text", "named"),
    [
        ("FADEN_GATEWAY_PROVENANCE_ENABLED=false\nFADEN_BACKEND_PROVENANCE_ENABLED=true\n",
         "FADEN_GATEWAY_PROVENANCE_ENABLED=false in .env"),
        ("FADEN_GATEWAY_PROVENANCE_ENABLED=true\n", "FADEN_BACKEND_PROVENANCE_ENABLED missing in .env"),
        ("", "FADEN_GATEWAY_PROVENANCE_ENABLED missing, FADEN_BACKEND_PROVENANCE_ENABLED missing in .env"),
        ("FADEN_GATEWAY_PROVENANCE_ENABLED=0\nFADEN_BACKEND_PROVENANCE_ENABLED=\n",
         "FADEN_GATEWAY_PROVENANCE_ENABLED=0, FADEN_BACKEND_PROVENANCE_ENABLED missing in .env"),
    ],
)
def test_doctor_names_marking_off_without_a_recorded_decision(
    install: Path, capsys: pytest.CaptureFixture[str], text: str, named: str,
) -> None:
    _env(install, text)

    ok, said = _doctor_marking(capsys)

    assert not ok
    assert UNRECORDED in said
    assert named in said
    assert FIX in said


def test_a_recorded_switch_off_is_a_plain_note_with_who_and_when(
    install: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert CliRunner().invoke(module_cmd.module_group, ["disable", "provenance", "--yes"]).exit_code == 0
    at = _config(install)["modules_switched_off"]["provenance"]["at"]
    capsys.readouterr()

    ok, said = _doctor_marking(capsys)

    assert ok
    assert f"i AI marking: off in .env, switched off by ops at {at} (faden.yaml)." in said
    assert "faden module enable provenance switches it on again" in said
    assert UNRECORDED not in said


def test_without_an_install_doctor_says_nothing_about_marking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FADEN_CONFIG", str(tmp_path / "faden.yaml"))
    assert _doctor_marking(capsys) == (True, "")


def test_doctor_s_verdict_counts_it(install: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report = detect.SystemReport(
        os=detect.OSInfo(system="Linux", release="6", version="", machine="x86_64"),
        docker=detect.DockerInfo(installed=True, version="29", compose_installed=True,
                                 compose_version="5", daemon_running=True),
        gpu=detect.GpuInfo(),
        ram=detect.RamInfo(total_gb=16, available_gb=8, used_pct=50.0),
        disk=detect.DiskInfo(path="/", total_gb=100, free_gb=50, used_pct=50.0),
        ports=[],
        tools=[],
    )
    monkeypatch.setattr(doctor, "full_report", lambda **k: report)
    monkeypatch.setattr(doctor, "_install_compose", lambda: (None, None))
    for check in ("_https_check", "_release_check"):
        monkeypatch.setattr(doctor, check, lambda: None)
    monkeypatch.setattr(doctor, "_keys_check", lambda **k: True)

    def verdict() -> str:
        return _said(CliRunner().invoke(doctor.doctor_cmd, ["--no-ports"], obj={}))

    assert "All core prerequisites met" in verdict()
    _env(install, "FADEN_GATEWAY_PROVENANCE_ENABLED=false\nFADEN_BACKEND_PROVENANCE_ENABLED=false\n")
    assert "Some prerequisites are missing" in verdict()
    CliRunner().invoke(module_cmd.module_group, ["disable", "provenance", "--yes"])
    assert "All core prerequisites met" in verdict()


@pytest.fixture
def no_services(monkeypatch: pytest.MonkeyPatch) -> None:
    """Docker answered for ``faden status``: no service running."""
    monkeypatch.setattr(status_cmd, "build_context_from_config", lambda cfg: None)
    monkeypatch.setattr(status_cmd, "compose_ps", lambda ctx: [])


def test_status_names_marking_off_without_a_recorded_decision(install: Path, no_services: None) -> None:
    _env(install, "FADEN_GATEWAY_PROVENANCE_ENABLED=false\nFADEN_BACKEND_PROVENANCE_ENABLED=false\n")

    said = _said(CliRunner().invoke(status_cmd.status_cmd, []))

    assert "No running services found." in said
    assert UNRECORDED in said
    assert FIX in said


def test_status_says_nothing_while_marking_is_on(install: Path, no_services: None) -> None:
    assert "AI marking" not in _said(CliRunner().invoke(status_cmd.status_cmd, []))


def test_status_shows_a_recorded_switch_off_as_a_note(install: Path, no_services: None) -> None:
    CliRunner().invoke(module_cmd.module_group, ["disable", "provenance", "--yes"])

    said = _said(CliRunner().invoke(status_cmd.status_cmd, []))

    assert "AI marking: off in .env, switched off by ops at" in said
    assert UNRECORDED not in said


def test_status_json_keeps_stdout_json_and_warns_on_stderr(install: Path, no_services: None) -> None:
    _env(install, "FADEN_BACKEND_PROVENANCE_ENABLED=true\n")

    result = CliRunner().invoke(status_cmd.status_cmd, ["--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == []
    assert UNRECORDED in " ".join(result.stderr.split())


# ── Upgrade ───────────────────────────────────────────────────────


@pytest.fixture
def older_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An install from before provenance, and an upgrade that reaches no Docker."""
    shared = tmp_path / "shared"
    (shared / "rabbitmq").mkdir(parents=True)
    (shared / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (shared / ".env").write_text(
        "RABBITMQ_ADMIN_USER=admin\nRABBITMQ_ADMIN_PASS=adminpw\nRABBITMQ_BACKEND_PASS=backendpw\n"
        "RABBITMQ_API_PASS=apipw\n" + DATA_KEY_LINES,
        encoding="utf-8",
    )
    config = tmp_path / "faden.yaml"
    config.write_text(
        f"version: 1\ninstall_dir: {shared.as_posix()}\ncompose_file: docker-compose.yaml\nprofiles: [mcp]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FADEN_CONFIG", str(config))
    monkeypatch.setattr(compose, "has_nvidia_gpu", lambda: False)
    monkeypatch.setattr(compose, "foreign_containers", lambda ctx: [])
    monkeypatch.setattr(upgrade_module, "compose_up", lambda *a, **k: 0)
    monkeypatch.setattr(clickhouse, "drop_stale_logs", lambda ctx: [])
    monkeypatch.setattr(bootstrap, "wait_for_backend", lambda *a, **k: True)
    monkeypatch.setattr(deploy, "_sync_postgres_password", lambda *a, **k: None)
    monkeypatch.setattr(deploy, "retire_fixed_logins", lambda *a, **k: [])
    return shared


def _upgrade(*extra: str) -> Any:
    flags = ["-y", "--no-backup", "--no-build", "--skip-doctor", *extra]
    return CliRunner().invoke(upgrade_module.upgrade_cmd, flags)


def test_an_upgrade_switches_it_on(older_install: Path) -> None:
    shared = older_install

    result = _upgrade()

    assert result.exit_code == 0, result.output
    assert "Switched on provenance" in _said(result)
    assert _config(shared)["profiles"] == ["mcp", "provenance"]
    env = read_env_file(shared / ".env")
    assert env["FADEN_GATEWAY_PROVENANCE_ENABLED"] == env["FADEN_BACKEND_PROVENANCE_ENABLED"] == "true"
    assert env["FADEN_PROVENANCE_SERVICE_TOKEN"]
    assert len({env[key] for key in TOKENS}) == 1, "one token on all three sides"
    assert env["RABBITMQ_API_PASS"] == "apipw", "the rest of .env is kept"


def test_an_upgrade_leaves_it_off_where_an_administrator_switched_it_off(older_install: Path) -> None:
    shared = older_install
    config = shared.parent / "faden.yaml"
    config.write_text(config.read_text(encoding="utf-8") + yaml.safe_dump({"modules_switched_off": OFF}),
                      encoding="utf-8")

    result = _upgrade()

    assert result.exit_code == 0, result.output
    assert _config(shared)["profiles"] == ["mcp"]
    assert _config(shared)["modules_switched_off"] == OFF
    env = read_env_file(shared / ".env")
    assert env.get("FADEN_GATEWAY_PROVENANCE_ENABLED") != "true"
    assert env["FADEN_PROVENANCE_SERVICE_TOKEN"], "the compose file asks for its token all the same"


def test_a_dry_run_says_it_would_switch_it_on_and_changes_nothing(older_install: Path) -> None:
    shared = older_install
    before = (shared / ".env").read_text(encoding="utf-8")

    result = _upgrade("--dry-run")

    assert result.exit_code == 0, result.output
    assert "Switched on: provenance (on by default)" in _said(result)
    assert _config(shared)["profiles"] == ["mcp"]
    assert (shared / ".env").read_text(encoding="utf-8") == before

