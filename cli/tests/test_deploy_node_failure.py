"""A local node whose agent does not install leaves the deploy's later steps in place.

The server is up by step 8: its nightly backups, the console's chat retention and the backup key are set up
all the same, and only then does the deploy end as failed (exit code 1), without "Deployment complete".
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli.commands import deploy
from faden_cli.core import bootstrap, compose, local_node, schedule, tls


@pytest.fixture
def deployable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, list[str]]:
    """A checkout's shared/ to deploy, a deploy that reaches no Docker and no backend, and its late steps."""
    from faden_cli.commands import ports as ports_cmd  # noqa: PLC0415
    from faden_cli.commands import runtime_images as runtime_images_cmd  # noqa: PLC0415
    from faden_cli.core import backup_key, chat_retention  # noqa: PLC0415

    workspace = tmp_path / "ws"
    (workspace / "shared").mkdir(parents=True)
    (workspace / "shared" / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    monkeypatch.setenv("FADEN_CONFIG", str(tmp_path / "faden.yaml"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(tls, "machine_names", lambda: ["localhost", "127.0.0.1", "::1"])
    monkeypatch.setattr(ports_cmd, "port_conflicts", lambda *a, **k: [])
    monkeypatch.setattr(compose, "has_nvidia_gpu", lambda: False)
    monkeypatch.setattr(compose, "pull", lambda *a, **k: 0)
    monkeypatch.setattr(compose, "report_inactive_modules", lambda ctx: None)
    monkeypatch.setattr(deploy, "compose_up", lambda *a, **k: 0)
    monkeypatch.setattr(deploy, "_sync_postgres_password", lambda *a, **k: None)
    monkeypatch.setattr(deploy, "retire_fixed_logins", lambda *a, **k: [])
    monkeypatch.setattr(bootstrap, "wait_for_backend", lambda *a, **k: False)
    monkeypatch.setattr(runtime_images_cmd, "run_step", lambda *a, **k: True)
    monkeypatch.setattr(deploy, "_login_for_api_token", lambda *a, **k: None)
    late: list[str] = []
    monkeypatch.setattr(schedule, "available", lambda: late.append("backups") or False)
    monkeypatch.setattr(chat_retention, "apply_retention", lambda days: late.append("retention"))
    monkeypatch.setattr(backup_key, "key_step", lambda *a, **k: late.append("backup key"))
    return workspace, late


def _deploy(workspace: Path) -> Any:
    return CliRunner().invoke(deploy.deploy_cmd, [
        str(workspace), "-y", "--skip-doctor", "--tls", "off", "--no-update-check",
        "--chat-retention-days", "30", "--runtime-images", "none",
        "--http-port", "8080", "--https-port", "8443", "--local-node",
    ])


def _said(result: Any) -> str:
    return " ".join(result.output.split())


def test_a_failed_agent_still_gets_the_backups_and_the_backup_key(
    deployable: tuple[Path, list[str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, late = deployable
    monkeypatch.setattr(local_node, "provision_local_node_agent", lambda **_k: False)

    result = _deploy(workspace)

    assert result.exit_code == 1, result.output
    assert list(dict.fromkeys(late)) == ["backups", "retention", "backup key"]
    said = _said(result)
    assert "Deployment complete" not in said
    assert "The server is deployed; installing the agent on the machine failed." in said
    assert said.rstrip().endswith("Local-node provisioning failed: see step 8 above.")


def test_an_installed_agent_completes_the_deploy(
    deployable: tuple[Path, list[str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, late = deployable
    monkeypatch.setattr(local_node, "provision_local_node_agent", lambda **_k: True)

    result = _deploy(workspace)

    assert result.exit_code == 0, result.output
    assert list(dict.fromkeys(late)) == ["backups", "retention", "backup key"]
    assert "Deployment complete" in _said(result)
