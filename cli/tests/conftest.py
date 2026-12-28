"""Test-wide safety net: nothing here may stop a real process.

`dev up` reclaims a workspace by finding and killing processes. Its unit
tests drive that code, and three of them mocked only some of the helpers
`_reclaim_workspace` calls — so the rest ran for real, scanned the machine
and killed the development stack the developer was running at the time.
A test run should never be able to do that. The same went for a deploy step
that ran `docker exec faden-postgres` for real and switched off logins of the
developer's database, so a real `docker exec` fails the test too. And for the
runtime images `deploy` and `upgrade` fetch at the end: the upgrade tests read
the pins out of the real backend image and pulled every runtime image it names
(about 10 GB each), which filled CI's disk; a machine that already had them
passed. So that step's Docker is answered "not here", and a real `docker pull`
fails the test.

The guard patches the primitives rather than the functions, so the tests that
exist to exercise the matching logic still call the real thing; they just
cannot reach a real process through it. A test that needs particular
behaviour overrides these with its own `monkeypatch`, which is applied after
this fixture and therefore wins.
"""

from __future__ import annotations

import secrets
import subprocess

import pytest

from faden_cli.commands import tls as tls_cmd
from faden_cli.commands.dev import dev_up
from faden_cli.core import backend_tool, backup, key_check, runtime_images, sealing

#: The commands that stop, remove or start containers (`docker compose <it>`, `docker <it>`).
_CHANGES_CONTAINERS = frozenset(
    {"up", "down", "stop", "rm", "restart", "kill", "start", "create", "run", "pause", "unpause"},
)


def _changes_docker(args: list[str] | tuple[str, ...]) -> bool:
    """Whether a docker command changes containers, or removes volumes, images or networks."""
    if list(args[1:2]) == ["compose"]:
        return bool(_CHANGES_CONTAINERS & set(args[2:]))
    if list(args[1:2]) and args[1] in ("container", "volume", "image", "network", "system"):
        return bool((_CHANGES_CONTAINERS | {"prune"}) & set(args[2:3]))
    return bool((_CHANGES_CONTAINERS | {"rmi"}) & set(args[1:2]))


@pytest.fixture(autouse=True)
def never_touch_real_processes(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory,
) -> None:
    # The compose file names its project (`name: fadenstack`), the project of an install on the same host.
    # With Docker there, a test's compose commands reached that install: an upgrade's clean-up of
    # switched-off modules (compose.stop_inactive_modules) listed, stopped and removed its module containers.
    # Each test gets a project of its own, which no container belongs to (compose takes -p, then
    # COMPOSE_PROJECT_NAME, then the file's name:).
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", f"faden-test-{secrets.token_hex(6)}")
    # faden.yaml, and the update check's cache beside it: the test's own, never the account's. A test that
    # sets FADEN_CONFIG itself does so after this.
    monkeypatch.setenv("FADEN_CONFIG", str(tmp_path_factory.mktemp("faden-config") / "faden.yaml"))

    # The CLI's events in the audit trail go through `docker exec faden-backend`: answered here, never sent.
    monkeypatch.setattr(backend_tool, "run_backend_tool", lambda *_a, **_k: {"ok": True})
    # Sealing chats goes through `docker exec faden-gateway`: answered here too.
    monkeypatch.setattr(sealing, "run_seal", lambda *_a, **_k: {"ok": True, "columns": {}})
    # The key check runs `docker exec` in each service: answered "every key opens its data" (the backend and
    # the gateway). Its own tests import `run` at collection, before this, and give it a fake runner.
    monkeypatch.setattr(
        key_check, "run", lambda *_a, **_k: key_check.Result(passed=["faden-backend", "faden-gateway"]),
    )
    # The key check before an upgrade pulls images and runs throwaway containers: answered the same way. Its
    # own tests import `precheck` at collection and give it a fake runner.
    monkeypatch.setattr(
        key_check, "precheck",
        lambda *_a, **_k: (key_check.Result(passed=["faden-backend", "faden-gateway"]), {}),
    )
    # An event's line into the backend's own log goes through `docker exec`: answered, never sent.
    monkeypatch.setattr(backend_tool, "log_to_service", lambda *_a, **_k: True)
    # The chat retention is stored in the console through the backend tool (answered above).
    # The upgrade, deploy and rebuild steps that carry chat files out of the gateway container: none here.
    monkeypatch.setattr(backup, "keep_chat_files", lambda *_a, **_k: None)
    monkeypatch.setattr(backup, "keep_company_files", lambda *_a, **_k: None)
    # The runtime images step's Docker (reading the pins out of the backend image, inspecting, pulling): it
    # finds nothing, says so and goes on, as it does on a server without Docker. Its own tests fake `_run`.
    monkeypatch.setattr(
        runtime_images, "_run",
        lambda cmd, **_k: subprocess.CompletedProcess(cmd, 1, "", "no Docker in the tests"),
    )

    # The proxy: deploy reloads or restarts a running one that serves other HTTPS files than the install's,
    # and a restart through docker compose passes the guard below. None runs here.
    monkeypatch.setattr(tls_cmd, "_proxy_running", lambda: False)

    # Nothing to find...
    monkeypatch.setattr(dev_up.psutil, "process_iter", lambda *_a, **_k: [])
    monkeypatch.setattr(dev_up.psutil, "net_connections", lambda *_a, **_k: [])
    # ...and no way to signal anything if something is found anyway.
    monkeypatch.setattr(dev_up.os, "kill", lambda *_a, **_k: None)

    # `dev_up.subprocess` is the shared module, so blanket-patching `run`
    # would break every legitimate caller in the suite. Intercept only the
    # commands that end processes and let the rest through.
    real_run = dev_up.subprocess.run
    lethal = ("taskkill", "pkill", "pgrep")

    def guarded_run(args, *rest, **kwargs):  # type: ignore[no-untyped-def]
        first = args[0] if isinstance(args, (list, tuple)) and args else args
        if isinstance(first, str) and any(word in first.lower() for word in lethal):
            pytest.fail(f"a test reached a real process-killing command: {args!r}")
        # Nor a command inside a running container: the developer's own stack
        # (faden-postgres, ...) has the same container names as an install.
        if isinstance(args, (list, tuple)) and isinstance(first, str) and "docker" in first.lower() and "exec" in args:
            pytest.fail(f"a test reached a real `docker exec`: {args!r}")
        # Nor one that copies out of, or creates a volume next to, the developer's own containers (the chat
        # files carry-over of an upgrade: patched below, and refused here should a test get past that).
        if isinstance(args, (list, tuple)) and isinstance(first, str) and "docker" in first.lower() and (
            "cp" in args[1:2] or list(args[1:3]) == ["volume", "create"]
        ):
            pytest.fail(f"a test reached a real `docker cp` or `docker volume create`: {args!r}")
        # Nor a pull: the images are gigabytes, and a test passes only where they happen to be present.
        if isinstance(args, (list, tuple)) and isinstance(first, str) and "docker" in first.lower() and (
            "pull" in args[1:2]
        ):
            pytest.fail(f"a test reached a real `docker pull`: {args!r}")
        # Nor anything that stops, removes or starts a container, or removes a volume, an image or a network:
        # the compose project is the test's own, but a container name the compose file fixes (faden-mcp, ...)
        # is the install's.
        if isinstance(args, (list, tuple)) and isinstance(first, str) and "docker" in first.lower() and (
            _changes_docker(args)
        ):
            pytest.fail(f"a test reached a real Docker command that changes containers: {args!r}")
        return real_run(args, *rest, **kwargs)

    monkeypatch.setattr(dev_up.subprocess, "run", guarded_run)
