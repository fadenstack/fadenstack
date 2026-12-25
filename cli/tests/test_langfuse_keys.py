"""Langfuse's published salt and encryption key replaced at upgrade, with what the key sealed sealed again.

The two sealed values below were made by Langfuse's own ``encrypt`` (langfuse-worker 3.155.1,
packages/shared/dist/src/encryption) under the published key, 64 zeros; Langfuse's ``decrypt`` opened a value
sealed here (22 December 2026). The real-Postgres tests run Postgres in a container of their own, as
test_langfuse_db.py does.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner
from env_keys import DATA_KEY_LINES
from test_langfuse_db import db, needs_docker, pg  # noqa: F401 -- fixtures

from faden_cli.commands import deploy
from faden_cli.commands import upgrade as upgrade_module
from faden_cli.core import backend_tool, bootstrap, clickhouse, compose, env_gen, langfuse_keys
from faden_cli.core.env_gen import read_env_file

ZEROS = "0" * 64
#: "sk-provider-test-1" and "", sealed by Langfuse under the published key.
BY_LANGFUSE = {
    "33d693f54fbfa68d3ebde7b7:1e85b95b3aca419a090458fa244435c8b6b0:7ef707e914de6efed8acef0182cedbf8":
        "sk-provider-test-1",
    "1c278a64498c5b0ffe33c369::a1276d9e6bbdfcf938dd19c584055daf": "",
}
PUBLISHED_ENV = {
    "FADEN_BACKEND_ENVIRONMENT": "production",
    "LANGFUSE_SALT": "mysalt",
    "LANGFUSE_ENCRYPTION_KEY": ZEROS,
    "LANGFUSE_DATABASE_URL": "postgresql://postgres:pw@postgres:5432/langfuse",
}


def _write_env(path: Path, env: dict[str, str]) -> Path:
    path.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    return path


# ── Sealing as Langfuse does ──────────────────────────────────────


@pytest.mark.parametrize(("sealed", "plain"), list(BY_LANGFUSE.items()))
def test_it_opens_what_langfuse_sealed(sealed: str, plain: str) -> None:
    assert langfuse_keys.open_value(sealed, ZEROS) == plain
    assert langfuse_keys.open_value(sealed, "ab" * 32) is None, "another key does not open it"


def test_what_it_seals_opens_under_its_key_only() -> None:
    sealed = langfuse_keys.seal("a secret", "ab" * 32)

    iv, ciphertext, tag = sealed.split(":")
    assert (len(iv), len(tag)) == (24, 32)
    assert len(ciphertext) == 2 * len("a secret")
    assert langfuse_keys.open_value(sealed, "ab" * 32) == "a secret"
    assert langfuse_keys.open_value(sealed, ZEROS) is None
    assert langfuse_keys.seal("a secret", "ab" * 32) != sealed, "a new iv each time"


def test_a_value_that_holds_no_text_is_sealed_again_byte_for_byte(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not UTF-8: it neither stops the upgrade (Langfuse is stopped by then) nor is left under the old key."""
    raw = b"\xff\xfe not text"
    value = langfuse_keys._sealed(raw, ZEROS)  # noqa: SLF001
    column = langfuse_keys.Column("llm_api_keys", "secret_key", "text")
    monkeypatch.setattr(langfuse_keys, "columns", lambda db, docker="docker": [column])
    monkeypatch.setattr(langfuse_keys, "sealed_in", lambda col, db, docker="docker": [value])

    found = langfuse_keys.survey("langfuse", ZEROS, "ab" * 32)

    assert langfuse_keys.open_value(value, ZEROS) is None, "no text: open_value says so, it does not raise"
    assert (found.moved, found.other) == (1, 0)
    (_, old, again), = found.replacements
    assert old == value and langfuse_keys._opened(again, "ab" * 32) == raw  # noqa: SLF001


def test_the_published_values_are_env_gens() -> None:
    for name, value in langfuse_keys.PUBLISHED.items():
        assert env_gen.PUBLISHED_DATA_KEYS[name] == value
    assert langfuse_keys.published(PUBLISHED_ENV) == ["LANGFUSE_SALT", "LANGFUSE_ENCRYPTION_KEY"]
    assert langfuse_keys.published({**PUBLISHED_ENV, "LANGFUSE_SALT": "own"}) == ["LANGFUSE_ENCRYPTION_KEY"]
    assert langfuse_keys.published({}) == []
    value = langfuse_keys.new_value()
    assert len(bytes.fromhex(value)) == len(bytes.fromhex(ZEROS)), "as long as Langfuse's key must be"


# ── When the step leaves the keys ─────────────────────────────────


@pytest.fixture
def quiet(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    stopped: list[str] = []
    monkeypatch.setattr(compose, "stop", lambda ctx, services=None: stopped.extend(services or []) or 0)
    monkeypatch.setattr(langfuse_keys, "replace_keys", lambda *a, **k: pytest.fail("nothing to replace"))
    monkeypatch.setattr(backend_tool, "record_event", lambda *a, **k: True)
    return stopped


def test_a_development_stack_keeps_its_published_key(tmp_path: Path, quiet: list[str]) -> None:
    env_path = _write_env(tmp_path / ".env", {**PUBLISHED_ENV, "FADEN_BACKEND_ENVIRONMENT": "dev"})

    assert not langfuse_keys.replace_step(object(), env_path, backed_up=True)
    assert quiet == []


def test_without_the_upgrades_backup_it_leaves_them_and_says_so(
    tmp_path: Path, quiet: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    env_path = _write_env(tmp_path / ".env", PUBLISHED_ENV)
    before = env_path.read_bytes()

    assert not langfuse_keys.replace_step(object(), env_path, backed_up=False)

    said = " ".join(capsys.readouterr().out.split())
    assert "took no backup (--no-backup)" in said
    assert env_path.read_bytes() == before
    assert quiet == [], "Langfuse is not stopped"


def test_keys_of_the_installs_own_are_left(tmp_path: Path, quiet: list[str]) -> None:
    own = {"LANGFUSE_SALT": "own", "LANGFUSE_ENCRYPTION_KEY": "ab" * 32}
    env_path = _write_env(tmp_path / ".env", {**PUBLISHED_ENV, **own})

    assert not langfuse_keys.replace_step(object(), env_path, backed_up=True)
    assert quiet == []


def test_langfuse_on_the_servers_own_database_keeps_its_keys(
    tmp_path: Path, quiet: list[str], capsys: pytest.CaptureFixture[str],
) -> None:
    """Its tables were not moved: the upgrade's backup leaves that database out, so it holds no old seal."""
    on_server = {**PUBLISHED_ENV, "LANGFUSE_DATABASE_URL": "postgresql://postgres:pw@postgres:5432/postgres"}
    env_path = _write_env(tmp_path / ".env", on_server)
    before = env_path.read_bytes()

    assert not langfuse_keys.replace_step(object(), env_path, backed_up=True)

    said = " ".join(capsys.readouterr().out.split())
    assert "still runs on the database postgres" in said and "leaves them" in said
    assert env_path.read_bytes() == before
    assert quiet == [], "Langfuse is not stopped"


def test_langfuse_that_does_not_stop_keeps_its_keys(
    tmp_path: Path, quiet: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(compose, "stop", lambda ctx, services=None: 1)
    env_path = _write_env(tmp_path / ".env", PUBLISHED_ENV)
    before = env_path.read_bytes()

    assert not langfuse_keys.replace_step(object(), env_path, backed_up=True)
    assert env_path.read_bytes() == before


# ── Against a real Postgres ───────────────────────────────────────

KEY = langfuse_keys.KEY
OTHER_KEY = "cd" * 32


def _langfuse_tables(db: SimpleNamespace) -> dict[str, Any]:  # noqa: F811
    """Tables like Langfuse's: sealed values as text, in JSON, in an array, and one under another key."""
    provider = langfuse_keys.seal("sk-openai-1", ZEROS)
    header = langfuse_keys.seal('{"X-Api-Key": "h-1"}', ZEROS)
    sso = langfuse_keys.seal("client-secret-1", ZEROS)
    webhook = langfuse_keys.seal("whsec-1", ZEROS)
    tagged = langfuse_keys.seal("tag-secret", ZEROS)
    earlier = langfuse_keys.seal("from-an-earlier-key", OTHER_KEY)
    db.sql(
        "CREATE TABLE llm_api_keys (id text PRIMARY KEY, secret_key text NOT NULL, "  # noqa: S608 -- test values
        "extra_headers varchar(400), display_secret_key text);"
        "CREATE TABLE sso_configs (domain text PRIMARY KEY, auth_config jsonb);"
        "CREATE TABLE actions (id text PRIMARY KEY, config json);"
        "CREATE TABLE tagged (id int PRIMARY KEY, secrets text[]);"
        f"INSERT INTO llm_api_keys VALUES ('k1', '{provider}', '{header}', '...-1'),"
        f" ('k2', '{earlier}', NULL, 'not:sealed:at all');"
        "INSERT INTO sso_configs VALUES "
        f"('example.com', '{{\"clientId\": \"c\", \"clientSecret\": \"{sso}\"}}');"
        f"INSERT INTO actions VALUES ('a1', '{{\"url\": \"https://hook\", \"secret\":  \"{webhook}\"}}');"
        f"INSERT INTO tagged VALUES (1, ARRAY['plain', '{tagged}']);",
        "langfuse",
    )
    return {"provider": provider, "header": header, "sso": sso, "webhook": webhook, "tagged": tagged,
            "earlier": earlier}


def _values(db: SimpleNamespace) -> dict[str, str]:  # noqa: F811
    row = db.sql(
        "SELECT json_build_object('provider', (SELECT secret_key FROM llm_api_keys WHERE id='k1'),"
        " 'header', (SELECT extra_headers FROM llm_api_keys WHERE id='k1'),"
        " 'earlier', (SELECT secret_key FROM llm_api_keys WHERE id='k2'),"
        " 'display', (SELECT display_secret_key FROM llm_api_keys WHERE id='k2'),"
        " 'sso', (SELECT auth_config->>'clientSecret' FROM sso_configs),"
        " 'client', (SELECT auth_config->>'clientId' FROM sso_configs),"
        " 'webhook', (SELECT config->>'secret' FROM actions),"
        " 'webhook_text', (SELECT config::text FROM actions),"
        " 'tagged', (SELECT secrets[2] FROM tagged), 'plain', (SELECT secrets[1] FROM tagged));",
        "langfuse",
    )
    return json.loads(row)


@needs_docker
def test_every_value_the_published_key_sealed_is_sealed_under_the_new_one(
    db: SimpleNamespace, tmp_path: Path,  # noqa: F811
) -> None:
    before = _langfuse_tables(db)
    env_path = _write_env(tmp_path / ".env", PUBLISHED_ENV)

    done = langfuse_keys.replace_keys(env_path)

    env = read_env_file(env_path)
    new_key = env[KEY]
    assert env["LANGFUSE_SALT"] != "mysalt"
    assert new_key != ZEROS
    assert (done.moved, done.other) == (5, 1)
    after = _values(db)
    expected = {"provider": "sk-openai-1", "header": '{"X-Api-Key": "h-1"}', "sso": "client-secret-1",
                "webhook": "whsec-1", "tagged": "tag-secret"}
    for name, plain in expected.items():
        assert after[name] != before[name]
        assert langfuse_keys.open_value(after[name], new_key) == plain, name
    assert after["earlier"] == before["earlier"], "sealed under another key: left as it was"
    assert (after["display"], after["client"], after["plain"]) == ("not:sealed:at all", "c", "plain")
    assert '"url": "https://hook", "secret":  "' in after["webhook_text"], "json keeps its text"
    assert langfuse_keys.published(env) == []


@needs_docker
def test_a_failed_write_changes_nothing(
    db: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    before = _langfuse_tables(db)
    # A constraint the new value breaks: the last of the statements fails.
    db.sql(f"ALTER TABLE tagged ADD CONSTRAINT kept CHECK (secrets[2] = '{before['tagged']}');", "langfuse")
    env_path = _write_env(tmp_path / ".env", PUBLISHED_ENV)
    env_before = env_path.read_bytes()

    with pytest.raises(langfuse_keys.KeysNotReplaced, match="could not be sealed again") as caught:
        langfuse_keys.replace_keys(env_path)

    assert before["tagged"] not in str(caught.value), "psql's quoted statement is left out"
    assert env_path.read_bytes() == env_before
    after = _values(db)
    for name in ("provider", "header", "sso", "webhook", "tagged"):
        assert after[name] == before[name], name


@needs_docker
@pytest.mark.parametrize("error", [PermissionError, RuntimeError], ids=["os-error", "any-other"])
def test_when_env_cannot_be_written_the_values_are_sealed_under_the_old_key_again(
    db: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[Exception],  # noqa: F811
) -> None:
    _langfuse_tables(db)
    env_path = _write_env(tmp_path / ".env", PUBLISHED_ENV)
    env_before = env_path.read_bytes()

    def fails(*_: Any, **__: Any) -> None:
        raise error

    monkeypatch.setattr(langfuse_keys, "set_env_values", fails)

    with pytest.raises(langfuse_keys.KeysNotReplaced, match=r"\.env could not be written"):
        langfuse_keys.replace_keys(env_path)

    assert env_path.read_bytes() == env_before
    after = _values(db)
    assert langfuse_keys.open_value(after["provider"], ZEROS) == "sk-openai-1"
    assert langfuse_keys.open_value(after["sso"], ZEROS) == "client-secret-1"


@needs_docker
def test_when_a_step_after_the_env_write_fails_the_new_seal_stays(
    db: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """.env took the new key and its key record step failed: the stored values stay sealed under the new key."""
    _langfuse_tables(db)
    env_path = _write_env(tmp_path / ".env", PUBLISHED_ENV)
    from faden_cli.core import key_record  # noqa: PLC0415

    def fails(*_: Any, **__: Any) -> None:
        raise OSError("the key record could not be written")

    monkeypatch.setattr(key_record, "carry", fails)

    done = langfuse_keys.replace_keys(env_path)

    new_key = read_env_file(env_path)[KEY]
    assert new_key != ZEROS, ".env holds the new key"
    assert done.moved == 5
    assert langfuse_keys.open_value(_values(db)["provider"], new_key) == "sk-openai-1", "not sealed back"


@needs_docker
def test_without_langfuses_database_only_env_changes(db: SimpleNamespace, tmp_path: Path) -> None:  # noqa: F811
    db.sql("DROP DATABASE langfuse;")
    env_path = _write_env(tmp_path / ".env", PUBLISHED_ENV)

    done = langfuse_keys.replace_keys(env_path)

    assert done.moved == 0
    assert langfuse_keys.published(read_env_file(env_path)) == []


@needs_docker
def test_the_step_stops_langfuse_says_what_it_did_and_records_it(
    db: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    _langfuse_tables(db)
    stopped: list[str] = []
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(compose, "stop", lambda ctx, services=None: stopped.extend(services or []) or 0)
    monkeypatch.setattr(
        backend_tool, "record_event", lambda *a, **k: recorded.append({"args": a, **k}) or True,
    )
    env_path = _write_env(tmp_path / ".env", PUBLISHED_ENV)

    assert langfuse_keys.replace_step(object(), env_path, backed_up=True)

    assert stopped == ["langfuse-web", "langfuse-worker"]
    said = " ".join(capsys.readouterr().out.split())
    assert "5 stored values are sealed under the new key" in said
    assert "1 value in Langfuse's database was sealed under an earlier key" in said
    assert "No backup holds the new keys yet: once the upgrade is done, run faden backup." in said
    new = read_env_file(env_path)
    assert new[KEY] not in said
    assert new["LANGFUSE_SALT"] not in said
    assert recorded == [{
        "args": ("secrets.langfuse_keys", "install", "langfuse"),
        "metadata": {"keys": ["LANGFUSE_SALT", KEY], "sealed_again": 5, "unreadable": 1},
    }]


# ── In faden upgrade ──────────────────────────────────────────────


@pytest.fixture
def published_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An install still on Langfuse's published keys, and an upgrade that reaches no Docker."""
    shared = tmp_path / "shared"
    (shared / "rabbitmq").mkdir(parents=True)
    (shared / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (shared / ".env").write_text(
        "RABBITMQ_ADMIN_USER=admin\nRABBITMQ_ADMIN_PASS=adminpw\nRABBITMQ_BACKEND_PASS=backendpw\n"
        "RABBITMQ_API_PASS=apipw\n" + DATA_KEY_LINES
        # After the data keys, whose own Langfuse lines they replace.
        + "".join(f"{k}={v}\n" for k, v in PUBLISHED_ENV.items()),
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


def test_an_upgrade_without_a_backup_leaves_them(published_install: Path) -> None:
    flags = ["-y", "--no-backup", "--no-build", "--skip-doctor"]
    result = CliRunner().invoke(upgrade_module.upgrade_cmd, flags)

    assert result.exit_code == 0, result.output
    assert "took no backup (--no-backup)" in " ".join(result.output.split())
    env = read_env_file(published_install / ".env")
    assert (env["LANGFUSE_SALT"], env[KEY]) == ("mysalt", ZEROS)


def test_an_upgrade_with_its_backup_replaces_them_before_the_services_start(
    published_install: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    backup = published_install / "backups" / "upgrade-1"
    monkeypatch.setattr(
        upgrade_module, "create_backup",
        lambda *a, **k: order.append("backup") or SimpleNamespace(ok=True, errors=[], backup_dir=backup),
    )
    monkeypatch.setattr(
        langfuse_keys, "replace_step",
        lambda ctx, env_path, *, backed_up: order.append(f"keys backed_up={backed_up}") or True,
    )
    monkeypatch.setattr(
        upgrade_module, "compose_up", lambda *a, **k: order.append("up") or 0,
    )

    result = CliRunner().invoke(upgrade_module.upgrade_cmd, ["-y", "--no-build", "--skip-doctor"])

    assert result.exit_code == 0, result.output
    after_backup = order[order.index("backup") + 1:]
    assert after_backup[0] == "keys backed_up=True"
    assert "up" in after_backup[1:], "the services start after the keys changed"
