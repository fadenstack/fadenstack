"""The keys that open content reach the services as files, not as their environment (admin guardrails, 6.2).

``docker inspect`` showed the chat key, the settings master key, the pepper and the MCP key in the containers'
environment, and the console's container pages showed them to administrators.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
import yaml

from faden_cli.core import compose, secret_files
from faden_cli.core.compose import ComposeContext
from faden_cli.core.env_gen import GATE_TOKEN_MIN, read_env_file, write_env_file

SHARED = Path(__file__).resolve().parents[2] / "shared"
#: Tokens as the gates take them (gate/run.sh).
NEW_LOKI_TOKEN = "a-new-loki-token-".ljust(GATE_TOKEN_MIN, "0")
NEW_PROMETHEUS_TOKEN = "a-new-prometheus-token-".ljust(GATE_TOKEN_MIN, "0")
KEYS = {
    "FADEN_GATEWAY_ENCRYPTION_KEY": "chat-key",
    "FADEN_BACKEND_SETTINGS_MASTER_KEY": "master-key",
    "FADEN_BACKEND_CREDENTIAL_PEPPER": "pepper",
    "FADEN_BACKEND_NATIVE_METRICS_TOKEN": "metrics-token",
    "FADEN_MCP_ENCRYPTION_KEY": "mcp-key",
    # What Loki's and Prometheus's gates ask for: required too (gate/run.sh starts no gate without one).
    "FADEN_LOKI_TOKEN": "loki-token-".ljust(GATE_TOKEN_MIN, "0"),
    "FADEN_PROMETHEUS_TOKEN": "prometheus-token-".ljust(GATE_TOKEN_MIN, "0"),
}


def _compose() -> dict:
    return yaml.safe_load((SHARED / "docker-compose.yaml").read_text(encoding="utf-8"))


#: The names the services read the keys under (the gateway reads the backend's master key as its own, the
#: backend the provenance watermark keys).
_AS_READ = {
    *secret_files.SECRET_FILES,
    "FADEN_GATEWAY_SETTINGS_MASTER_KEY",
    "FADEN_GATEWAY_SETTINGS_MASTER_KEY_PREVIOUS",
    "FADEN_BACKEND_PROVENANCE_WATERMARK_KEYS",
}


def test_no_service_gets_a_content_key_in_its_environment() -> None:
    for name, service in _compose()["services"].items():
        environment = service.get("environment") or {}
        names = environment if isinstance(environment, dict) else [item.split("=", 1)[0] for item in environment]
        assert not set(names) & _AS_READ, name


def test_each_service_gets_the_keys_it_had_as_files() -> None:
    doc = _compose()
    files = {name: spec["file"] for name, spec in doc["secrets"].items()}
    assert sorted(Path(path).name for path in files.values()) == sorted(secret_files.SECRET_FILES)
    targets = {
        name: {entry["target"]: files[entry["source"]] for entry in service.get("secrets", [])}
        for name, service in doc["services"].items()
    }
    assert targets["faden-gateway"] == {
        "FADEN_GATEWAY_SETTINGS_MASTER_KEY": "./secrets/FADEN_BACKEND_SETTINGS_MASTER_KEY",
        "FADEN_GATEWAY_SETTINGS_MASTER_KEY_PREVIOUS": "./secrets/FADEN_BACKEND_SETTINGS_MASTER_KEY_PREVIOUS",
        "FADEN_GATEWAY_ENCRYPTION_KEY": "./secrets/FADEN_GATEWAY_ENCRYPTION_KEY",
        "FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS": "./secrets/FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS",
    }
    keys = {
        "FADEN_BACKEND_SETTINGS_MASTER_KEY", "FADEN_BACKEND_SETTINGS_MASTER_KEY_PREVIOUS",
        "FADEN_BACKEND_CREDENTIAL_PEPPER", "FADEN_BACKEND_PROVENANCE_WATERMARK_KEYS",
        "FADEN_BACKEND_NATIVE_METRICS_TOKEN",
    }
    # The gates' tokens: both read Loki, only the backend queries and reloads Prometheus.
    assert set(targets["faden-backend"]) == keys | {"FADEN_BACKEND_LOKI_TOKEN", "FADEN_BACKEND_PROM_TOKEN"}
    assert set(targets["faden-backend-worker"]) == keys | {"FADEN_BACKEND_LOKI_TOKEN"}
    token = "./secrets/FADEN_BACKEND_NATIVE_METRICS_TOKEN"
    assert targets["prometheus"] == {"native_metrics_token": token}
    assert targets["faden-backend"]["FADEN_BACKEND_NATIVE_METRICS_TOKEN"] == token
    assert targets["faden-backend"]["FADEN_BACKEND_PROVENANCE_WATERMARK_KEYS"] == (
        "./secrets/FADEN_PROVENANCE_WATERMARK_KEYS"
    )
    assert set(targets["faden-gateway-migrator"]) == {
        "FADEN_GATEWAY_SETTINGS_MASTER_KEY", "FADEN_GATEWAY_ENCRYPTION_KEY", "FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS",
    }
    assert set(targets["faden-backend-migrator"]) == {"FADEN_BACKEND_SETTINGS_MASTER_KEY"}
    assert set(targets["faden-mcp"]) == {"FADEN_MCP_ENCRYPTION_KEY", "FADEN_MCP_ENCRYPTION_KEY_PREVIOUS"}
    assert targets["faden-provenance"] == {
        "FADEN_PROVENANCE_SIGNING_KEY": "./secrets/FADEN_PROVENANCE_SIGNING_KEY",
        "FADEN_PROVENANCE_SIGNING_CERTS": "./secrets/FADEN_PROVENANCE_SIGNING_CERTS",
        "FADEN_PROVENANCE_HASH_KEYS": "./secrets/FADEN_PROVENANCE_HASH_KEYS",
        "FADEN_PROVENANCE_WATERMARK_KEYS": "./secrets/FADEN_PROVENANCE_WATERMARK_KEYS",
    }


def _install(tmp_path: Path, values: dict[str, str]) -> ComposeContext:
    (tmp_path / "docker-compose.yaml").write_text(
        (SHARED / "docker-compose.yaml").read_text(encoding="utf-8"), encoding="utf-8",
    )
    write_env_file(tmp_path / ".env", values)
    return ComposeContext(
        compose_files=[tmp_path / "docker-compose.yaml"], env_file=tmp_path / ".env", project_dir=tmp_path,
    )


@pytest.mark.parametrize("usable", [False, True])
def test_faden_up_names_an_unusable_gate_token_before_it_writes_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, usable: bool,
) -> None:
    """The provenance keys' step can write .env and the data folders' step moves files: neither runs first."""
    from types import SimpleNamespace  # noqa: PLC0415

    from click.testing import CliRunner  # noqa: PLC0415

    from faden_cli.commands import up  # noqa: PLC0415
    from faden_cli.core import backup, provenance_keys  # noqa: PLC0415

    token = "q" * GATE_TOKEN_MIN if usable else "set-by-hand"
    ctx = _install(tmp_path, {**KEYS, "FADEN_LOKI_TOKEN": token})
    ran: list[str] = []
    monkeypatch.setattr(up, "load_config", lambda: SimpleNamespace(install_dir=str(tmp_path), profiles=[]))
    monkeypatch.setattr(up, "build_context_from_config", lambda cfg: ctx)
    monkeypatch.setattr(provenance_keys, "ensure_step", lambda *a, **k: ran.append("provenance"))
    monkeypatch.setattr(backup, "keep_company_files", lambda *a, **k: ran.append("files"))
    monkeypatch.setattr(up, "compose_up", lambda ctx, **kw: ran.append("up") or 0)
    monkeypatch.setattr(up, "compose_ps", lambda ctx: [])
    monkeypatch.setattr(up, "report_inactive_modules", lambda ctx: None)

    result = CliRunner().invoke(up.up_cmd, ["--no-wait"])

    if usable:
        assert result.exit_code == 0 and ran == ["provenance", "files", "up"], result.output
    else:
        said = " ".join(result.output.split())
        assert result.exit_code == 1 and ran == [], result.output
        assert "FADEN_LOKI_TOKEN" in said and token not in said and "run `faden up` again" in said


def test_every_compose_command_writes_the_files_from_env_first(tmp_path: Path) -> None:
    ctx = _install(tmp_path, {**KEYS, "FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS": "old-chat-key"})
    ctx.base_cmd()
    folder = tmp_path / "secrets"
    assert sorted(p.name for p in folder.iterdir()) == sorted(secret_files.SECRET_FILES)
    assert (folder / "FADEN_GATEWAY_ENCRYPTION_KEY").read_text(encoding="utf-8") == "chat-key"
    assert (folder / "FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS").read_text(encoding="utf-8") == "old-chat-key"
    assert (folder / "FADEN_MCP_ENCRYPTION_KEY_PREVIOUS").read_bytes() == b""
    if os.name != "nt":
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700, "nobody else on the server reaches them"
        assert stat.S_IMODE((folder / "FADEN_GATEWAY_ENCRYPTION_KEY").stat().st_mode) == 0o644


def test_the_files_are_on_disk_before_a_service_starts_with_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file can hold a key's last copy: each one written is fsynced, and so is a restore's putting back."""
    from faden_cli.core import private_files  # noqa: PLC0415

    synced: list[int] = []
    real = private_files.os.fsync
    monkeypatch.setattr(private_files.os, "fsync", lambda fd: synced.append(fd) or real(fd))
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    written = len(synced)
    assert written >= len(secret_files.SECRET_FILES) - 1, "every file it wrote (one per key with a value)"

    ctx.base_cmd()
    assert len(synced) == written, "nothing changed: nothing written, nothing synced"

    kept = secret_files.kept_values(tmp_path)
    (tmp_path / "secrets" / "FADEN_GATEWAY_ENCRYPTION_KEY").write_text("other", encoding="utf-8")
    secret_files.put_back(tmp_path, kept)
    assert len(synced) > written
    assert (tmp_path / "secrets" / "FADEN_GATEWAY_ENCRYPTION_KEY").read_text(encoding="utf-8") == "chat-key"


def test_a_key_changed_in_env_is_rewritten_in_place(tmp_path: Path) -> None:
    """A running container's mount follows the file it was made from: same file, new content."""
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    path = tmp_path / "secrets" / "FADEN_GATEWAY_ENCRYPTION_KEY"
    inode = path.stat().st_ino
    # As a rotation writes it: the new key, and the old one kept as the previous key (test_key_files_kept.py).
    write_env_file(tmp_path / ".env", {
        **KEYS, "FADEN_GATEWAY_ENCRYPTION_KEY": "rotated", "FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS": "chat-key",
    })
    ctx.base_cmd()
    assert path.read_text(encoding="utf-8") == "rotated"
    if os.name != "nt":
        assert path.stat().st_ino == inode


def test_the_folder_docker_made_for_a_missing_file_is_cleared(tmp_path: Path) -> None:
    ctx = _install(tmp_path, KEYS)
    (tmp_path / "secrets" / "FADEN_BACKEND_CREDENTIAL_PEPPER").mkdir(parents=True)
    ctx.base_cmd()
    assert (tmp_path / "secrets" / "FADEN_BACKEND_CREDENTIAL_PEPPER").read_text(encoding="utf-8") == "pepper"


def test_a_required_key_whose_line_is_lost_keeps_its_file(tmp_path: Path) -> None:
    """`faden status` after a bad edit of .env emptied the file: the last copy of the key on the server."""
    ctx = _install(tmp_path, {**KEYS, "FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS": "old-chat-key"})
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {k: v for k, v in KEYS.items() if k != "FADEN_GATEWAY_ENCRYPTION_KEY"})

    assert ctx.write_secret_files() == ["FADEN_GATEWAY_ENCRYPTION_KEY"], "still said to be missing"

    folder = tmp_path / "secrets"
    assert (folder / "FADEN_GATEWAY_ENCRYPTION_KEY").read_text(encoding="utf-8") == "chat-key"
    assert (folder / "FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS").read_bytes() == b"", "a finished rotation's old key goes"


def test_an_add_on_key_the_record_lists_keeps_its_file_when_its_line_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An add-on's sealing key is not required; `faden logs` after a lost line emptied its last copy."""
    from faden_cli.core import registry  # noqa: PLC0415

    monkeypatch.setattr(registry, "SECRET_FILE_KEYS", [])
    monkeypatch.setattr(registry, "RECORDED_KEYS", [])
    registry.extend_secret_files(["FADEN_AUTH_SECRETS_KEY", "FADEN_EE_LICENSE"])
    registry.extend_recorded_keys(["FADEN_AUTH_SECRETS_KEY"])
    ctx = _install(tmp_path, {**KEYS, "FADEN_AUTH_SECRETS_KEY": "auth-key", "FADEN_EE_LICENSE": "licence"})
    ctx.write_secret_files(starts=False)
    write_env_file(tmp_path / ".env", KEYS)

    assert ctx.write_secret_files(starts=False) == [], "not required to start"

    folder = tmp_path / "secrets"
    assert (folder / "FADEN_AUTH_SECRETS_KEY").read_text(encoding="utf-8") == "auth-key"
    assert (folder / "FADEN_EE_LICENSE").read_bytes() == b"", "no key, so its file follows .env"


def test_the_token_users_are_the_services_that_mount_the_token() -> None:
    doc = _compose()
    for key, users in secret_files.TOKEN_USERS.items():
        source = next(name for name, spec in doc["secrets"].items() if spec["file"] == f"./secrets/{key}")
        mounting = {
            name for name, service in doc["services"].items()
            if source in [entry["source"] for entry in service.get("secrets", [])]
        }
        assert set(users) == mounting, key


def test_each_gate_listed_runs_in_its_service_s_network() -> None:
    services = _compose()["services"]
    joined = {
        service["network_mode"].removeprefix("service:"): name
        for name, service in services.items() if str(service.get("network_mode", "")).startswith("service:")
    }
    assert joined == compose.GATES


def test_a_new_token_notes_its_users_until_they_are_recreated(tmp_path: Path) -> None:
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    assert secret_files.pending_recreate(tmp_path) == [], "the first files: nothing runs with an older one"

    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_LOKI_TOKEN": NEW_LOKI_TOKEN})
    ctx.base_cmd(starts=False)  # `faden logs` writes the files too; the next `faden up` still recreates
    ctx.base_cmd()
    assert secret_files.pending_recreate(tmp_path) == list(secret_files.TOKEN_USERS["FADEN_LOKI_TOKEN"])
    note = tmp_path / "secrets" / secret_files.RECREATE
    assert os.name == "nt" or stat.S_IMODE(note.stat().st_mode) == 0o600  # noqa: PLR2004 - owner only

    secret_files.mark_recreated(tmp_path, ["grafana", "alloy"])
    assert secret_files.pending_recreate(tmp_path) == ["loki-gate", "faden-backend", "faden-backend-worker"]
    secret_files.mark_recreated(tmp_path, list(secret_files.TOKEN_USERS["FADEN_LOKI_TOKEN"]))
    assert not (tmp_path / "secrets" / secret_files.RECREATE).exists()


def test_a_lost_token_line_notes_nothing(tmp_path: Path) -> None:
    """The file keeps the token the services started with (a required key): nothing changed for them."""
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {k: v for k, v in KEYS.items() if k != "FADEN_PROMETHEUS_TOKEN"})
    ctx.write_secret_files()
    assert secret_files.pending_recreate(tmp_path) == []


def _up_with(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    active: list[str],
    codes: tuple[int, ...] = (),
    rows: list[compose.ComposeService] | None = None,
) -> list[list[str]]:
    """Each compose command recorded; the first ones answer *codes*, the rest 0. *rows*: the containers."""
    ran: list[list[str]] = []

    def run(cmd: list[str], **_k: object) -> object:
        code = codes[len(ran)] if len(ran) < len(codes) else 0
        ran.append(cmd)
        return type("Done", (), {"returncode": code, "stdout": ""})()

    monkeypatch.setattr(compose, "_run", run)
    monkeypatch.setattr(compose, "service_names", lambda _ctx: active)
    if rows is None:
        rows = [compose.ComposeService(service=name, state="running", health="healthy") for name in active]
    monkeypatch.setattr(compose, "ps", lambda _ctx: rows)
    return ran


def test_up_recreates_what_a_new_token_has_not_reached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compose hashes a secret's path, not its content: a plain up would leave the gate with the old token."""
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_LOKI_TOKEN": NEW_LOKI_TOKEN})
    active = ["loki", "loki-gate", "grafana", "grafana-gate", "faden-backend", "faden-backend-worker"]
    ran = _up_with(tmp_path, monkeypatch, active)

    assert compose.up(ctx) == 0

    first, second = ran
    assert first[-2:] == ["up", "-d"]
    assert second[-11:] == [
        "up", "-d", "--wait", f"--wait-timeout={compose.HEALTHY_WITHIN}", "--no-deps", "--force-recreate",
        "loki-gate", "grafana", "faden-backend", "faden-backend-worker", "grafana-gate",
    ], "alloy is off; grafana's gate goes with it"
    assert secret_files.pending_recreate(tmp_path) == [], "alloy starts with the new file whenever it starts"


def test_up_of_some_services_recreates_only_those(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_PROMETHEUS_TOKEN": NEW_PROMETHEUS_TOKEN})
    active = ["prometheus", "prometheus-gate", "grafana", "grafana-gate", "faden-backend"]
    ran = _up_with(tmp_path, monkeypatch, active)

    assert compose.up(ctx, services=["faden-backend"]) == 0

    waits = f"--wait-timeout={compose.HEALTHY_WITHIN}"
    assert ran[1][-7:] == ["up", "-d", "--wait", waits, "--no-deps", "--force-recreate", "faden-backend"]
    assert secret_files.pending_recreate(tmp_path) == ["prometheus-gate", "grafana"]


def test_the_recreate_waits_as_long_as_the_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_LOKI_TOKEN": NEW_LOKI_TOKEN})
    ran = _up_with(tmp_path, monkeypatch, ["loki-gate"])
    wait_seconds = 90

    assert compose.up(ctx, wait=True, timeout=wait_seconds) == 0

    assert ran[1][ran[1].index("--wait"):][:2] == ["--wait", f"--wait-timeout={wait_seconds}"]


def test_a_gate_without_a_container_gets_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A development stack starts no grafana-gate: its Grafana has the gate's port."""
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_PROMETHEUS_TOKEN": NEW_PROMETHEUS_TOKEN})
    active = ["prometheus", "prometheus-gate", "grafana", "grafana-gate", "faden-backend"]
    running = [compose.ComposeService(service=name, state="running") for name in active]
    del running[active.index("grafana-gate")]
    ran = _up_with(tmp_path, monkeypatch, active, rows=running)

    assert compose.up(ctx) == 0

    assert ran[1][ran[1].index("--force-recreate") + 1:] == ["prometheus-gate", "grafana", "faden-backend"]


@pytest.mark.parametrize("token", ["short-token", "a token with spaces".ljust(GATE_TOKEN_MIN, "x"),
                                   "plus+slash/".ljust(GATE_TOKEN_MIN, "x")])
def test_a_token_the_gates_refuse_stops_the_write(tmp_path: Path, token: str) -> None:
    """A gate stops at once on it and starts again and again; compose waited for it in vain."""
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    folder = tmp_path / secret_files.FOLDER
    before = {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_LOKI_TOKEN": token})

    with pytest.raises(secret_files.UnusableToken, match="FADEN_LOKI_TOKEN") as refused:
        secret_files.write(tmp_path, tmp_path / ".env")

    assert token not in str(refused.value)
    assert "the running gates and services keep the token they started with" in str(refused.value)
    assert {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()} == before


def test_without_a_container_list_each_gate_goes_with_its_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recreated alone, grafana would leave its gate behind for good (it joins the container that went)."""
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_PROMETHEUS_TOKEN": NEW_PROMETHEUS_TOKEN})
    active = ["prometheus", "prometheus-gate", "grafana", "grafana-gate", "faden-backend"]
    ran = _up_with(tmp_path, monkeypatch, active, rows=[])

    assert compose.up(ctx) == 0

    targets = ran[1][ran[1].index("--force-recreate") + 1:]
    assert targets == ["prometheus-gate", "grafana", "faden-backend", "grafana-gate"]


@pytest.mark.parametrize("found", [
    '{"Service": "loki", "State": "running"}\n{"Service": "loki-gate", "State": "restarting"}\n',
    '[{"Service": "loki", "State": "running"}, {"Service": "loki-gate", "State": "restarting"}]\n',
    '[{"Service": "loki", "State": "running"}, {"Service": "loki-gate", "State": "restarting"}]\nmore text\n',
    ('{"Service": "loki", "State": "running"}\nnot json\n["a list"]\n'
     '{"Service": "loki-gate", "State": "restarting"}'),
    '  {"Service": "loki", "State": "running"}\n\t{"Service": "loki-gate", "State": "restarting"}\n',
])
def test_ps_reads_both_ways_compose_writes_its_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: str,
) -> None:
    """One object a line, or one array (an older Compose), with anything else around them left out."""
    ctx = _install(tmp_path, KEYS)
    done = type("Done", (), {"returncode": 0, "stdout": found})()
    monkeypatch.setattr(compose, "_run", lambda _cmd, **_k: done)

    rows = [(row.service, row.state) for row in compose.ps(ctx)]
    assert rows == [("loki", "running"), ("loki-gate", "restarting")]


@pytest.mark.parametrize("found", ["", "not json\n", "[not json", '"a string"\n42\n'])
def test_ps_finds_no_rows_in_other_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: str,
) -> None:
    ctx = _install(tmp_path, KEYS)
    done = type("Done", (), {"returncode": 0, "stdout": found})()
    monkeypatch.setattr(compose, "_run", lambda _cmd, **_k: done)

    assert compose.ps(ctx) == []


def test_up_with_force_recreate_needs_no_second_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_LOKI_TOKEN": NEW_LOKI_TOKEN})
    ran = _up_with(tmp_path, monkeypatch, ["loki-gate"])

    assert compose.up(ctx, force_recreate=True, wait=True) == 0

    assert len(ran) == 1 and "--force-recreate" in ran[0]
    assert secret_files.pending_recreate(tmp_path) == []


def test_force_recreate_without_wait_leaves_the_check_to_the_recreate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without --wait a gate that stops still gives 0: the recreate that waits strikes the note."""
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_LOKI_TOKEN": NEW_LOKI_TOKEN})
    ran = _up_with(tmp_path, monkeypatch, ["loki-gate"])

    assert compose.up(ctx, force_recreate=True) == 0

    up, recreate = ran
    assert "--wait" not in up and "--wait" in recreate
    assert secret_files.pending_recreate(tmp_path) == []


def test_no_service_list_keeps_the_note_and_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The up went through, but which services run is not known: the old token is still accepted."""
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_LOKI_TOKEN": NEW_LOKI_TOKEN})
    ran = _up_with(tmp_path, monkeypatch, [])
    said: list[str] = []
    monkeypatch.setattr(compose, "warning", said.append)

    assert compose.up(ctx) == 1

    assert len(ran) == 1, "the up only"
    assert len(said) == 1 and said[0].startswith("Could not list the services.")
    assert "loki-gate" in secret_files.pending_recreate(tmp_path)
    assert read_env_file(tmp_path / ".env")["FADEN_LOKI_TOKEN"] == NEW_LOKI_TOKEN


def test_a_failed_up_recreates_all_but_the_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A replaced token, perhaps one that leaked, stops opening Loki: the gates get the new one anyway.

    The backend still running can be the release before, kept because its migrator failed. Recreated with
    --no-deps it would start the new code on the old schema: it and its worker wait for the next up.
    """
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_LOKI_TOKEN": NEW_LOKI_TOKEN})
    active = ["loki", "loki-gate", "grafana", "grafana-gate", "alloy",
              "faden-backend", "faden-backend-worker", "faden-backend-migrator"]
    ran = _up_with(tmp_path, monkeypatch, active, codes=(1,))
    said: list[str] = []
    monkeypatch.setattr(compose, "warning", said.append)

    assert compose.up(ctx, wait=True, force_recreate=True) == 1, "the up's own failure stays the answer"

    assert ran[1][ran[1].index("--force-recreate") + 1:] == ["loki-gate", "grafana", "alloy", "grafana-gate"]
    assert "--wait" in ran[1], "struck once healthy: a gate that refuses the new token stays noted"
    assert secret_files.pending_recreate(tmp_path) == ["faden-backend", "faden-backend-worker"]
    assert len(said) == 1 and "faden-backend, faden-backend-worker keep the old token" in said[0]


def test_a_recreate_that_fails_names_what_does_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_PROMETHEUS_TOKEN": NEW_PROMETHEUS_TOKEN})
    recreate_failed = 3
    active = ["prometheus", "prometheus-gate", "grafana", "faden-backend"]
    rows = [compose.ComposeService(service=name, state="running", health="healthy") for name in active]
    rows[1] = compose.ComposeService(service="prometheus-gate", state="restarting")
    _up_with(tmp_path, monkeypatch, active, codes=(0, recreate_failed), rows=rows)
    said: list[str] = []
    monkeypatch.setattr(compose, "warning", said.append)

    assert compose.up(ctx) == recreate_failed

    assert len(said) == 1 and "Not running and healthy: prometheus-gate (restarting)." in said[0]
    assert "A gate not recreated still accepts the old token; one that stopped refuses" in said[0]
    assert secret_files.pending_recreate(tmp_path) == ["prometheus-gate", "grafana", "faden-backend"]


def test_the_note_is_written_before_the_token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A crash between the two writes loses no note: the file changed only once the note was on disk."""
    ctx = _install(tmp_path, KEYS)
    ctx.base_cmd()
    write_env_file(tmp_path / ".env", {**KEYS, "FADEN_LOKI_TOKEN": NEW_LOKI_TOKEN})
    order: list[str] = []
    real_private, real_durable = secret_files.write_private, secret_files.write_durable

    def write_private(path: Path, data: bytes, **kwargs: object) -> Path:
        order.append(path.name)
        if path.name == "FADEN_LOKI_TOKEN":
            raise OSError("the crash")
        return real_private(path, data, **kwargs)

    def write_durable(path: Path, data: bytes, **kwargs: object) -> Path:
        order.append(f"whole {path.name}")  # staged beside it, moved over it, the folder synced
        return real_durable(path, data, **kwargs)

    monkeypatch.setattr(secret_files, "write_private", write_private)
    monkeypatch.setattr(secret_files, "write_durable", write_durable)
    with pytest.raises(OSError, match="the crash"):
        secret_files.write(tmp_path, tmp_path / ".env")
    assert order[:2] == [f"whole {secret_files.RECREATE}", "FADEN_LOKI_TOKEN"]
    assert "loki-gate" in secret_files.pending_recreate(tmp_path)


def test_up_refuses_without_a_required_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []
    monkeypatch.setattr(compose, "_run", lambda cmd, **_k: ran.append(cmd))
    ctx = _install(tmp_path, {k: v for k, v in KEYS.items() if k != "FADEN_BACKEND_CREDENTIAL_PEPPER"})
    assert compose.up(ctx) == 1
    assert ran == []


def test_an_older_compose_file_gets_no_files(tmp_path: Path) -> None:
    """A compose file that still passes the keys as environment: nothing to write."""
    (tmp_path / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    write_env_file(tmp_path / ".env", KEYS)
    ctx = ComposeContext(compose_files=[tmp_path / "docker-compose.yaml"], env_file=tmp_path / ".env",
                         project_dir=tmp_path)
    ctx.base_cmd()
    assert not (tmp_path / "secrets").exists()
