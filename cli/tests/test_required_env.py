"""The compose file has no published fallback for any secret; the CLI supplies them, and keeps stored data readable.

It fell back to development values that are in the public repository (the settings master key, the MCP key and
tokens, the Langfuse keys, ``postgres``/``postgres``, Grafana ``admin``/``admin``), so an install started by hand
without them was open to anyone who read it. Each is now ``${NAME:?...}``.

Compose checks every variable of the file for every command, so an older ``.env`` must get the new ones before
anything runs compose. A key that seals stored data is never made up: every ``.env`` since 0.4.2 holds its own,
so a missing one was lost, and the commands stop until it is back.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner
from test_provenance_keys import _deploy, deployable  # noqa: F401

from faden_cli.commands import restore, upgrade
from faden_cli.core import compose, env_gen
from faden_cli.core.env_gen import (
    ALLOW_PUBLISHED_KEYS,
    CHAT_KEY,
    PUBLISHED_DATA_KEYS,
    REQUIRED_KEYS,
    DataKeysLost,
    default_env_vars,
    dev_env_vars,
    fill_dev_env,
    fill_required_env,
    lost_data_keys,
    read_env_file,
    usable_gate_token,
    write_env_file,
)

COMPOSE = Path(__file__).resolve().parents[2] / "shared" / "docker-compose.yaml"
PUBLISHED = (
    "dev-settings-master-key-change-me",
    "dev-mcp-encryption-key-change-me",
    "dev-mcp-service-token",
    "dev-skills-service-token",
    "dev-pii-service-token",
    "dev-provenance-service-token",
    "myredissecret",
    "miniosecret",
    "mysalt",
    "mysecret",
    "0" * 64,
    "postgres:postgres@",
)


def test_the_compose_file_requires_exactly_these() -> None:
    """Compose requires them, or `faden up` does for the keys it mounts as files (core/secret_files.py)."""
    from faden_cli.core.secret_files import REQUIRED  # noqa: PLC0415

    lines = COMPOSE.read_text(encoding="utf-8").splitlines()
    compose = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    assert set(re.findall(r"\$\{([A-Z0-9_]+):\?", compose)) | REQUIRED == set(REQUIRED_KEYS)


def test_the_compose_file_falls_back_to_nothing_published() -> None:
    compose = COMPOSE.read_text(encoding="utf-8")
    assert [value for value in PUBLISHED if value in compose] == []
    for key in REQUIRED_KEYS:
        assert not re.search(r"\$\{" + key + r":-", compose), key


@pytest.mark.parametrize("values", [default_env_vars(), dev_env_vars()], ids=["deploy", "dev"])
def test_deploy_and_dev_write_every_required_key(values: dict[str, str]) -> None:
    assert [key for key in REQUIRED_KEYS if not values.get(key)] == []


def test_deploy_writes_nothing_published() -> None:
    values = default_env_vars()
    assert [key for key in REQUIRED_KEYS if any(value in values[key] for value in PUBLISHED)] == []


def _older(tmp_path: Path, *missing: str, **extra: str) -> Path:
    values = {k: v for k, v in default_env_vars().items() if k not in missing}
    values.update(extra)
    env = tmp_path / ".env"
    write_env_file(env, values)
    return env


def test_an_upgrade_keeps_what_the_install_has(tmp_path: Path) -> None:
    env = _older(tmp_path)
    before = read_env_file(env)

    assert fill_required_env(env, profiles=["mcp"]) == []

    assert read_env_file(env) == before


#: Every way a line can be gone: not there, empty, or in a form compose reads and the CLI does not.
LOST = {
    "missing": lambda key, value: "",
    "empty": lambda key, value: f"{key}=\n",
    "spaces": lambda key, value: f"{key}=   \n",
    "export": lambda key, value: f"export {key}={value}\n",
}


def _lose(env: Path, key: str, how: str) -> str:
    """Change the line of *key* in *env*; the value it had."""
    value = read_env_file(env)[key]
    lines = env.read_text(encoding="utf-8").splitlines(keepends=True)
    text = "".join(LOST[how](key, value) if line.startswith(f"{key}=") else line for line in lines)
    env.write_text(text, encoding="utf-8")
    return value


@pytest.mark.parametrize("how", LOST)
@pytest.mark.parametrize("key", [*PUBLISHED_DATA_KEYS, CHAT_KEY])
def test_a_lost_key_that_seals_data_is_never_made_up(tmp_path: Path, key: str, how: str) -> None:
    """The published value can be read by anyone, and a new one leaves the old data closed: the file stays as it is."""
    env = _older(tmp_path)
    value = _lose(env, key, how)
    before = env.read_bytes()

    with pytest.raises(DataKeysLost) as caught:
        fill_required_env(env, profiles=["mcp"])

    assert env.read_bytes() == before
    assert caught.value.keys == [key] and key in str(caught.value)
    assert value not in str(caught.value), "a key is never shown"
    assert ("Remove the word export" in str(caught.value)) is (how == "export")
    assert ("from a backup" in str(caught.value)) is (how != "export")


def test_the_message_says_where_a_value_is_still_held(tmp_path: Path) -> None:
    """The key's own file (core/secret_files.py) outlives its line: every compose command leaves it alone."""
    env = _older(tmp_path)
    value = _lose(env, CHAT_KEY, "missing")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / CHAT_KEY).write_text(value, encoding="utf-8")

    with pytest.raises(DataKeysLost, match=r"secrets.* still holds a value for FADEN_GATEWAY_ENCRYPTION_KEY") as caught:
        fill_required_env(env)
    # The file is the right source: newer than a backup from before a rotation (which would bring an old key back).
    assert "the one the services last started with" in str(caught.value)
    assert "from a backup" not in str(caught.value) and value not in str(caught.value)


def test_an_install_allowed_to_run_on_the_published_keys_keeps_them(tmp_path: Path) -> None:
    env = _older(tmp_path, *PUBLISHED_DATA_KEYS, HF_CACHE_DIR="/srv/hf", **{ALLOW_PUBLISHED_KEYS: "true"})

    notes = fill_required_env(env, profiles=["mcp"])

    after = read_env_file(env)
    assert {key: after[key] for key in PUBLISHED_DATA_KEYS} == PUBLISHED_DATA_KEYS
    assert after["HF_CACHE_DIR"] == "/srv/hf", "nothing else changes"
    assert len(notes) == len(PUBLISHED_DATA_KEYS) and all("faden secrets rotate" in note for note in notes)


def test_that_permission_says_nothing_about_the_chats(tmp_path: Path) -> None:
    env = _older(tmp_path, CHAT_KEY, **{ALLOW_PUBLISHED_KEYS: "true"})
    with pytest.raises(DataKeysLost, match=CHAT_KEY):
        fill_required_env(env)


def test_mcp_s_key_is_not_missed_where_mcp_is_off(tmp_path: Path) -> None:
    env = _older(tmp_path, "FADEN_MCP_ENCRYPTION_KEY")
    assert fill_required_env(env, profiles=[]) == []
    key = read_env_file(env)["FADEN_MCP_ENCRYPTION_KEY"]
    assert key and key not in PUBLISHED_DATA_KEYS.values()
    assert ALLOW_PUBLISHED_KEYS not in read_env_file(env)


@pytest.mark.parametrize("profiles", [[], ["mcp"], ["pii", "mcp", "skills", "provenance"]])
def test_what_deploy_writes_lacks_none_of_them(profiles: list[str]) -> None:
    assert lost_data_keys(default_env_vars(profiles=profiles), profiles=profiles) == []


# ── The commands: they stop before they change or start anything ──


def _upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *flags: str) -> Any:
    """``faden upgrade`` of an install at *tmp_path*, with every step that writes or reaches Docker failing the test."""
    (tmp_path / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    config = tmp_path / "faden.yaml"
    config.write_text(
        f"version: 1\ninstall_dir: {tmp_path.as_posix()}\ncompose_file: docker-compose.yaml\nprofiles: [mcp]\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FADEN_CONFIG", str(config))
    monkeypatch.setattr(compose, "has_nvidia_gpu", lambda: False)

    def reached(*_a: object, **_k: object) -> None:
        pytest.fail("the upgrade went on")

    monkeypatch.setattr(compose, "foreign_containers", reached)
    for name in ("create_backup", "compose_up", "write_env_file"):
        monkeypatch.setattr(upgrade, name, reached)
    return CliRunner().invoke(upgrade.upgrade_cmd, ["--skip-doctor", *flags])


@pytest.mark.parametrize("flags", [["-y"], ["-y", "--no-backup"], ["--dry-run"]], ids=" ".join)
def test_the_upgrade_stops_before_anything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]) -> None:
    env = _older(tmp_path)
    _lose(env, "FADEN_BACKEND_SETTINGS_MASTER_KEY", "missing")
    before = env.read_bytes()

    result = _upgrade(tmp_path, monkeypatch, *flags)

    assert result.exit_code == 1, result.output
    assert "has no value for FADEN_BACKEND_SETTINGS_MASTER_KEY" in " ".join(result.output.split())
    assert "Proceed" not in result.output, "nothing to decide"
    assert env.read_bytes() == before


def test_a_deploy_on_an_existing_env_stops_too(deployable: Path) -> None:  # noqa: F811
    assert _deploy(deployable).exit_code == 0
    env = deployable / "shared" / ".env"
    _lose(env, "LANGFUSE_SALT", "empty")
    before = env.read_bytes()

    result = _deploy(deployable)

    assert result.exit_code == 1, result.output
    assert "LANGFUSE_SALT" in result.output
    assert env.read_bytes() == before


#: The exit a restore test's stand-in gives where the restore would start changing things.
_REACHED = 7


def _backup_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, values: dict[str, str],
) -> tuple[Path, list[str]]:
    """A backup whose ``.env.bak`` holds *values*; past the checks, the restore exits :data:`_REACHED`."""
    folder = tmp_path / "backup"
    folder.mkdir()
    write_env_file(folder / ".env.bak", values)
    manifest = {"databases": {}, "env_snapshot": ".env.bak"}
    monkeypatch.setattr(restore, "read_manifest", lambda _source: manifest)
    monkeypatch.setattr(restore, "verify_backup", lambda *_a: [])
    config = SimpleNamespace(profiles=[], install_dir=str(tmp_path))
    monkeypatch.setattr(restore, "load_config", lambda: config)
    reached: list[str] = []

    def build(_cfg: object) -> None:
        reached.append("restore")
        raise SystemExit(_REACHED)

    monkeypatch.setattr(restore, "build_context_from_config", build)
    return folder, reached


def test_a_restore_stops_before_anything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The backup's own ``.env``: it would go in after the databases were swapped."""
    values = {key: value for key, value in default_env_vars().items() if key != CHAT_KEY}
    folder, reached = _backup_with(tmp_path, monkeypatch, values)

    result = CliRunner().invoke(restore.restore_cmd, [str(folder), "-y"])
    assert result.exit_code == 1 and reached == [], result.output
    assert CHAT_KEY in result.output and "--skip-env" in result.output

    for flag in ("--skip-env", "--db-only"):
        kept = CliRunner().invoke(restore.restore_cmd, [str(folder), "-y", flag])
        assert kept.exit_code == _REACHED, f"{flag} keeps .env"


#: Tokens set by hand that a gate does not start with (gate/run.sh): too short; base64 as openssl writes it.
_UNUSABLE_TOKENS = ["set-by-hand", "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789+/AbCdEfGh=="]


@pytest.mark.parametrize("token", _UNUSABLE_TOKENS)
def test_a_backup_s_unusable_gate_token_does_not_stop_the_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str,
) -> None:
    """It seals nothing: restore_env puts a new one in with .env (test_backup_keys_r0.py)."""
    folder, reached = _backup_with(tmp_path, monkeypatch, {**default_env_vars(), "FADEN_LOKI_TOKEN": token})

    result = CliRunner().invoke(restore.restore_cmd, [str(folder), "-y"])

    assert result.exit_code == _REACHED and reached == ["restore"], result.output


_HAND_SET = b"FADEN_LOKI_TOKEN=set-by-hand"
_NEW = b"FADEN_LOKI_TOKEN=" + b"q" * 64


def _glued(data: bytes) -> tuple[bytes, list[str]]:
    """A renewal that drops the token line's ending (F64): the next line joins the new token."""
    return data.replace(_HAND_SET + b"\n", _NEW), ["FADEN_LOKI_TOKEN"]


def _shadowed(data: bytes) -> tuple[bytes, list[str]]:
    """A renewal of the line a later bare FADEN_LOKI_TOKEN line shadows (F69): the token stays empty."""
    return data.replace(_HAND_SET + b"\n", _NEW + b"\n"), ["FADEN_LOKI_TOKEN"]


@pytest.mark.parametrize("case", [
    (b"\n", b"", None, False),
    (b"\x0c", b"", None, True),  # compose's .env reader ends no line there: the token in another value
    (b"\n", b"", _glued, True),
    (b"\n", b"FADEN_LOKI_TOKEN\n", None, False),  # the bare line counts: nothing to renew
    (b"\n", b"FADEN_LOKI_TOKEN\n", _shadowed, True),
])
def test_the_restore_tries_the_token_renewal_before_anything_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: tuple[bytes, bytes, Any, bool],
) -> None:
    """The token line's ending, what follows it, the renewal, whether the restore stops before anything."""
    ending, tail, renewal, stops = case
    values = {**default_env_vars(), "FADEN_LOKI_TOKEN": "set-by-hand"}
    folder, reached = _backup_with(tmp_path, monkeypatch, values)
    env = folder / ".env.bak"
    env.write_bytes(env.read_bytes().replace(_HAND_SET + b"\n", _HAND_SET + ending) + tail)
    assert _HAND_SET + ending in env.read_bytes()
    if renewal is not None:
        monkeypatch.setattr(env_gen, "renew_gate_tokens", renewal)

    result = CliRunner().invoke(restore.restore_cmd, [str(folder), "-y"])

    if stops:
        said = " ".join(result.output.split())
        assert result.exit_code == 1 and reached == [], result.output
        assert "does not read the same with new gate tokens" in said and "Nothing was changed." in said
    else:
        assert result.exit_code == _REACHED and reached == ["restore"], result.output


@pytest.mark.parametrize("token", _UNUSABLE_TOKENS)
def test_the_fill_leaves_an_unusable_gate_token_as_it_is(tmp_path: Path, token: str) -> None:
    """The live .env: the next command that starts services names it (secret_files.UnusableToken)."""
    env = tmp_path / ".env"
    write_env_file(env, {**default_env_vars(), "FADEN_LOKI_TOKEN": token})

    assert fill_required_env(env) == []
    assert read_env_file(env)["FADEN_LOKI_TOKEN"] == token
    assert not usable_gate_token(token)


def test_a_token_group_holds_one_value(tmp_path: Path) -> None:
    env = _older(tmp_path, "FADEN_GATEWAY_SKILLS_SERVICE_TOKEN", "FADEN_BACKEND_SKILLS_SERVICE_TOKEN")
    kept = read_env_file(env)["FADEN_SKILLS_SERVICE_TOKEN"]

    fill_required_env(env)

    after = read_env_file(env)
    assert after["FADEN_GATEWAY_SKILLS_SERVICE_TOKEN"] == after["FADEN_BACKEND_SKILLS_SERVICE_TOKEN"] == kept


def test_a_new_postgres_password_reaches_langfuse(tmp_path: Path) -> None:
    env = _older(tmp_path, "POSTGRES_PASSWORD")

    fill_required_env(env)

    after = read_env_file(env)
    assert after["POSTGRES_PASSWORD"] and after["POSTGRES_PASSWORD"] != "postgres"
    assert after["LANGFUSE_DATABASE_URL"] == f"postgresql://postgres:{after['POSTGRES_PASSWORD']}@postgres:5432/langfuse"


def test_an_empty_value_counts_as_missing(tmp_path: Path) -> None:
    env = _older(tmp_path, FADEN_MCP_SERVICE_TOKEN="", FADEN_GATEWAY_MCP_SERVICE_TOKEN="", FADEN_BACKEND_MCP_SERVICE_TOKEN="")
    fill_required_env(env)
    text = env.read_text(encoding="utf-8")
    assert text.count("FADEN_MCP_SERVICE_TOKEN=") == 1, "rewritten in place"
    assert read_env_file(env)["FADEN_MCP_SERVICE_TOKEN"]


def test_a_development_env_gets_the_development_values(tmp_path: Path) -> None:
    values = {k: v for k, v in dev_env_vars().items() if not k.startswith(("FADEN_MCP_", "FADEN_SKILLS_"))}
    values["FADEN_MCP_ENCRYPTION_KEY"] = "kept-as-it-is"
    env = tmp_path / ".env"
    write_env_file(env, values)

    added = fill_dev_env(env)

    after = read_env_file(env)
    assert "FADEN_MCP_ENCRYPTION_KEY" not in added and after["FADEN_MCP_ENCRYPTION_KEY"] == "kept-as-it-is"
    assert after["FADEN_MCP_SERVICE_TOKEN"] == "dev-mcp-service-token"
    assert [key for key in REQUIRED_KEYS if not after.get(key)] == []


def test_an_older_install_keeps_its_machines_connected_the_pepper_is_the_master_key(tmp_path: Path) -> None:
    """The machines' credential hashes were keyed with the master key; the new setting must hold that value."""
    env = _older(tmp_path, "FADEN_BACKEND_CREDENTIAL_PEPPER", FADEN_BACKEND_SETTINGS_MASTER_KEY="this-installs-own-master-key")

    fill_required_env(env)

    assert read_env_file(env)["FADEN_BACKEND_CREDENTIAL_PEPPER"] == "this-installs-own-master-key"


def test_an_install_on_the_published_master_key_gets_that_as_its_pepper(tmp_path: Path) -> None:
    env = _older(
        tmp_path, "FADEN_BACKEND_SETTINGS_MASTER_KEY", "FADEN_BACKEND_CREDENTIAL_PEPPER",
        **{ALLOW_PUBLISHED_KEYS: "true"},
    )

    fill_required_env(env)

    after = read_env_file(env)
    assert after["FADEN_BACKEND_CREDENTIAL_PEPPER"] == after["FADEN_BACKEND_SETTINGS_MASTER_KEY"] == (
        PUBLISHED_DATA_KEYS["FADEN_BACKEND_SETTINGS_MASTER_KEY"]
    )


def test_a_pepper_that_is_set_is_never_replaced(tmp_path: Path) -> None:
    env = _older(tmp_path, FADEN_BACKEND_CREDENTIAL_PEPPER="the-pepper-from-before")

    fill_required_env(env)

    assert read_env_file(env)["FADEN_BACKEND_CREDENTIAL_PEPPER"] == "the-pepper-from-before"


def test_a_new_install_gets_a_pepper_of_its_own() -> None:
    values = default_env_vars()
    assert values["FADEN_BACKEND_CREDENTIAL_PEPPER"] != values["FADEN_BACKEND_SETTINGS_MASTER_KEY"]


def test_regenerating_env_keeps_the_pepper(tmp_path: Path) -> None:
    env = _older(tmp_path, FADEN_BACKEND_CREDENTIAL_PEPPER="the-pepper-from-before")
    write_env_file(env, default_env_vars(), preserve_secrets=True)
    assert read_env_file(env)["FADEN_BACKEND_CREDENTIAL_PEPPER"] == "the-pepper-from-before"


def test_a_development_env_gets_the_master_key_as_its_pepper(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("FADEN_BACKEND_SETTINGS_MASTER_KEY=a-dev-stacks-key\n", encoding="utf-8")
    fill_dev_env(env)
    assert read_env_file(env)["FADEN_BACKEND_CREDENTIAL_PEPPER"] == "a-dev-stacks-key"
