"""``faden deploy`` with HTTPS off: it names the credentials that go to the console over plain HTTP.

console_url falls back to http://localhost without the install's certificate. Before deploy sends the first
administrator's password or signs in for the local node's enrolment token, it says so, with how to switch
HTTPS on. Nothing is said with HTTPS on, or when nothing of that kind is sent.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from test_deploy_local_node import deployable  # noqa: F401  (the fixture)

from faden_cli.commands import deploy
from faden_cli.core import bootstrap, local_node

NOTICE = "HTTPS is off:"


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """A console that answers, whose keys pass; its one entry says whether it has an administrator."""
    from faden_cli.core import key_check  # noqa: PLC0415

    has_admin = [False]
    monkeypatch.setattr(bootstrap, "wait_for_backend", lambda *a, **k: True)
    monkeypatch.setattr(key_check, "step", lambda *a, **k: True)
    monkeypatch.setattr(bootstrap, "check_needs_bootstrap", lambda *_a, **_k: not has_admin[0])
    monkeypatch.setattr(bootstrap, "bootstrap_interactive", lambda *a, **k: None)
    monkeypatch.setattr(bootstrap, "sign_in_with_saved_credentials", lambda *_a: None)
    monkeypatch.setattr(local_node, "provision_local_node_agent", lambda **_k: True)
    return has_admin


def _deploy(workspace: Path, *extra: str, tls: str = "off") -> Any:
    return CliRunner().invoke(deploy.deploy_cmd, [
        str(workspace), "-y", "--skip-doctor", "--tls", tls, "--no-update-check",
        "--chat-retention-days", "30", "--runtime-images", "none",
        "--http-port", "8080", "--https-port", "8443", *extra,
    ])


def _said(result: Any) -> str:
    return " ".join(result.output.split())


def test_the_first_administrators_password_over_plain_http_is_named(
    deployable: tuple[Path, list[str]], console: list[bool],  # noqa: F811
) -> None:
    workspace, _late = deployable

    result = _deploy(workspace)

    assert result.exit_code == 0, result.output
    said = _said(result)
    assert (
        "HTTPS is off: this deploy exchanges the first administrator's password with http://localhost:8080"
        " unencrypted, on this machine only. faden tls generate switches HTTPS on."
    ) in said


def test_the_local_nodes_sign_in_over_plain_http_is_named(
    deployable: tuple[Path, list[str]], console: list[bool],  # noqa: F811
) -> None:
    workspace, _late = deployable
    console[0] = True

    result = _deploy(workspace, "--local-node")

    said = _said(result)
    enrolment = "the API token or sign-in for the local node's enrolment token"
    assert f"{NOTICE} this deploy exchanges {enrolment} with http://localhost:8080" in said
    assert "first administrator" not in said


def test_the_local_nodes_sign_in_is_named_when_the_console_did_not_answer(
    deployable: tuple[Path, list[str]], console: list[bool], monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    workspace, _late = deployable
    monkeypatch.setattr(bootstrap, "wait_for_backend", lambda *a, **k: False)

    said = _said(_deploy(workspace, "--local-node"))

    enrolment = "the API token or sign-in for the local node's enrolment token"
    assert f"{NOTICE} this deploy exchanges {enrolment} with http://localhost:8080" in said


def test_a_given_enrolment_token_needs_no_sign_in_and_is_not_named(
    deployable: tuple[Path, list[str]], console: list[bool],  # noqa: F811
) -> None:
    workspace, _late = deployable
    console[0] = True

    said = _said(_deploy(workspace, "--local-node", "--local-node-enrollment-token", "enrol-given"))

    assert NOTICE not in said


def test_nothing_is_named_when_nothing_of_the_kind_is_sent(
    deployable: tuple[Path, list[str]], console: list[bool],  # noqa: F811
) -> None:
    workspace, _late = deployable
    console[0] = True

    result = _deploy(workspace)

    assert result.exit_code == 0, result.output
    assert NOTICE not in _said(result)


def test_nothing_is_named_with_https_on(
    deployable: tuple[Path, list[str]], console: list[bool],  # noqa: F811
) -> None:
    workspace, _late = deployable

    result = _deploy(workspace, "--local-node", tls="generate")

    assert NOTICE not in _said(result)
