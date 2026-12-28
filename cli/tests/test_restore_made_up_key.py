"""A restore refuses a sealing key made up for a line the backup lacks, before any compose command writes the files.

``fill_required_env`` makes up MCP's key when MCP is off and the backup's ``.env`` has none. The restore's next
step writes Postgres' password from the restored ``.env`` through compose, and every compose command writes the
keys' files first. A restore keeps the files' old values to put them back, so that write was allowed to replace
the file that held the key MCP's stored data is sealed with; the check after it then found file and ``.env``
equal (architecture review, 22 December 2026). Now the check comes before that write (ASVS 5.0 V13.3.1).

The database steps are faked; the keys' files, the kept copies and the going back are real.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from faden_cli.commands import restore
from faden_cli.core import backend_tool, env_gen, provenance_keys, restore_swap, secret_files
from faden_cli.core.backup import EnvSnapshot, Prepared
from faden_cli.core.compose import ComposeContext
from faden_cli.core.env_gen import read_env_file, write_env_file

SHARED = Path(__file__).resolve().parents[2] / "shared"
MASTER, CHAT, MCP, PEPPER = (
    "FADEN_BACKEND_SETTINGS_MASTER_KEY", "FADEN_GATEWAY_ENCRYPTION_KEY", "FADEN_MCP_ENCRYPTION_KEY",
    "FADEN_BACKEND_CREDENTIAL_PEPPER",
)
#: Langfuse's keys seal its own data; a restore needs them in the backup's .env (env_gen.lost_data_keys).
LANGFUSE = {"LANGFUSE_SALT": "salt", "LANGFUSE_ENCRYPTION_KEY": "0" * 64}
LOKI, PROMETHEUS = "FADEN_LOKI_TOKEN", "FADEN_PROMETHEUS_TOKEN"
LIVE = {MASTER: "master-key-now", CHAT: "chat-key-now", MCP: "mcp-key-now", PEPPER: "pepper-now", **LANGFUSE,
        LOKI: "l" * 64, PROMETHEUS: "p" * 64}
#: The fixture fakes it; a backup from before the gates needs the real one.
REAL_FILL_REQUIRED_ENV = env_gen.fill_required_env
#: The backup's .env: taken while MCP was off, so without MCP's key.
BACKUP = {MASTER: "the-backups-master-key", CHAT: "the-backups-chat-key", PEPPER: "the-backups-pepper", **LANGFUSE}


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    root = tmp_path / "install"
    root.mkdir()
    (root / "docker-compose.yaml").write_text(
        (SHARED / "docker-compose.yaml").read_text(encoding="utf-8"), encoding="utf-8",
    )
    write_env_file(root / ".env", LIVE)
    ctx = ComposeContext(compose_files=[root / "docker-compose.yaml"], env_file=root / ".env", project_dir=root)
    ctx.write_secret_files()
    source = tmp_path / "backup"
    source.mkdir()
    write_env_file(source / ".env.bak", BACKUP)
    state = SimpleNamespace(root=root, steps=[])

    def restore_env(_backup: Path, env_path: Path, *, taken: EnvSnapshot, **_: object) -> bool:
        env_path.write_bytes(taken.env)  # what the restore read before anything stopped
        return True

    def fill_required_env(env_path: Path, **_: object) -> list[str]:
        """As with MCP off: a new random value for the line the backup's .env lacks."""
        write_env_file(env_path, {**read_env_file(env_path), MCP: "made-up-by-the-restore"})
        return [f"{MCP} was missing; a new random value was written."]

    def sync_postgres_password(ctx: ComposeContext, env_path: Path) -> None:
        """Its `docker compose up postgres`, which writes the keys' files first (ComposeContext.base_cmd)."""
        state.steps.append(("postgres password", read_env_file(env_path).get(MCP)))
        ctx.write_secret_files()

    def up(_ctx: object, *, services: list[str] | None = None, **_: object) -> int:
        state.steps.append(("up", services))
        return 0

    monkeypatch.setattr(restore, "load_config", lambda: SimpleNamespace(profiles=[]))
    monkeypatch.setattr(restore, "build_context_from_config", lambda cfg: ctx)
    monkeypatch.setattr(
        restore, "read_manifest",
        lambda path: {"databases": {"faden_backend": {}}, "volumes": [], "env_snapshot": ".env.bak"},
    )
    monkeypatch.setattr(restore, "verify_backup", lambda path, manifest: [])
    monkeypatch.setattr(restore, "service_names", lambda ctx: ["nginx", "postgres", "backend"])
    monkeypatch.setattr(restore, "compose_stop", lambda *a, **k: 0)
    monkeypatch.setattr(restore, "compose_restart", lambda *a, **k: 0)
    monkeypatch.setattr(restore, "compose_up", up)
    monkeypatch.setattr(restore, "compose_ps", lambda ctx: [])
    monkeypatch.setattr(restore, "prepare_restore", lambda *a, **k: Prepared(["faden_backend"], {"faden_backend": 1}, [], []))
    monkeypatch.setattr(restore_swap, "swap_in", lambda *a, **k: [restore_swap.Swapped("faden_backend", True)])
    monkeypatch.setattr(restore_swap, "swap_back", lambda *a, **k: [])
    monkeypatch.setattr(restore_swap, "drop_old", lambda *a, **k: [])
    monkeypatch.setattr(restore, "restore_env", restore_env)
    monkeypatch.setattr(restore, "_sync_postgres_password", sync_postgres_password)
    monkeypatch.setattr(restore, "_regenerate_rmq_definitions", lambda *a, **k: None)
    monkeypatch.setattr(env_gen, "fill_required_env", fill_required_env)
    monkeypatch.setattr(provenance_keys, "ensure_step", lambda *a, **k: None)
    monkeypatch.setattr(backend_tool, "record_event", lambda *a, **k: True)
    return state


def test_a_key_made_up_for_a_line_the_backup_lacks_never_reaches_its_file(
    tmp_path: Path, install: SimpleNamespace,
) -> None:
    result = CliRunner().invoke(restore.restore_cmd, [str(tmp_path / "backup"), "-y"])
    text = " ".join(result.output.split())

    assert result.exit_code == 1, result.output
    assert "Restore complete." not in text
    assert MCP in text and "--skip-env" in text
    assert (install.root / "secrets" / MCP).read_text(encoding="utf-8") == "mcp-key-now"
    assert ("postgres password", "made-up-by-the-restore") not in install.steps, "refused before any compose command"
    assert read_env_file(install.root / ".env") == LIVE, "the .env went back"
    assert (install.root / "secrets" / MASTER).read_text(encoding="utf-8") == "master-key-now", "the files went back"


def test_a_backup_with_the_key_is_restored(tmp_path: Path, install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """The backup's own values may replace the files: its data is what the restore puts in."""
    write_env_file(tmp_path / "backup" / ".env.bak", {**BACKUP, MCP: "the-backups-mcp-key"})
    monkeypatch.setattr(env_gen, "fill_required_env", lambda *a, **k: [])

    result = CliRunner().invoke(restore.restore_cmd, [str(tmp_path / "backup"), "-y"])

    assert result.exit_code == 0, result.output
    assert "Restore complete." in result.output
    assert (install.root / "secrets" / MCP).read_text(encoding="utf-8") == "the-backups-mcp-key"


def test_a_backup_from_before_the_gates_gets_new_tokens_in_their_files(
    tmp_path: Path, install: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backup's .env without the tokens: the restore makes them up; the next compose command writes them.

    fill_required_env makes them up, so no gate meets an empty file. The services that had the old ones are
    recreated by the next faden up.
    """
    write_env_file(tmp_path / "backup" / ".env.bak", {**BACKUP, MCP: "the-backups-mcp-key"})
    monkeypatch.setattr(env_gen, "fill_required_env", REAL_FILL_REQUIRED_ENV)

    result = CliRunner().invoke(restore.restore_cmd, [str(tmp_path / "backup"), "-y"])

    assert result.exit_code == 0, result.output
    restored = read_env_file(install.root / ".env")
    for key in (LOKI, PROMETHEUS):
        held = (install.root / "secrets" / key).read_text(encoding="utf-8")
        assert len(held) >= env_gen.GATE_TOKEN_MIN and held == restored[key] != LIVE[key], key
    users = {*secret_files.TOKEN_USERS[LOKI], *secret_files.TOKEN_USERS[PROMETHEUS]}
    assert set(secret_files.pending_recreate(install.root)) == users, "the next faden up recreates them"
