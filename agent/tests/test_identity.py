"""A machine's default name: from its machine id, never its host name.

A host name often carries a person's name (macOS puts the user's first name in
it), and the name a machine joins under shows in the console, the logs and the
audit entries for as long as it stays a member.
"""

from __future__ import annotations

import re
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from faden_agent import __main__ as agent_main
from faden_agent import config as config_module
from faden_agent import identity
from faden_agent.config import AgentConfig

HOST = "annas-macbook-pro.local"
MACHINE_ID = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def _machine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A Linux machine with a machine id, not in a container, whose host name holds a person's name."""
    machine_id = tmp_path / "machine-id"
    machine_id.write_text(MACHINE_ID + "\n", encoding="ascii")
    monkeypatch.setattr(identity, "_MACHINE_ID_FILES", (machine_id,))
    monkeypatch.setattr(identity, "_CONTAINER_MARKERS", (tmp_path / "no-dockerenv",))
    monkeypatch.setattr(identity.sys, "platform", "linux")
    monkeypatch.setattr(socket, "gethostname", lambda: HOST)
    for name in ("FADEN_NODE_AGENT_AGENT_ID", "FADEN_NODE_AGENT_HOST", "FADEN_NODE_AGENT_ADVERTISE_HOST"):
        monkeypatch.delenv(name, raising=False)
    return machine_id


def test_the_name_comes_from_the_machine_id_and_holds_neither_it_nor_the_host_name() -> None:
    name = identity.default_agent_id()
    assert re.fullmatch(r"machine-[0-9a-f]{12}", name)
    assert name == identity.default_agent_id(), "the same machine, the same name"
    assert "anna" not in name and MACHINE_ID[:8] not in name


def test_another_machine_gets_another_name(_machine: Path) -> None:
    first = identity.default_agent_id()
    _machine.write_text("f" * 32, encoding="ascii")
    assert identity.default_agent_id() != first


def test_a_mac_is_named_from_its_platform_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(identity.sys, "platform", "darwin")
    out = '  "IOPlatformUUID" = "4A1C3B2D-0000-4E5F-8A9B-0123456789AB"\n'
    monkeypatch.setattr(identity.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=out))
    name = identity.default_agent_id()
    assert re.fullmatch(r"mac-[0-9a-f]{12}", name)
    assert identity.machine_id() == "4a1c3b2d-0000-4e5f-8a9b-0123456789ab"


def test_a_mac_whose_uuid_cannot_be_read_still_gets_no_host_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(identity.sys, "platform", "darwin")

    def fails(*_a: object, **_k: object) -> None:
        raise subprocess.TimeoutExpired("ioreg", 10)

    monkeypatch.setattr(identity.subprocess, "run", fails)
    assert re.fullmatch(r"mac-[0-9a-f]{12}", identity.default_agent_id())


def test_containers_from_one_image_on_two_hosts_get_two_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    marker = tmp_path / ".dockerenv"
    marker.touch()
    monkeypatch.setattr(identity, "_CONTAINER_MARKERS", (marker,))
    monkeypatch.setattr(socket, "gethostname", lambda: "3f2a9c1d0b7e")
    first = identity.default_agent_id()
    monkeypatch.setattr(socket, "gethostname", lambda: "9e8d7c6b5a41")
    assert identity.default_agent_id() != first


def test_an_operator_s_name_wins() -> None:
    assert identity.configured_or_default("gpu-room-2") == "gpu-room-2"
    assert identity.configured_or_default("  ") == identity.default_agent_id()


def test_the_config_takes_the_machine_s_name_and_not_its_host_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_module, "_detect_routable_ip", lambda url: None)
    cfg = AgentConfig.from_env()
    assert cfg.agent_id == identity.default_agent_id()
    # No route found: the address falls back to the name, not to the host name.
    assert HOST not in (cfg.agent_id, cfg.host, cfg.advertise_host)


def test_the_config_keeps_a_name_and_address_that_were_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FADEN_NODE_AGENT_AGENT_ID", "gpu-room-2")
    monkeypatch.setattr(config_module, "_detect_routable_ip", lambda url: "192.0.2.50")
    cfg = AgentConfig.from_env()
    assert (cfg.agent_id, cfg.host, cfg.advertise_host) == ("gpu-room-2", "192.0.2.50", "192.0.2.50")


def test_a_join_saves_the_machine_s_name_and_its_address_not_its_host_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """``faden-agent join``, as the install line runs it: no name or address set beforehand."""
    saved: list[dict[str, str]] = []

    async def not_member(_config: object) -> None:
        return None

    async def join(_config: object) -> bool:
        return True

    for key in ("AGENT_ID", "HOST", "ADVERTISE_HOST", "BACKEND_URL"):
        monkeypatch.setenv(f"FADEN_NODE_AGENT_{key}", "")  # restored after the test; join sets them
    monkeypatch.setattr(agent_main, "_IS_DARWIN", False)
    monkeypatch.setattr(agent_main, "_load_env_file", dict)
    monkeypatch.setattr(agent_main, "_load_env_into_process", lambda: None)
    monkeypatch.setattr(agent_main, "_existing_membership", not_member)
    monkeypatch.setattr(agent_main, "_join_flow", join)
    monkeypatch.setattr(agent_main, "cmd_stop", lambda: None)
    monkeypatch.setattr(agent_main, "cmd_start", lambda user=None: None)
    monkeypatch.setattr(agent_main, "_banner", lambda: None)
    monkeypatch.setattr(agent_main, "_save_env_file", saved.append)
    monkeypatch.setattr(config_module, "_detect_routable_ip", lambda url: "192.0.2.50")
    monkeypatch.setattr(agent_main, "_detect_routable_ip", lambda url: "192.0.2.50")

    agent_main.cmd_join("http://192.0.2.220:8000", user=True)

    [env] = saved
    assert env["FADEN_NODE_AGENT_AGENT_ID"] == identity.default_agent_id()
    assert env["FADEN_NODE_AGENT_HOST"] == "192.0.2.50"
    assert HOST not in "".join(env.values())
