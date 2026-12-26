"""A backup reads the migration heads of the modules this install runs, and never pulls an image for it."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from types import SimpleNamespace

import pytest

from faden_cli.core import backup
from faden_cli.core.compose import ComposeContext


class FakeDocker:
    def __init__(self, services: str | None) -> None:
        self.services = services
        self.runs: list[list[str]] = []

    def __call__(self, cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if "config" in cmd:
            if self.services is None:
                return subprocess.CompletedProcess(cmd, 1, "", "no compose file")
            return subprocess.CompletedProcess(cmd, 0, self.services, "")
        self.runs.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "a1b2c3d4e5f6 (head)\n", "")


@pytest.fixture
def docker(monkeypatch: pytest.MonkeyPatch):
    def make(services: str | None) -> FakeDocker:
        fake = FakeDocker(services)
        monkeypatch.setattr(backup, "_docker_bin", lambda: "docker")
        monkeypatch.setattr(backup.subprocess, "run", fake)
        return fake

    return make


def test_switched_off_modules_are_not_run_and_nothing_is_pulled(docker) -> None:
    fake = docker("faden-backend\nfaden-backend-migrator\nfaden-gateway-migrator\nfaden-pii-migrator\n")
    heads = backup.get_migration_heads(ComposeContext(profiles=["pii"]))
    ran = [cmd[cmd.index("never") + 1] for cmd in fake.runs]
    assert ran == ["faden-backend-migrator", "faden-gateway-migrator", "faden-pii-migrator"]
    assert all(cmd[cmd.index("--pull") + 1] == "never" for cmd in fake.runs)
    assert heads == {"faden_backend": "a1b2c3d4e5f6", "faden_gateway": "a1b2c3d4e5f6", "faden_mcp": "",
                     "faden_skills": "", "faden_provenance": "", "pii": "a1b2c3d4e5f6"}


def test_provenance_s_migrator_is_asked_when_it_runs(docker: Callable[[str | None], FakeDocker]) -> None:
    fake = docker("faden-backend-migrator\nfaden-provenance-migrator\nfaden-provenance\n")
    heads = backup.get_migration_heads(ComposeContext(profiles=["provenance"]))
    ran = [cmd[cmd.index("never") + 1] for cmd in fake.runs]
    assert ran == ["faden-backend-migrator", "faden-provenance-migrator"]
    assert heads["faden_provenance"] == "a1b2c3d4e5f6"


def test_without_the_service_list_every_migrator_is_asked_but_none_pulls(docker) -> None:
    fake = docker(None)
    backup.get_migration_heads(ComposeContext(profiles=[]))
    assert len(fake.runs) == len(backup._MIGRATOR_SERVICES)
    assert all("--pull" in cmd and cmd[cmd.index("--pull") + 1] == "never" for cmd in fake.runs)


# Output that is not text in the locale's code page: U+0101 (UTF-8 c4 81; 0x81 has no cp1252 character) and a
# byte that is no UTF-8 at all. text=True alone decodes with the locale's encoding (cp1252 on most Windows
# servers) and raises; a real child process writes the bytes, so the decoding is subprocess.run's own.
ODD = b"\xc4\x81 \xff\n"
_REAL_RUN = subprocess.run


def _printing(outputs: dict[str, bytes]) -> Callable[..., subprocess.CompletedProcess[str]]:
    """subprocess.run that runs a Python child writing the bytes of the first key found in the command."""

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        out = next(data for key, data in outputs.items() if key in cmd)
        child = [sys.executable, "-c", f"import sys; sys.stdout.buffer.write({out!r})"]
        return _REAL_RUN(child, **kwargs)  # type: ignore[call-overload]

    return run


def test_migration_heads_read_output_that_is_not_in_the_locale_code_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(backup, "_docker_bin", lambda: "docker")
    monkeypatch.setattr(backup.subprocess, "run", _printing({
        "--services": b"faden-backend-migrator\n" + ODD,
        "current": b"a1b2c3d4e5f6 (head)\n" + ODD,
    }))

    heads = backup.get_migration_heads(ComposeContext(profiles=[]))

    assert heads["faden_backend"] == "a1b2c3d4e5f6"


def test_the_helper_image_reads_compose_output_that_is_not_in_the_locale_code_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(backup.subprocess, "run", _printing({
        "inspect": b"",  # no running gateway or backend: the compose file's image
        "--images": ODD + b"registry.example/fadenstack/backend:0.7.5\n",
    }))
    ctx = SimpleNamespace(base_cmd=lambda starts: ["docker", "compose"])

    assert backup._helper_image("docker", ctx) == "registry.example/fadenstack/backend:0.7.5"
