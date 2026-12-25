"""Grafana, RabbitMQ's management and Langfuse: a password of their own where an older install shares one.

``faden deploy`` of 0.4.2 and 0.4.3 gave all three the console administrator's password. Langfuse keeps an
existing user's password whatever ``.env`` says (read in its image, 22 December 2026), and Grafana reads its
password from the environment only when it makes its database: both are changed in the running containers.
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from env_keys import DATA_KEY_LINES

from faden_cli.commands import deploy
from faden_cli.commands import upgrade as upgrade_module
from faden_cli.core import backend_tool, bootstrap, clickhouse, compose, own_logins, restore_swap
from faden_cli.core.env_gen import read_env_file, set_env_values

SHARED = "Console-pass-1"
URL = "postgresql://langfuse:pw@postgres:5432/langfuse"
STORED = "$2a$12$" + "s" * 53
REHASHED = "$2b$12$" + "n" * 53


def _env(**values: str) -> dict[str, str]:
    env = {"FADEN_BACKEND_ENVIRONMENT": "production", "LANGFUSE_INIT_USER_EMAIL": "Owner@Example.com",
           "LANGFUSE_DATABASE_URL": URL}
    env.update(values)
    return env


K23 = {own_logins.GRAFANA: SHARED, own_logins.RABBITMQ: SHARED, own_logins.LANGFUSE: SHARED}


# ── Which passwords are shared ────────────────────────────────────


def test_all_three_sharing_one_each_get_their_own() -> None:
    logins = own_logins.shared(_env(**K23))

    assert logins is not None
    assert logins.keys == [own_logins.GRAFANA, own_logins.RABBITMQ, own_logins.LANGFUSE]
    new = list(logins.new.values())
    assert len(set(new)) == len(new), "a password of its own each"
    assert SHARED not in new
    assert all(len(pw) == own_logins.LENGTH and pw.isalnum() for pw in new)
    assert logins.names() == "Grafana, RabbitMQ's management and Langfuse"


def test_two_sharing_one_get_their_own_and_the_third_is_left() -> None:
    # RabbitMQ's was changed by hand, as the 0.6.0 release notes asked.
    logins = own_logins.shared(_env(**{**K23, own_logins.RABBITMQ: "changed-by-hand"}))

    assert logins is not None
    assert logins.keys == [own_logins.GRAFANA, own_logins.LANGFUSE]
    assert logins.names() == "Grafana and Langfuse"


@pytest.mark.parametrize(
    "values",
    [
        {own_logins.GRAFANA: "a", own_logins.RABBITMQ: "b", own_logins.LANGFUSE: "c"},
        {own_logins.GRAFANA: "a", own_logins.RABBITMQ: "b", own_logins.LANGFUSE: ""},
        {own_logins.GRAFANA: "", own_logins.RABBITMQ: "", own_logins.LANGFUSE: ""},
        {},
    ],
)
def test_passwords_already_apart_or_empty_are_left(values: dict[str, str]) -> None:
    assert own_logins.shared(_env(**values)) is None


def test_a_development_stack_is_left() -> None:
    # Its .env gives Grafana and RabbitMQ one fixed development password (env_gen.dev_env_vars).
    assert own_logins.shared({**K23, "FADEN_BACKEND_ENVIRONMENT": "dev"}) is None
    assert own_logins.shared(dict(K23)) is None


def test_no_password_shows_in_its_repr() -> None:
    logins = own_logins.shared(_env(**K23))

    assert logins is not None
    shown = repr(logins)
    assert SHARED not in shown
    assert not any(pw in shown for pw in logins.new.values())


# ── Before the restart: RabbitMQ ──────────────────────────────────


def _write_env(path: Path, env: dict[str, str]) -> Path:
    path.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    return path


def test_rabbitmqs_goes_into_env_before_the_restart_and_the_others_wait(tmp_path: Path) -> None:
    env_path = _write_env(tmp_path / ".env", _env(**K23))

    logins = own_logins.before_restart(env_path)

    assert logins is not None
    env = read_env_file(env_path)
    assert env[own_logins.RABBITMQ] == logins.new[own_logins.RABBITMQ]
    assert env[own_logins.GRAFANA] == env[own_logins.LANGFUSE] == SHARED, "set once Grafana and Langfuse run"
    assert env[own_logins.PENDING] == f"{own_logins.GRAFANA},{own_logins.LANGFUSE}", "what is left, by name"


def test_nothing_changes_where_the_passwords_are_apart(tmp_path: Path) -> None:
    env_path = _write_env(tmp_path / ".env", _env(**{own_logins.GRAFANA: "a", own_logins.RABBITMQ: "b"}))
    before = env_path.read_bytes()

    assert own_logins.before_restart(env_path) is None
    assert env_path.read_bytes() == before


# ── After the restart: Grafana and Langfuse ──────────────────────


class Docker:
    """``subprocess.run`` for ``docker exec``: what each call got, and an answer per container."""

    def __init__(self, *, grafana: int = 0, backend: int = 0, rehashed: str = REHASHED) -> None:
        self.calls: list[tuple[list[str], bytes]] = []
        self.grafana = grafana
        self.backend = backend
        self.rehashed = rehashed

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        """One ``docker exec``: recorded with its stdin, answered as the container would."""
        self.calls.append((list(args), kwargs["input"]))
        if own_logins.GRAFANA_CONTAINER in args:
            return subprocess.CompletedProcess(args, self.grafana, b"Admin password changed", b"")
        return subprocess.CompletedProcess(args, self.backend, self.rehashed.encode() + b"\n", b"")


class Langfuse:
    """``restore_swap.psql`` against Langfuse's database: one user, or none."""

    def __init__(self, *, user: bool = True, updated: str = "1", fail: str = "") -> None:
        self.sql: list[tuple[str, str]] = []
        self.user = user
        self.updated = updated
        self.fail = fail

    def databases(self, docker: str = "docker") -> list[str]:
        """The install's databases, Langfuse's among them."""
        return ["postgres", "langfuse"]

    def psql(self, sql: str, *, db: str = "postgres", docker: str = "docker") -> str:
        """The user's stored hash, then how many rows the update changed."""
        self.sql.append((sql, db))
        if self.fail:
            raise restore_swap.PostgresError(self.fail)
        if sql.startswith("SELECT CASE"):
            return f"1:{STORED}\n" if self.user else "0:\n"
        return self.updated + "\n"


Running = tuple[Docker, Langfuse, list[dict[str, Any]]]


@pytest.fixture
def running(monkeypatch: pytest.MonkeyPatch) -> Running:
    docker, langfuse, recorded = Docker(), Langfuse(), []
    monkeypatch.setattr(own_logins.subprocess, "run", docker)
    monkeypatch.setattr(restore_swap, "psql", langfuse.psql)
    monkeypatch.setattr(restore_swap, "databases", langfuse.databases)
    monkeypatch.setattr(
        backend_tool, "record_event", lambda *a, **k: recorded.append({"args": a, **k}) or True,
    )
    return docker, langfuse, recorded


def _after(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> tuple[bool, dict[str, str], Any, str]:
    env_path = _write_env(tmp_path / ".env", _env(**K23))
    logins = own_logins.before_restart(env_path)
    assert logins is not None
    done = own_logins.after_restart(env_path, logins)
    said = " ".join(capsys.readouterr().out.split())  # the console wraps long lines
    return done, read_env_file(env_path), logins, said


def test_grafana_and_langfuse_get_theirs_once_they_run(
    tmp_path: Path, running: Running, capsys: pytest.CaptureFixture[str],
) -> None:
    docker, langfuse, recorded = running

    done, env, logins, said = _after(tmp_path, capsys)

    assert done
    for key in own_logins.NAMES:
        assert env[key] == logins.new[key]
    grafana, backend = docker.calls
    assert grafana[0][-4:] == ["cli", "admin", "reset-admin-password", "--password-from-stdin"]
    assert grafana[1] == logins.new[own_logins.GRAFANA].encode(), "on stdin"
    asked = json.loads(backend[1])
    assert asked == {"old": SHARED, "new": logins.new[own_logins.LANGFUSE], "hash": STORED}
    update, db = langfuse.sql[-1]
    assert db == "langfuse"
    assert f"password = '{REHASHED}'" in update
    assert f"AND password = '{STORED}'" in update, "only the hash it read: nothing changed in between"
    assert "email = 'owner@example.com'" in update, "Langfuse stores the address in lower case"
    event = {"args": ("secrets.separate", "install", "logins"), "metadata": {"keys": logins.keys}}
    assert recorded == [event], "the keys' names, no password"
    assert own_logins.PENDING not in env, "nothing left"
    assert "passwords of their own now" in said
    assert "My Profile, Change Password" in said


def test_no_password_reaches_a_command_line_or_the_console(
    tmp_path: Path, running: Running, capsys: pytest.CaptureFixture[str],
) -> None:
    docker, _langfuse, recorded = running

    _done, _env_after, logins, said = _after(tmp_path, capsys)

    secrets = [SHARED, *logins.new.values()]
    for args, _stdin in docker.calls:
        assert not any(pw in arg for pw in secrets for arg in args)
    assert not any(pw in said for pw in secrets)
    assert not any(pw in json.dumps(recorded) for pw in secrets)


def test_a_langfuse_user_with_a_password_of_its_own_keeps_it(
    tmp_path: Path, running: Running, capsys: pytest.CaptureFixture[str],
) -> None:
    docker, langfuse, _recorded = running
    docker.rehashed = ""  # the shared password does not open the stored hash

    done, env, logins, said = _after(tmp_path, capsys)

    assert done
    assert not any(sql.startswith("WITH changed") for sql, _db in langfuse.sql)
    assert env[own_logins.LANGFUSE] == logins.new[own_logins.LANGFUSE], ".env no longer holds the shared one"
    assert own_logins.LANGFUSE_USER_KEPT in said, "and says that value does not open the user"


def test_without_a_langfuse_user_only_env_changes(
    tmp_path: Path, running: Running, capsys: pytest.CaptureFixture[str],
) -> None:
    docker, langfuse, _recorded = running
    langfuse.user = False

    done, env, logins, _said = _after(tmp_path, capsys)

    assert done
    assert [args for args, _ in docker.calls if own_logins.BACKEND_CONTAINER in args] == []
    assert env[own_logins.LANGFUSE] == logins.new[own_logins.LANGFUSE], "Langfuse makes the user with it"


def test_without_langfuses_database_only_env_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(restore_swap, "databases", lambda docker="docker": ["postgres"])
    monkeypatch.setattr(restore_swap, "psql", lambda *a, **k: pytest.fail("no query without the database"))

    assert own_logins.rehash_langfuse(_env(), SHARED, "new") is False


@pytest.mark.parametrize("failing", ["grafana", "backend", "postgres", "changed in between"])
def test_a_failed_step_leaves_only_its_service_sharing_and_the_next_upgrade_finds_it(
    failing: str, tmp_path: Path, running: Running,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Grafana that is stopped, or a Langfuse database that cannot be written, holds back its own step only."""
    docker, langfuse, recorded = running
    if failing == "grafana":
        docker.grafana = 1
    elif failing == "backend":
        docker.backend = 1
    elif failing == "postgres":
        langfuse.fail = "ERROR:  permission denied\nLINE 1: UPDATE users SET password = '$2b$12$..."
    else:
        langfuse.updated = "0"
    failed = own_logins.GRAFANA if failing == "grafana" else own_logins.LANGFUSE
    other = own_logins.LANGFUSE if failed == own_logins.GRAFANA else own_logins.GRAFANA

    done, env, logins, said = _after(tmp_path, capsys)

    assert not done
    assert env[failed] == SHARED, "its service still has the shared password"
    assert env[other] == logins.new[other], "the other one's new password is in .env: its service has it"
    assert env[own_logins.RABBITMQ] == logins.new[own_logins.RABBITMQ], "it took effect at the restart"
    assert env[own_logins.PENDING] == failed
    found = own_logins.shared(env)
    assert found is not None and found.keys == [failed], "found again by the next upgrade, alone as it is now"
    assert found.old == SHARED, "the password that still opens it"
    event = {"args": ("secrets.separate", "install", "logins"),
             "metadata": {"keys": [key for key in logins.keys if key != failed]}}
    assert recorded == [event], "what did change"
    assert f"{own_logins.NAMES[failed]} keeps the password it shared" in said
    assert "the next `faden upgrade` tries again" in said
    assert "passwords of their own now" not in said
    assert "$2b$" not in said, "psql's quoted statement is left out"
    assert not any(pw in said for pw in [SHARED, *logins.new.values()])


def test_the_next_upgrade_finishes_what_one_left(
    tmp_path: Path, running: Running, capsys: pytest.CaptureFixture[str],
) -> None:
    docker, _langfuse, _recorded = running
    env_path = _write_env(tmp_path / ".env", _env(**{
        own_logins.GRAFANA: SHARED, own_logins.RABBITMQ: "r-own", own_logins.LANGFUSE: "l-own",
        own_logins.PENDING: own_logins.GRAFANA,
    }))

    logins = own_logins.before_restart(env_path)
    assert logins is not None and logins.keys == [own_logins.GRAFANA]
    assert own_logins.after_restart(env_path, logins)

    env = read_env_file(env_path)
    assert env[own_logins.GRAFANA] == logins.new[own_logins.GRAFANA]
    assert (env[own_logins.RABBITMQ], env[own_logins.LANGFUSE]) == ("r-own", "l-own")
    assert own_logins.PENDING not in env
    assert [args for args, _ in docker.calls if own_logins.BACKEND_CONTAINER in args] == []


def test_grafana_is_not_reset_when_it_does_not_share(
    tmp_path: Path, running: Running, capsys: pytest.CaptureFixture[str],
) -> None:
    docker, _langfuse, _recorded = running
    env_path = _write_env(tmp_path / ".env", _env(**{**K23, own_logins.GRAFANA: "its-own"}))

    logins = own_logins.before_restart(env_path)
    assert logins is not None
    assert own_logins.after_restart(env_path, logins)

    assert not any(own_logins.GRAFANA_CONTAINER in args for args, _ in docker.calls)
    assert read_env_file(env_path)[own_logins.GRAFANA] == "its-own"


def test_the_hash_is_made_with_bcrypt_and_checks_the_old_password() -> None:
    """The snippet the backend container runs, here where bcrypt is installed (the backend's environment)."""
    bcrypt = pytest.importorskip("bcrypt")

    def run(old: str, stored: str) -> str:
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-c", own_logins._REHASH],  # noqa: SLF001
            input=json.dumps({"old": old, "new": "New-pass-2", "hash": stored}).encode(),
            capture_output=True, check=True,
        )
        return proc.stdout.decode().strip()

    stored = bcrypt.hashpw(SHARED.encode(), bcrypt.gensalt(4)).decode()
    rehashed = run(SHARED, stored)
    assert bcrypt.checkpw(b"New-pass-2", rehashed.encode())
    assert run("wrong", stored) == ""
    assert run(SHARED, "") == ""


# ── In faden upgrade ──────────────────────────────────────────────


def _upgrade() -> Any:
    flags = ["-y", "--no-backup", "--no-build", "--skip-doctor"]
    return CliRunner().invoke(upgrade_module.upgrade_cmd, flags)


def _rabbitmq_opens(definitions: Path, user: str, password: str) -> bool:
    entry = next(u for u in json.loads(definitions.read_text(encoding="utf-8"))["users"] if u["name"] == user)
    raw = base64.b64decode(entry["password_hash"])
    return hashlib.sha256(raw[:4] + password.encode()).digest() == raw[4:]


@pytest.fixture
def k23_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An install first set up with 0.4.3, and an upgrade that reaches no Docker."""
    shared = tmp_path / "shared"
    (shared / "rabbitmq").mkdir(parents=True)
    (shared / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (shared / ".env").write_text(
        "FADEN_BACKEND_ENVIRONMENT=production\nRABBITMQ_ADMIN_USER=admin\nRABBITMQ_BACKEND_PASS=backendpw\n"
        "RABBITMQ_API_PASS=apipw\nLANGFUSE_INIT_USER_EMAIL=owner@example.com\n"
        + "".join(f"{k}={v}\n" for k, v in K23.items()) + DATA_KEY_LINES,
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


def test_an_upgrade_gives_each_its_own(k23_install: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shared = k23_install
    order: list[str] = []
    monkeypatch.setattr(own_logins, "reset_grafana", lambda pw, **k: order.append("grafana"))
    monkeypatch.setattr(own_logins, "rehash_langfuse", lambda *a, **k: order.append("langfuse") or True)
    monkeypatch.setattr(own_logins, "_record", lambda logins: order.append("recorded"))
    real_restart = upgrade_module._restart_and_check  # noqa: SLF001
    monkeypatch.setattr(
        upgrade_module, "_restart_and_check", lambda *a, **k: order.append("restart") or real_restart(*a, **k)
    )

    result = _upgrade()

    assert result.exit_code == 0, result.output
    assert order == ["restart", "grafana", "langfuse", "recorded"]
    env = read_env_file(shared / ".env")
    values = [env[key] for key in own_logins.NAMES]
    assert len(set(values)) == len(values)
    assert SHARED not in values
    definitions = shared / "rabbitmq" / "definitions.json"
    assert _rabbitmq_opens(definitions, "admin", env[own_logins.RABBITMQ])
    assert not _rabbitmq_opens(definitions, "admin", SHARED)
    assert SHARED not in result.output


def test_a_second_upgrade_changes_nothing_more(k23_install: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = k23_install / ".env"
    own = {own_logins.GRAFANA: "g-own", own_logins.RABBITMQ: "r-own", own_logins.LANGFUSE: "l-own"}
    set_env_values(env_path, own)
    called: list[str] = []
    monkeypatch.setattr(own_logins, "after_restart", lambda *a, **k: called.append("after"))

    result = _upgrade()

    assert result.exit_code == 0, result.output
    assert called == []
    env = read_env_file(env_path)
    assert {key: env[key] for key in own} == own
