"""The key check before an upgrade: this release's images against the database as it is, before anything changes.

An install still on an older release cannot check its keys with its own images, and some hold data their
``.env`` no longer opens (an older release could replace a key). The upgrade used to find that only at its
end, where going back brings back the same keys. Now its first step runs each service's ``tools.check_keys``
in a throwaway container of the new image (``core.one_off``): the install's environment, secret files and
network, the entrypoint replaced (no migration, no app), a read-only root, no port. A table or column the
database does not have yet is "not checked"; a key that does not open what it sealed stops the upgrade with
counts, before the backup key, the backup and any file change. ``--dry-run`` runs the same check.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from faden_cli import __version__
from faden_cli.commands import upgrade as upgrade_module
from faden_cli.core import backup_key, bundle, key_check, one_off
from faden_cli.core.key_check import precheck as real_precheck  # before conftest answers it for every test

from env_keys import DATA_KEY_LINES

CONFIG = {
    "name": "fadenstack",
    "networks": {"default": {"name": "fadenstack_default"}},
    "secrets": {
        "settings_master_key": {"file": "/srv/fadenstack/secrets/FADEN_BACKEND_SETTINGS_MASTER_KEY"},
        "gateway_encryption_key": {"file": "/srv/fadenstack/secrets/FADEN_GATEWAY_ENCRYPTION_KEY"},
    },
    "services": {
        "faden-backend": {
            "image": "ghcr.io/fadenstack/backend:{v}", "networks": {"default": None},
            "environment": {"FADEN_BACKEND_DB_PASS": "db-password", "FADEN_BACKEND_DB_HOST": "postgres"},
            "secrets": [{"source": "settings_master_key", "target": "FADEN_BACKEND_SETTINGS_MASTER_KEY"}],
        },
        "faden-gateway": {
            "image": "ghcr.io/fadenstack/gateway:{v}", "networks": {"default": None},
            "environment": {"FADEN_GATEWAY_LLM_GRAPH_DB_PASS": "db-password"},
            "secrets": [{"source": "gateway_encryption_key", "target": "FADEN_GATEWAY_ENCRYPTION_KEY"}],
        },
    },
}


def _ok(**keys: dict[str, list[str]]) -> str:
    return json.dumps({"ok": True, "keys": keys or {"K": {"opened": ["t.c"], "failed": []}}})


class Docker:
    """`docker compose config`, `image inspect`, `pull` and `run`, answered; every command kept."""

    def __init__(self, answers: dict[str, tuple[int, str]], *, here: bool = True, pulls: bool = True) -> None:
        self.answers, self.here, self.pulls = answers, here, pulls
        self.calls: list[list[str]] = []
        self.names: list[str] = []
        self.removed: list[str] = []
        self.envs: list[dict[str, str]] = []
        self.env_files: list[str] = []

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if "config" in cmd:
            self.envs.append(kwargs.get("env") or {})
            version = (kwargs.get("env") or {}).get("VERSION", "0.7.2")
            return subprocess.CompletedProcess(cmd, 0, json.dumps(CONFIG).replace("{v}", version), "")
        if cmd[1:3] == ["image", "inspect"]:
            return subprocess.CompletedProcess(cmd, 0 if self.here else 1, "", "")
        if cmd[1] == "pull":
            return subprocess.CompletedProcess(cmd, 0 if self.pulls else 1, "", "manifest unknown")
        if cmd[1] == "rm":
            self.removed.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 1, "", "No such container")
        assert cmd[1] == "run"
        self.names.append(cmd[cmd.index("--name") + 1])
        self.env_files.append(Path(cmd[cmd.index("--env-file") + 1]).read_text(encoding="utf-8"))
        service = next(s for s in ("backend", "gateway", "mcp") if f"/{s}:" in " ".join(cmd))
        code, out = self.answers[service]
        return subprocess.CompletedProcess(cmd, code, out, "")


@pytest.fixture
def ctx(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    return SimpleNamespace(base_cmd=lambda **_: ["docker", "compose", "-f", "docker-compose.yaml"], profiles=[])


@pytest.fixture(autouse=True)
def docker_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(one_off.shutil, "which", lambda name: "docker")


def test_the_new_images_run_the_check_in_a_throwaway_container_with_the_installs_keys(ctx: SimpleNamespace) -> None:
    docker = Docker({"backend": (0, _ok()), "gateway": (0, _ok())})

    result, specs = real_precheck(ctx, [], version="0.7.3", pull=True, runner=docker)

    assert result.ok and result.passed == ["faden-backend", "faden-gateway"]
    assert docker.envs[0]["VERSION"] == "0.7.3", "the image of the release being installed"
    runs = [c for c in docker.calls if c[1] == "run"]
    backend = runs[0]
    assert backend[backend.index("--entrypoint") + 1] == "python", "no entrypoint: no migration, no app"
    assert backend[-3:] == ["ghcr.io/fadenstack/backend:0.7.3", "-m", "faden_backend.tools.check_keys"]
    assert "--rm" in backend and "--read-only" in backend
    assert backend[backend.index("--tmpfs") + 1] == "/tmp"
    assert backend[backend.index("--network") + 1] == "fadenstack_default"
    assert "type=bind,source=/srv/fadenstack/secrets/FADEN_BACKEND_SETTINGS_MASTER_KEY," \
           "target=/run/secrets/FADEN_BACKEND_SETTINGS_MASTER_KEY,readonly" in backend
    assert not any(flag in backend for flag in ("-p", "--publish", "-P", "--publish-all")), "no port"
    assert "db-password" not in " ".join(backend), "secrets go through the env file, never the command line"
    assert "FADEN_BACKEND_DB_PASS=db-password" in docker.env_files[0]
    assert not any(c[1] == "pull" for c in docker.calls), "the images were here"


def test_the_env_file_is_removed_and_owner_only(ctx: SimpleNamespace) -> None:
    seen: list[tuple[str, int]] = []

    def run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "run":
            path = Path(cmd[cmd.index("--env-file") + 1])
            seen.append((str(path), path.stat().st_mode & 0o777))
        return subprocess.CompletedProcess(cmd, 0, _ok(), "")

    spec = one_off.Spec("faden-backend", "img", "net", {"A": "1"}, ())
    one_off.run(spec, "m", runner=run)
    assert not Path(seen[0][0]).exists()
    if os.name != "nt":
        assert seen[0][1] == 0o600


def test_a_missing_image_is_pulled_and_a_failed_pull_stops(ctx: SimpleNamespace) -> None:
    docker = Docker({"backend": (0, _ok()), "gateway": (0, _ok())}, here=False)
    real_precheck(ctx, [], version="0.7.3", pull=True, runner=docker)
    assert ["docker", "pull", "ghcr.io/fadenstack/backend:0.7.3"] in docker.calls

    with pytest.raises(key_check.PullError, match="could not be pulled"):
        real_precheck(ctx, [], version="0.7.3", pull=True, runner=Docker({}, here=False, pulls=False))


def test_without_pulling_a_missing_image_is_not_checked(ctx: SimpleNamespace) -> None:
    result, _ = real_precheck(ctx, [], version=None, pull=False, runner=Docker({}, here=False))
    assert result.ok and not result.passed
    assert any("not checked" in line and "not on this server" in line for line in result.unchecked)


def test_an_older_schema_is_not_checked_and_passes(ctx: SimpleNamespace) -> None:
    older = json.dumps({"ok": True, "keys": {"FADEN_GATEWAY_ENCRYPTION_KEY": {
        "opened": [], "empty": [], "failed": [], "not_checked": ["chat_memory.summary", "chat_message.content"],
    }}})
    result, _ = real_precheck(ctx, [], version="0.7.3", pull=True,
                              runner=Docker({"backend": (0, _ok()), "gateway": (0, older)}))
    assert result.ok and result.passed == ["faden-backend", "faden-gateway"]
    assert result.unchecked == ["faden-gateway: not checked, the database has no chat_memory.summary, "
                                "chat_message.content yet"]


@pytest.mark.parametrize(
    "answer",
    [
        (1, json.dumps({"ok": False, "error": "FADEN_MCP_ENCRYPTION_KEY is empty", "refused": "X"})),
        (1, "/usr/local/bin/python: No module named faden_gateway.tools.check_keys"),
    ],
    ids=["refused-key", "no-tool"],
)
def test_what_is_known_to_be_harmless_is_not_checked_and_does_not_stop_the_upgrade(
    ctx: SimpleNamespace, answer: Any,
) -> None:
    """An empty key in an older .env (the upgrade fills it), an image without the check (a source checkout)."""
    result, _ = real_precheck(ctx, [], version="0.7.3", pull=True,
                              runner=Docker({"backend": (0, _ok()), "gateway": answer}))
    assert result.ok and result.passed == ["faden-backend"]
    assert any(line.startswith("faden-gateway: not checked") for line in result.unchecked)


@pytest.mark.parametrize(
    "answer",
    [
        (1, json.dumps({"ok": False, "error": "OperationalError: could not connect to server: Connection refused"})),
        (1, json.dumps({"ok": False, "error": "RuntimeError: the tool broke"})),
        (137, "Killed"),
        (125, "docker: Error response from daemon: network fadenstack_default not found."),
        (1, ""),
    ],
    ids=["no-database", "tool-exception", "killed", "docker-125", "no-output"],
)
def test_a_check_that_could_not_run_fails_closed(ctx: SimpleNamespace, answer: Any) -> None:
    result, _ = real_precheck(ctx, [], version="0.7.3", pull=True,
                              runner=Docker({"backend": (0, _ok()), "gateway": answer}))
    assert not result.ok and not result.failed
    assert len(result.errors) == 1 and result.errors[0].startswith("faden-gateway: the key check")


def test_a_timeout_or_an_error_of_the_docker_client_fails_closed_and_removes_the_container(
    ctx: SimpleNamespace,
) -> None:
    docker = Docker({"backend": (0, _ok()), "gateway": (0, _ok())})

    def slow(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "run" and "/gateway:" in " ".join(cmd):
            docker.names.append(cmd[cmd.index("--name") + 1])
            raise subprocess.TimeoutExpired(cmd, 1800)
        return docker(cmd, **kwargs)

    result, _ = real_precheck(ctx, [], version="0.7.3", pull=True, runner=slow)

    assert not result.ok and result.errors[0].startswith("faden-gateway: the key check did not run")
    assert sorted(docker.removed) == sorted(docker.names), "every throwaway container removed, by its name"
    assert all(name.startswith("faden-oneoff-") for name in docker.names)
    assert len(set(docker.names)) == len(docker.names), "a name of its own each time"


def test_the_container_is_removed_when_the_command_is_interrupted() -> None:
    removed: list[str] = []

    def interrupted(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1] == "rm":
            removed.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise KeyboardInterrupt

    spec = one_off.Spec("faden-gateway", "gw", None, {}, ())
    with pytest.raises(KeyboardInterrupt):
        one_off.run(spec, "faden_gateway.tools.clear_unreadable", ("--clear",), runner=interrupted)
    assert len(removed) == 1 and removed[0].startswith("faden-oneoff-")


def test_a_value_over_lines_is_refused_by_name_never_dropped() -> None:
    spec = one_off.Spec("faden-backend", "img", None, {"FADEN_X": "line one\nline two", "OK": "1"}, ())
    with pytest.raises(one_off.OneOffError, match="FADEN_X in the environment of faden-backend"):
        one_off.run(spec, "m", runner=lambda *a, **k: pytest.fail("nothing runs"))


def test_what_a_tool_or_container_says_reaches_the_output_without_any_value(ctx: SimpleNamespace) -> None:
    said = (1, "pydantic_core._pydantic_core.ValidationError: 1 validation error for Settings\n"
               "  Value error [type=value_error, input_value='the-actual-secret value', input_type=str]")
    leaked = (1, json.dumps({"ok": False, "error": "ValueError: bad DSN postgresql://u:pw=hunter2@db FADEN_X=s3cret"}))
    result, _ = real_precheck(ctx, [], version="0.7.3", pull=True, runner=Docker({"backend": said, "gateway": leaked}))
    text = " ".join(result.errors)
    assert "the-actual-secret" not in text and "hunter2" not in text and "s3cret" not in text
    assert "input_value=[redacted]" in text and "FADEN_X=[redacted]" in text


def test_a_key_that_does_not_open_its_data_fails_the_check(ctx: SimpleNamespace) -> None:
    wrong = (1, json.dumps({"ok": False, "keys": {"FADEN_GATEWAY_ENCRYPTION_KEY": {
        "opened": [], "failed": ["chat_message.content"]}}, "error": "x"}))
    result, _ = real_precheck(ctx, [], version="0.7.3", pull=True,
                              runner=Docker({"backend": (0, _ok()), "gateway": wrong}))
    assert not result.ok and result.failing == ["faden-gateway"]


# ── In faden upgrade: the first step, before anything changes ─────


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    shared = tmp_path / "shared"
    (shared / "rabbitmq").mkdir(parents=True)
    (shared / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (shared / ".env").write_text("VERSION=0.7.1\n" + DATA_KEY_LINES, encoding="utf-8")
    (shared / bundle.MARKER).write_text('{"version": "0.7.1"}\n', encoding="utf-8")
    config = tmp_path / "faden.yaml"
    config.write_text(f"version: 1\ninstall_dir: {shared.as_posix()}\ncompose_file: docker-compose.yaml\n",
                      encoding="utf-8")
    monkeypatch.setenv("FADEN_CONFIG", str(config))
    state = SimpleNamespace(shared=shared, events=[], prechecks=[])
    monkeypatch.setattr(upgrade_module, "accept_preview", lambda *a, **k: None)
    monkeypatch.setattr(upgrade_module, "_required_first", lambda release: None)
    monkeypatch.setattr(upgrade_module, "create_backup", lambda *a, **k: state.events.append("backup") or pytest.fail())
    monkeypatch.setattr(upgrade_module, "unpack", lambda d: state.events.append("unpack") or [])
    monkeypatch.setattr(upgrade_module, "compose_up", lambda *a, **k: state.events.append(("up", k.get("services"))) or 0)
    from faden_cli.core import compose  # noqa: PLC0415

    monkeypatch.setattr(compose, "has_nvidia_gpu", lambda: False)
    monkeypatch.setattr(compose, "foreign_containers", lambda ctx: [])
    return state


def _failing(state: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    def precheck(ctx: object, profiles: object, *, version: str | None, pull: bool, runner: object = None) -> Any:
        state.prechecks.append((version, pull))
        return key_check.Result(passed=["faden-backend"], failing=["faden-gateway"],
                                failed=["faden-gateway: FADEN_GATEWAY_ENCRYPTION_KEY does not open what it sealed"]), {}

    monkeypatch.setattr(key_check, "precheck", precheck)
    monkeypatch.setattr(key_check, "list_unreadable", lambda specs, services, runner=None: [key_check.Unreadable(
        service="faden-gateway", counts={"FADEN_GATEWAY_ENCRYPTION_KEY": {"chat_message.content": 12}},
        how={"chat_message.content": "sealed empty with the current key"},
    )])


def test_a_key_that_does_not_open_its_data_stops_the_upgrade_before_anything_changes(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _failing(install, monkeypatch)
    env_before = (install.shared / ".env").read_bytes()

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    text = " ".join(result.output.split())
    assert result.exit_code == 1
    assert install.prechecks == [(__version__, True)], "this release's images, pulled when not here"
    assert "already before this upgrade, which has changed nothing" in text
    assert "faden-gateway: FADEN_GATEWAY_ENCRYPTION_KEY does not open 12 value(s) of chat_message.content" in text
    assert "faden secrets clear-unreadable" in text and ".env.bak" in text
    assert install.events == [("up", ["postgres"])], "PostgreSQL started for the check; no backup, no unpack"
    assert backup_key.recipient(install.shared) is None and backup_key.pending(install.shared) is None
    assert (install.shared / ".env").read_bytes() == env_before
    assert bundle.installed_release(install.shared) == "0.7.1"


def test_skip_doctor_does_not_skip_the_key_check(install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    _failing(install, monkeypatch)
    assert CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--skip-doctor", "--no-build"]).exit_code == 1
    assert install.prechecks


def test_dry_run_runs_the_check_and_changes_nothing_else(install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    _failing(install, monkeypatch)

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["--dry-run", "-y"])

    assert result.exit_code == 1
    assert install.prechecks == [(__version__, True)]
    assert "pulled when not on this server" in " ".join(result.output.split())
    assert install.events == [], "not even PostgreSQL started"

    monkeypatch.setattr(key_check, "precheck", lambda *a, **k: (key_check.Result(passed=["faden-backend"]), {}))
    assert CliRunner().invoke(upgrade_module.upgrade_cmd, ["--dry-run", "-y"]).exit_code == 0


@pytest.mark.parametrize(
    "broken",
    ["postgres", "compose-config", "no-database"],
)
@pytest.mark.parametrize("args", [["-y", "--no-build", "--skip-doctor"], ["--dry-run", "-y"]], ids=["upgrade", "dry-run"])
def test_a_check_that_cannot_run_stops_the_upgrade_before_anything_changes(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, broken: str, args: list[str],
) -> None:
    if broken == "postgres":
        if "--dry-run" in args:
            pytest.skip("a dry run starts nothing: a stopped PostgreSQL is the tool's connection error (no-database)")
        monkeypatch.setattr(upgrade_module, "compose_up", lambda *a, **k: install.events.append("up") or 1)
    elif broken == "compose-config":
        def no_config(*a: Any, **k: Any) -> Any:
            raise one_off.OneOffError("docker compose config failed: services.faden-backend.image is missing")
        monkeypatch.setattr(key_check, "precheck", no_config)
    else:
        monkeypatch.setattr(key_check, "precheck", lambda *a, **k: (key_check.Result(
            passed=["faden-backend"],
            errors=["faden-gateway: the key check could not run (OperationalError: connection refused)"],
        ), {}))
    env_before = (install.shared / ".env").read_bytes()

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, args)

    text = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert "Nothing was changed" in text
    assert "faden upgrade --dry-run" in text and "faden status" in text
    assert "backup" not in install.events and "unpack" not in install.events
    assert backup_key.recipient(install.shared) is None
    assert (install.shared / ".env").read_bytes() == env_before


def test_an_env_of_the_previous_release_without_this_releases_tokens_gets_its_key_check(
    install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 0.7.4.1 .env has none of the three tokens this release requires; the upgrade writes them after the check.

    PostgreSQL reads none of the keys' files, so their absence does not stop its start for the check. Services that
    read them still do not start without them.
    """
    from faden_cli.core import compose  # noqa: PLC0415

    (install.shared / "docker-compose.yaml").write_text(
        "services:\n  postgres: {}\nsecrets:\n  chat:\n    file: ./secrets/FADEN_GATEWAY_ENCRYPTION_KEY\n",
        encoding="utf-8",
    )
    (install.shared / ".env").write_text(
        "VERSION=0.7.1\n" + DATA_KEY_LINES + "FADEN_BACKEND_CREDENTIAL_PEPPER=this-installs-own-pepper\n",
        encoding="utf-8",
    )
    env_before = (install.shared / ".env").read_bytes()
    runs: list[list[str]] = []
    monkeypatch.setattr(compose.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        compose, "_run", lambda cmd, **k: runs.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    monkeypatch.setattr(upgrade_module, "compose_up", compose.up)
    _failing(install, monkeypatch)

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    text = " ".join(result.output.split())
    assert "Not set in .env" not in text and "PostgreSQL did not start" not in text, text
    assert install.prechecks == [(__version__, True)], "the key check ran"
    assert [cmd[-1] for cmd in runs if "up" in cmd] == ["postgres"]
    assert (install.shared / ".env").read_bytes() == env_before, "the failed check changed nothing"

    ctx = compose.ComposeContext(
        compose_files=[install.shared / "docker-compose.yaml"], env_file=install.shared / ".env",
        project_dir=install.shared,
    )
    assert compose.up(ctx) == 1
    assert len([cmd for cmd in runs if "up" in cmd]) == 1, "the services that read the keys did not start"
