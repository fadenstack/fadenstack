"""``faden deploy --local-node``: the enrolment token for the machine, and an agent that does not install.

Without a token given, one is made with the API token of the setup that just ran. Without a setup, or when
its token makes none, the administrator signs in with the password the setup saved, and is asked only when
that does not work. A refused sign-in names
the backend's error code, never the e-mail or the password.

A local node whose agent does not install leaves the deploy's later steps in place. The server is up by step
8: its nightly backups, the console's chat retention and the backup key are set up all the same, and only then
does the deploy end as failed (exit code 1), without "Deployment complete".
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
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


# ── the enrolment token ───────────────────────────────────────────


@pytest.fixture
def enrolled(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The API tokens the enrolment tokens are made with; the agent installs."""
    made: list[str] = []
    monkeypatch.setattr(
        local_node, "create_enrollment_token", lambda _url, api, **_k: made.append(api) or "enrol",
    )
    monkeypatch.setattr(local_node, "provision_local_node_agent", lambda **_k: True)
    return made


def _never(*_a: Any, **_k: Any) -> Any:
    pytest.fail("not to be called here")


def test_a_fresh_deploy_makes_the_token_with_the_setups_own(
    deployable: tuple[Path, list[str]], enrolled: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_cli.core import key_check, langfuse_login  # noqa: PLC0415

    workspace, _late = deployable
    monkeypatch.setattr(bootstrap, "wait_for_backend", lambda *a, **k: True)
    monkeypatch.setattr(key_check, "step", lambda *a, **k: True)
    setup = {"email": "admin@localhost", "password": "generated", "api_token": "api-setup"}
    monkeypatch.setattr(bootstrap, "bootstrap_interactive", lambda *a, **k: setup)
    monkeypatch.setattr(compose, "up", lambda *a, **k: 0)
    monkeypatch.setattr(langfuse_login, "announce", lambda *a, **k: None)
    monkeypatch.setattr(langfuse_login, "report_first_user", lambda *a, **k: None)
    monkeypatch.setattr(bootstrap, "sign_in_with_saved_credentials", _never)
    monkeypatch.setattr(deploy, "_login_for_api_token", _never)

    result = _deploy(workspace)

    assert result.exit_code == 0, result.output
    assert enrolled == ["api-setup"]


def test_a_setup_token_that_makes_none_is_followed_by_a_sign_in(
    deployable: tuple[Path, list[str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_cli.core import key_check, langfuse_login  # noqa: PLC0415

    workspace, _late = deployable
    monkeypatch.setattr(bootstrap, "wait_for_backend", lambda *a, **k: True)
    monkeypatch.setattr(key_check, "step", lambda *a, **k: True)
    setup = {"email": "admin@localhost", "password": "generated", "api_token": "api-setup"}
    monkeypatch.setattr(bootstrap, "bootstrap_interactive", lambda *a, **k: setup)
    monkeypatch.setattr(compose, "up", lambda *a, **k: 0)
    monkeypatch.setattr(langfuse_login, "announce", lambda *a, **k: None)
    monkeypatch.setattr(langfuse_login, "report_first_user", lambda *a, **k: None)
    tried: list[str] = []
    monkeypatch.setattr(
        local_node, "create_enrollment_token",
        lambda _url, api, **_k: tried.append(api) or ("enrol" if api == "api-saved" else None),
    )
    monkeypatch.setattr(local_node, "provision_local_node_agent", lambda **_k: True)
    monkeypatch.setattr(bootstrap, "sign_in_with_saved_credentials", lambda *_a: "api-saved")
    monkeypatch.setattr(deploy, "_login_for_api_token", _never)

    result = _deploy(workspace)

    assert result.exit_code == 0, result.output
    assert tried == ["api-setup", "api-saved"]


def test_a_later_deploy_signs_in_with_the_saved_password_before_asking(
    deployable: tuple[Path, list[str]], enrolled: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, _late = deployable
    asked_in: list[Path] = []
    monkeypatch.setattr(
        bootstrap, "sign_in_with_saved_credentials",
        lambda _url, directory: asked_in.append(directory) or "api-saved",
    )
    monkeypatch.setattr(deploy, "_login_for_api_token", _never)

    result = _deploy(workspace)

    assert result.exit_code == 0, result.output
    assert asked_in == [workspace / "shared"]
    assert enrolled == ["api-saved"]


def test_without_a_saved_password_the_administrator_is_asked(
    deployable: tuple[Path, list[str]], enrolled: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace, _late = deployable
    monkeypatch.setattr(bootstrap, "sign_in_with_saved_credentials", lambda *_a: None)
    asked: list[str] = []
    monkeypatch.setattr(
        deploy, "_login_for_api_token", lambda _url, email, *_install: asked.append(email) or "api-typed",
    )

    result = _deploy(workspace)

    assert result.exit_code == 0, result.output
    assert len(asked) == 1
    assert enrolled == ["api-typed"]


class _Answer:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self._body = status, body

    def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


REFUSALS = [
    (400, {"detail": "LOGIN_BAD_CREDENTIALS"}, "HTTP 400: LOGIN_BAD_CREDENTIALS"),
    (422, {"detail": [{"loc": ["body", "password"], "input": "s3cret-typed"}]}, "HTTP 422"),
    (400, {"detail": "admin@example.org s3cret-typed"}, "HTTP 400"),
    (502, ValueError("not JSON"), "HTTP 502"),
]


@pytest.mark.parametrize(("status", "body", "shown"), REFUSALS)
def test_a_refused_login_names_the_backends_code_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    *, status: int, body: Any, shown: str,
) -> None:
    monkeypatch.setattr("click.prompt", lambda *_a, **_k: "s3cret-typed")
    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: _Answer(status, body))
    assert deploy._login_for_api_token("http://localhost", "admin@example.org") is None  # noqa: SLF001
    out = " ".join(capsys.readouterr().out.split())
    assert f"Login failed ({shown})" in out
    assert "s3cret-typed" not in out
    assert "admin@example.org" not in out


@pytest.mark.parametrize(("status", "body", "shown"), REFUSALS)
def test_a_refused_saved_sign_in_names_the_backends_code_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
    *, status: int, body: Any, shown: str,
) -> None:
    saved = "ADMIN_EMAIL=admin@example.org\nADMIN_PASSWORD=s3cret-typed\n"
    (tmp_path / ".bootstrap-credentials").write_text(saved, encoding="utf-8")
    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: _Answer(status, body))
    assert bootstrap.sign_in_with_saved_credentials("http://localhost", tmp_path) is None
    out = " ".join(capsys.readouterr().out.split())
    assert f"Signing in with the saved credentials failed ({shown})." in out
    assert "s3cret-typed" not in out
    assert "admin@example.org" not in out
