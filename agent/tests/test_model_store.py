"""A new Linux install keeps its models in a folder of its own; an install in use keeps the place it has."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from faden_agent import __main__ as cli
from faden_agent import model_store
from faden_agent.config import AgentConfig

KEY = "FADEN_NODE_AGENT_MODEL_STORE"


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Linux machine whose user's home, settings and state all lie below *tmp_path*."""
    for name in list(os.environ):
        if name.startswith("FADEN_NODE_AGENT_"):
            monkeypatch.delenv(name)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli, "_IS_DARWIN", False)
    monkeypatch.setattr(cli, "_IS_WINDOWS", False)
    monkeypatch.setattr(cli, "_LINUX_SYSTEM_ENV_FILE", tmp_path / "etc" / "faden-agent.env")
    monkeypatch.setattr(cli, "_LINUX_USER_ENV_FILE", home / ".config" / "faden-agent" / "agent.env")
    me = os.environ.get("USER") or "nobody"
    monkeypatch.setattr(cli, "_resolve_service_user", lambda: (me, me, str(home)))
    import pwd

    monkeypatch.setattr(pwd, "getpwnam", lambda _name: SimpleNamespace(pw_uid=os.getuid()))
    monkeypatch.setenv("FADEN_NODE_AGENT_STATE_PATH", str(state(home)))
    return home


def state(home: Path, **content: object) -> Path:
    path = home / ".local" / "share" / "faden-agent" / "state.json"
    if content:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(content), encoding="utf-8")
    return path


def models(store: Path, name: str = "models--org--model") -> Path:
    (store / name / "blobs").mkdir(parents=True)
    return store


def test_a_new_install_gets_a_folder_of_its_own(home: Path) -> None:
    assert cli._settle_model_store() == home / ".cache" / "faden-agent" / "models"
    assert AgentConfig.from_env().model_store_root == str(home / ".cache" / "faden-agent" / "models")


def test_the_machines_hugging_face_cache_is_still_found(home: Path) -> None:
    (home / ".cache" / "huggingface" / "hub").mkdir(parents=True)
    store = cli._settle_model_store()
    from faden_agent.config import detect_hf_cache

    assert detect_hf_cache(str(store)) == str((home / ".cache" / "huggingface" / "hub").resolve())


@pytest.mark.parametrize("known", [{"credential": "id.secret"}, {"node_id": "n1"}])
def test_a_machine_that_has_joined_keeps_its_place(home: Path, known: dict[str, str]) -> None:
    state(home, **known)
    assert cli._settle_model_store() is None
    assert AgentConfig.from_env().model_store_root == str(home / ".cache" / "huggingface")


def test_a_state_that_cannot_be_read_changes_nothing(home: Path) -> None:
    state(home, credential="x").write_text("{ torn", encoding="utf-8")
    assert cli._settle_model_store() is None


def test_a_join_still_waiting_for_its_answer_is_a_new_install(home: Path) -> None:
    state(home, credential=None, node_id=None, pending_join={"id": "r1"})
    assert cli._settle_model_store() == model_store.own_store(home)


def test_a_store_named_in_the_settings_wins(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY, "/data/models")
    assert cli._settle_model_store() is None
    assert os.environ[KEY] == "/data/models"


def test_models_kept_from_an_earlier_state_are_not_left_behind(home: Path) -> None:
    models(home / ".cache" / "huggingface")
    assert cli._settle_model_store() is None


def test_another_users_model_folders_do_not_hold_a_new_install_there(home: Path) -> None:
    """The machine this came from: a container running as root had left a model folder in the shared cache."""
    models(home / ".cache" / "huggingface")
    somebody_else = os.getuid() + 1
    assert model_store.for_new_install(home, somebody_else, []) == model_store.own_store(home)


def test_hugging_faces_own_layout_is_not_the_agents(home: Path) -> None:
    models(home / ".cache" / "huggingface" / "hub")
    assert cli._settle_model_store() == model_store.own_store(home)


def test_through_sudo_the_state_in_the_users_home_counts(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state(home, credential="id.secret")
    monkeypatch.setenv("FADEN_NODE_AGENT_STATE_PATH", str(tmp_path / "root" / "state.json"))
    assert cli._settle_model_store() is None


@pytest.mark.parametrize("system", ["_IS_DARWIN", "_IS_WINDOWS"])
def test_only_linux_is_settled(home: Path, monkeypatch: pytest.MonkeyPatch, system: str) -> None:
    monkeypatch.setattr(cli, system, True)
    assert cli._settle_model_store() is None
    assert KEY not in os.environ


def _run_once(monkeypatch: pytest.MonkeyPatch) -> str:
    """The store one start of the service uses; the environment is a new process's."""
    seen: list[str] = []

    async def _run(*_args: object) -> None:
        seen.append(AgentConfig.from_env().model_store_root)

    monkeypatch.setattr(cli, "_run", _run)
    monkeypatch.setattr(cli, "_clear_old_unpack_folders", list)
    monkeypatch.delenv(KEY, raising=False)
    cli.cmd_run()
    return seen[0]


def test_an_agent_started_without_join_or_start_remembers_its_store(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = cli._LINUX_USER_ENV_FILE
    settings.parent.mkdir(parents=True)
    settings.write_text("# kept\nFADEN_NODE_AGENT_LOG_LEVEL=DEBUG", encoding="utf-8")
    own = str(model_store.own_store(home))

    assert _run_once(monkeypatch) == own
    assert settings.read_text(encoding="utf-8") == f"# kept\nFADEN_NODE_AGENT_LOG_LEVEL=DEBUG\n{KEY}={own}\n"

    # Enrolled in the meantime: the second start must not take it for an install from before.
    state(home, credential="id.secret")
    assert _run_once(monkeypatch) == own
    assert settings.read_text(encoding="utf-8").count(KEY) == 1


def test_a_choice_that_cannot_be_written_down_is_not_made(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (home / ".config").write_text("a file where the folder should be", encoding="utf-8")
    assert _run_once(monkeypatch) == str(home / ".cache" / "huggingface")


def test_a_new_settings_file_is_the_users_alone(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _run_once(monkeypatch)
    assert cli._LINUX_USER_ENV_FILE.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("approved", [True, False])
def test_join_writes_the_store_into_the_settings(home: Path, monkeypatch: pytest.MonkeyPatch, approved: bool) -> None:
    reported: list[str] = []

    async def _join(config: AgentConfig) -> bool:
        reported.append(config.model_store_root)
        state(home, credential="id.secret" if approved else None)
        return approved

    monkeypatch.setattr(cli, "_join_flow", _join)
    monkeypatch.setattr(cli, "cmd_stop", lambda: None)
    monkeypatch.setattr(cli, "cmd_start", lambda user=None: None)
    own = str(model_store.own_store(home))
    if approved:
        cli.cmd_join("http://192.0.2.1:8000")
        assert cli._load_env_file()[KEY] == own
    else:
        with pytest.raises(SystemExit):
            cli.cmd_join("http://192.0.2.1:8000")
        assert KEY not in cli._load_env_file()
    assert reported == [own]


def _start(monkeypatch: pytest.MonkeyPatch, home: Path) -> tuple[list[str], list[list[str]]]:
    lines: list[str] = []
    commands: list[list[str]] = []

    def _run_cmd(cmd: list[str], **_kw: object) -> int:
        commands.append(cmd)
        if cmd[-1] == str(cli._LINUX_SYSTEM_ENV_FILE):
            lines.extend(Path(cmd[-2]).read_text(encoding="utf-8").splitlines())
        return 0

    monkeypatch.setattr(cli, "_run_cmd", _run_cmd)
    monkeypatch.setattr(cli, "_require_linux", lambda: None)
    monkeypatch.setattr(cli, "_sudo_prefix", lambda: ["sudo"])
    monkeypatch.setattr(cli, "_agent_binary", lambda **_k: "/usr/local/bin/faden-agent")
    # The path is made up, so its folders are this machine's: on CI runners every account may write to
    # /usr/local/bin. Which folders the service accepts is tested in test_service_binary.py.
    monkeypatch.setattr(cli, "_service_binary_problem", lambda _path: None)
    monkeypatch.setenv("FADEN_NODE_AGENT_BACKEND_URL", "http://192.0.2.1:8000")
    cli.cmd_start(user=False)
    return lines, commands


def test_start_with_a_token_writes_the_store_and_leaves_making_it_to_the_agent(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines, commands = _start(monkeypatch, home)
    own = str(model_store.own_store(home))
    assert f"{KEY}={own}" in lines
    assert not [cmd for cmd in commands if own in cmd]  # root would own ~/.cache


def test_start_again_on_a_machine_in_the_fleet_adds_nothing(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state(home, credential="id.secret")
    lines, _ = _start(monkeypatch, home)
    assert not [line for line in lines if line.startswith(KEY)]


def test_a_store_elsewhere_is_made_for_the_agent(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(KEY, "/data/models")
    _, commands = _start(monkeypatch, home)
    assert ["sudo", "mkdir", "-p", "/data/models"] in commands


def test_the_store_is_there_before_a_container_mounts_it(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    model_store.make(str(tmp_path / "a" / "models"))
    assert (tmp_path / "a" / "models").is_dir()
    (tmp_path / "file").write_text("", encoding="utf-8")
    model_store.make(str(tmp_path / "file" / "models"))  # said, not raised: the agent still serves what it has
    assert "Cannot make the model store" in caplog.text
