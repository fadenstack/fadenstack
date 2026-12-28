"""Where the local node's agent comes from.

The agent lives in the core repository (agent/) and is released from there; the
standalone faden-node-agent repository is retired. A development workspace runs
the checkout's own agent/; a release install takes the released agent through
the backend's install line, which checks the SHA-256 this core pins.
"""

from __future__ import annotations

import http.server
import ssl
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_provenance_keys import _deploy, deployable  # noqa: F401

from faden_cli.core import local_node

KW: dict[str, Any] = {
    "branch": "main",
    "backend_url": "http://127.0.0.1:8000",
    "advertise_host": "",
    "enrollment_token": "tok",
    "remote_host": None,
    "use_sudo": False,
}


@pytest.fixture()
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    for name in ("_provision_local", "_provision_local_binary", "_provision_release",
                 "_provision_remote", "_provision_remote_release"):
        monkeypatch.setattr(local_node, name, lambda name=name, **_kw: seen.append(name) or True)
    return seen


def _checkout(workspace: Path) -> Path:
    agent = workspace / "fadenstack" / "agent"
    agent.mkdir(parents=True)
    (agent / "pyproject.toml").write_text("[project]\nname = 'faden-agent'\n", encoding="utf-8")
    return agent


def test_no_retired_repository_is_named() -> None:
    assert not hasattr(local_node, "_NODE_AGENT_REPO")
    assert "faden-node-agent" not in Path(local_node.__file__).read_text(encoding="utf-8")


def test_development_runs_the_checkouts_own_agent(tmp_path: Path, calls: list[str]) -> None:
    _checkout(tmp_path)
    assert local_node.provision_local_node_agent(workspace=tmp_path, **KW)
    assert calls == ["_provision_local"]


def test_development_prefers_the_checkouts_own_build(tmp_path: Path, calls: list[str]) -> None:
    dist = _checkout(tmp_path) / "dist"
    dist.mkdir()
    (dist / "faden-agent").write_bytes(b"ELF")
    local_node.provision_local_node_agent(workspace=tmp_path, **KW)
    assert calls == ["_provision_local_binary"]


def test_deploy_run_in_the_checkout_itself_runs_its_agent(tmp_path: Path, calls: list[str]) -> None:
    """``faden deploy`` in the checkout passes the checkout, not the workspace above it."""
    _checkout(tmp_path)
    local_node.provision_local_node_agent(workspace=tmp_path / "fadenstack", **KW)
    assert calls == ["_provision_local"]


def test_a_release_install_takes_the_released_agent(tmp_path: Path, calls: list[str]) -> None:
    (tmp_path / "fadenstack" / "agent").mkdir(parents=True)  # a directory of that name is no checkout
    local_node.provision_local_node_agent(workspace=tmp_path, **KW)
    assert calls == ["_provision_release"]


def test_remote_follows_the_same_choice(tmp_path: Path, calls: list[str]) -> None:
    local_node.provision_local_node_agent(workspace=tmp_path, **{**KW, "remote_host": "u@h"})
    _checkout(tmp_path)
    local_node.provision_local_node_agent(workspace=tmp_path, **{**KW, "remote_host": "u@h"})
    assert calls == ["_provision_remote_release", "_provision_remote"]


@pytest.mark.parametrize(
    ("system", "advertised", "remote", "goes"),
    [
        ("Linux", "", None, False),  # it would join at its route to the backend: 127.0.0.1 here
        ("Linux", "127.0.0.1", None, False),
        ("Linux", "0.0.0.0", None, False),  # noqa: S104 - an advertised value under test, nothing is bound
        ("Linux", "192.0.2.245", None, True),  # it joins with that address
        ("Darwin", "", None, True),  # the Mac's own way: the server reaches its models at loopback
        ("Linux", "192.0.2.7", "u@h", False),  # another machine is never the server's own host
    ],
)
def test_a_token_for_the_servers_own_host_goes_only_with_an_address_to_join_with(  # noqa: PLR0917
    tmp_path: Path, calls: list[str], monkeypatch: pytest.MonkeyPatch,
    system: str, advertised: str, remote: str | None, goes: bool,
) -> None:
    """A token passed by hand: the join decides for good whether the server reaches it at loopback."""
    said: list[str] = []
    monkeypatch.setattr(local_node.platform, "system", lambda: system)
    monkeypatch.setattr(local_node, "error", said.append)
    kw = {**KW, "advertise_host": advertised, "enrollment_token": "here.abc", "remote_host": remote}

    assert local_node.provision_local_node_agent(workspace=tmp_path, **kw) is goes
    assert bool(calls) is goes
    assert bool(said) is not goes
    calls.clear()
    assert local_node.provision_local_node_agent(workspace=tmp_path, **{**kw, "enrollment_token": "tok"})
    assert calls  # any other token goes as before


def test_a_checkout_is_never_cloned_over(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Running from the checkout must not run git against it."""
    agent = _checkout(tmp_path)
    ran: list[list[str]] = []
    monkeypatch.setattr(local_node, "_install_agent_dependencies", lambda _d: True)
    monkeypatch.setattr(local_node, "_start_agent_foreground", lambda d, _e: ran.append(["start", str(d)]) or True)
    monkeypatch.setattr(local_node, "_run", lambda cmd, **_kw: ran.append(cmd) or 0)
    monkeypatch.setattr(local_node.platform, "system", lambda: "Windows")
    assert local_node.provision_local_node_agent(workspace=tmp_path, **KW)
    assert ran == [["start", str(agent)]]


def test_the_release_path_runs_the_install_line_with_the_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(local_node, "_fetch_install_line", lambda url, ca: "#!/bin/sh\n")
    run: list[list[str]] = []
    monkeypatch.setattr(local_node.subprocess, "run", lambda cmd, **_kw: run.append(cmd) or type("P", (), {"returncode": 0})())
    assert local_node._provision_release(
        backend_url="http://127.0.0.1:8000", advertise_host="", enrollment_token="tok", use_sudo=False,
        allow_http=True,
    )
    assert run[0][0] == "sh"
    assert run[0][2] == "--token-file"
    assert run[0][4:] == ["--backend", "http://127.0.0.1:8000", "--user"]
    assert "tok" not in run[0]  # every account can read a command's arguments


def test_on_https_the_install_line_gets_the_installs_authority(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    ca = tmp_path / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n", encoding="ascii")
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node.Path, "home", lambda: tmp_path)
    fetched: list[Any] = []
    monkeypatch.setattr(local_node, "_fetch_install_line", lambda _u, ca: fetched.append(ca) or "#!/bin/sh\n")
    run: list[list[str]] = []
    monkeypatch.setattr(local_node.subprocess, "run", lambda cmd, **_kw: run.append(cmd) or type("P", (), {"returncode": 0})())
    assert local_node._provision_release(
        backend_url="https://localhost", advertise_host="", enrollment_token="tok", use_sudo=True, ca_file=ca
    )
    assert fetched == [ca]  # the line itself is fetched through it too
    assert run[0][2] == "--token-file"
    assert run[0][4:] == ["--backend", "https://localhost", "--ca-file", str(ca)]


def test_a_remote_host_gets_the_authority_in_the_script(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    ca = tmp_path / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n", encoding="ascii")
    monkeypatch.setattr(local_node.shutil, "which", lambda _name: "ssh")
    sent: list[str] = []

    def fake_run(cmd: list[str], **kw: Any) -> Any:
        sent.append(kw["input"])
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(local_node.subprocess, "run", fake_run)
    assert local_node._provision_remote_release(
        remote_host="u@h", backend_url="https://ai.example.internal", advertise_host="",
        enrollment_token="tok", use_sudo=True, ca_file=ca,
    )
    (script,) = sent
    assert "MIIB" in script
    assert 'curl -fsSL --max-redirs 0 --cacert "$CA"' in script
    assert script.rstrip().endswith('--ca-file "$CA"')


def test_a_release_install_off_linux_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_node.platform, "system", lambda: "Windows")
    assert not local_node._provision_release(
        backend_url="http://b", advertise_host="", enrollment_token="t", use_sudo=False
    )


# ── One box: the server's own host is also a machine ──────────────


@pytest.mark.parametrize("url", ["https://localhost", "http://127.0.0.1:8000", "https://[::1]", "http://127.0.1.1"])
def test_a_loopback_backend_gets_this_hosts_address(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """The agent would advertise 127.0.0.1; the gateway's container cannot reach the model there."""
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node, "this_host_address", lambda: "192.0.2.245")
    assert local_node.same_host_advertise_host(url) == "192.0.2.245"


def test_a_given_advertise_host_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_node, "this_host_address", lambda: "192.0.2.245")
    assert local_node.same_host_advertise_host("https://localhost", " 192.168.1.7 ") == "192.168.1.7"


def test_a_given_name_is_advertised_as_its_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name reaches the server from the Docker gateway, refused as its own host: the address goes."""
    asked: list[str] = []

    def getaddrinfo(name: str, *_: object) -> list[tuple[object, ...]]:
        asked.append(name)
        if name != "spark.lan":
            raise OSError("unknown")
        return [(2, 1, 6, "", ("192.168.1.30", 0))]

    monkeypatch.setattr(local_node.socket, "getaddrinfo", getaddrinfo)
    assert local_node.same_host_advertise_host("https://localhost", "spark.lan") == "192.168.1.30"
    assert local_node.same_host_advertise_host("https://localhost", "nowhere.lan") == "nowhere.lan"
    # An IPv4 address written as IPv6 is the IPv4 one (Python before 3.13 prints it as ::ffff:c0a8:107).
    assert local_node.same_host_advertise_host("https://localhost", "::ffff:192.168.1.7") == "192.168.1.7"
    assert asked == ["spark.lan", "nowhere.lan"]


def _resolver(answers: dict[str, list[str]]) -> object:
    def getaddrinfo(name: str, *_: object) -> list[tuple[object, ...]]:
        if name not in answers:
            raise OSError("unknown")
        return [(2, 1, 6, "", (a, 0)) for a in answers[name]]

    return getaddrinfo


_ANSWERS = {
    "spark": ["127.0.1.1"],
    "spark.lan": ["127.0.1.1", "0.0.0.0", "169.254.3.4", "192.168.1.30"],  # noqa: S104 - an answer, not bound
    "linklocal": ["169.254.3.4"],
}


def test_a_name_for_this_machine_only_is_not_advertised_as_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ubuntu maps the host name to 127.0.1.1: the gateway's container would dial itself."""
    warned: list[str] = []
    told: list[str] = []
    monkeypatch.setattr(local_node.socket, "getaddrinfo", _resolver(_ANSWERS))
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node, "warning", warned.append)
    monkeypatch.setattr(local_node, "info", told.append)
    monkeypatch.setattr(local_node, "this_host_address", lambda: "192.168.1.30")
    assert local_node.same_host_advertise_host("https://localhost", "spark.lan") == "192.168.1.30"
    assert not warned and not told
    # The name means this host: its address on the default route goes, and the command says so.
    assert local_node.same_host_advertise_host("https://localhost", "spark") == "192.168.1.30"
    assert local_node.same_host_advertise_host("https://localhost", "localhost") == "192.168.1.30"
    assert [t.split()[0] for t in told] == ["spark", "localhost"]
    assert not warned
    # A literal address is the caller's own choice and stays, with a warning for loopback.
    assert local_node.same_host_advertise_host("https://localhost", "127.0.1.1") == "127.0.1.1"
    assert local_node.same_host_advertise_host("https://localhost", "linklocal") == "linklocal"
    monkeypatch.setattr(local_node, "this_host_address", lambda: None)
    assert local_node.same_host_advertise_host("https://localhost", "spark") == "spark"
    assert [w.split()[0] for w in warned] == ["127.0.1.1", "linklocal", "spark"]


def test_on_a_mac_a_name_for_this_machine_is_its_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Mac agent offers its models at 127.0.0.1; containers reach it at host.docker.internal."""
    warned: list[str] = []
    monkeypatch.setattr(local_node.socket, "getaddrinfo", _resolver(_ANSWERS))
    monkeypatch.setattr(local_node.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(local_node, "warning", warned.append)
    monkeypatch.setattr(local_node, "this_host_address", lambda: pytest.fail("not asked"))
    for name in ("localhost", "LocalHost", "app.localhost", "spark"):
        assert local_node.same_host_advertise_host("https://localhost", name) == "127.0.0.1"
        assert local_node.offers_models_at_loopback("https://localhost", name)
    assert not warned


def test_a_name_the_resolver_cannot_encode_stays(monkeypatch: pytest.MonkeyPatch) -> None:
    """The resolver raises UnicodeError for an empty or over-long label."""

    def getaddrinfo(name: str, *_: object) -> list[tuple[object, ...]]:
        raise UnicodeError("label empty or too long")

    monkeypatch.setattr(local_node.socket, "getaddrinfo", getaddrinfo)
    for name in ("spark..lan", ".lan", "a" * 70 + ".lan"):
        assert local_node.same_host_advertise_host("https://localhost", name) == name


def test_this_host_is_decided_from_the_advertised_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Mac offers its models at loopback only when the address it advertises is loopback."""
    answers = {"mac.lan": ["192.168.1.40"], "here": ["127.0.0.1"]}
    monkeypatch.setattr(local_node.socket, "getaddrinfo", _resolver(answers))
    monkeypatch.setattr(local_node.platform, "system", lambda: "Darwin")
    assert local_node.offers_models_at_loopback("https://localhost")
    assert local_node.offers_models_at_loopback("https://localhost", "127.0.0.1")
    assert local_node.offers_models_at_loopback("https://localhost", "localhost")
    assert not local_node.offers_models_at_loopback("https://localhost", "mac.lan")
    # Only loopback answers: 127.0.0.1 is advertised, so the machine is this host's.
    assert local_node.offers_models_at_loopback("https://localhost", "here")
    assert not local_node.offers_models_at_loopback("https://localhost", "nowhere.lan")
    assert not local_node.offers_models_at_loopback("https://10.0.0.5", "127.0.0.1")


def test_a_reachable_backend_leaves_the_choice_to_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent takes its address on the route to such a backend itself."""
    monkeypatch.setattr(local_node, "this_host_address", lambda: pytest.fail("not asked"))
    assert local_node.same_host_advertise_host("https://192.0.2.245") == ""
    assert local_node.same_host_advertise_host("https://ai.example.internal") == ""


def test_no_address_found_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_node, "this_host_address", lambda: None)
    assert local_node.same_host_advertise_host("https://localhost") == ""


def test_this_host_address_is_the_default_routes_source(monkeypatch: pytest.MonkeyPatch) -> None:
    class Probe:
        def __enter__(self) -> Probe:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def connect(self, target: tuple[str, int]) -> None:
            assert target == ("192.0.2.1", 9)  # TEST-NET-1: nothing is ever sent there

        def getsockname(self) -> tuple[str, int]:
            return ("192.0.2.245", 40000)

    monkeypatch.setattr(local_node.socket, "socket", lambda *_a: Probe())
    assert local_node.this_host_address() == "192.0.2.245"


def test_without_a_route_a_real_interface_is_taken(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_route(*_a: object) -> object:
        raise OSError("Network is unreachable")

    monkeypatch.setattr(local_node.socket, "socket", no_route)
    from faden_cli.core import tls

    monkeypatch.setattr(tls, "machine_names", lambda: ["localhost", "127.0.0.1", "::1", "spark", "169.254.3.1", "10.1.2.3"])
    assert local_node.this_host_address() == "10.1.2.3"
    monkeypatch.setattr(tls, "machine_names", lambda: ["localhost", "127.0.0.1", "::1", "spark"])
    assert local_node.this_host_address() is None


def test_over_https_the_agent_asks_the_backend_where_its_logs_go() -> None:
    """The same host's agent gets its backend and its address, and no Loki address (Loki's gate)."""
    lines = local_node._build_env_lines("https://localhost", "192.0.2.245", "tok")
    assert "FADEN_NODE_AGENT_BACKEND_URL=https://localhost" in lines
    assert "FADEN_NODE_AGENT_ADVERTISE_HOST=192.0.2.245" in lines
    assert not any(line.startswith("FADEN_NODE_AGENT_LOKI_URL=") for line in lines)


def test_the_release_path_hands_the_install_line_the_advertise_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """The install line's `start` keeps every FADEN_NODE_AGENT_* it is given in the agent's env file."""
    monkeypatch.delenv("FADEN_NODE_AGENT_LOKI_URL", raising=False)
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node, "_fetch_install_line", lambda _url, _ca: "#!/bin/sh\n")
    envs: list[dict[str, str]] = []
    monkeypatch.setattr(
        local_node.subprocess, "run",
        lambda cmd, **kw: envs.append(kw["env"]) or type("P", (), {"returncode": 0})(),
    )
    assert local_node._provision_release(
        backend_url="https://localhost", advertise_host="192.0.2.245", enrollment_token="tok", use_sudo=True
    )
    assert envs[0]["FADEN_NODE_AGENT_ADVERTISE_HOST"] == "192.0.2.245"
    assert envs[0]["FADEN_NODE_AGENT_HOST"] == "192.0.2.245"  # it joins there, not at loopback
    assert "FADEN_NODE_AGENT_LOKI_URL" not in envs[0]


# ── The server's own host is a Mac ────────────────────────────────


def _mac(monkeypatch: pytest.MonkeyPatch, *, silicon: bool = True, root: bool = False, tty: bool = True,
         sudo_n: int = 1) -> list[list[str]]:
    """A Mac as the release path sees it; returns the install commands it runs."""
    monkeypatch.setattr(local_node.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(local_node, "apple_silicon", lambda: silicon)
    # Windows has no os.geteuid; the Mac path that calls it never runs there.
    monkeypatch.setattr(local_node.os, "geteuid", lambda: 0 if root else 501, raising=False)
    monkeypatch.setattr(local_node.sys, "stdin", type("S", (), {"isatty": lambda _s: tty})())
    monkeypatch.setattr(local_node, "_fetch_install_line", lambda _url, _ca: "#!/bin/sh\n")
    monkeypatch.setattr(local_node, "_run", lambda cmd, **_kw: sudo_n)
    run: list[list[str]] = []
    done = type("P", (), {"returncode": 0})()

    def ran(cmd: list[str], **_kw: Any) -> Any:
        if cmd != ["sudo", "-v"]:  # the password, asked for first
            run.append(cmd)
        return done

    monkeypatch.setattr(local_node.subprocess, "run", ran)
    return run


MAC: dict[str, Any] = {
    "backend_url": "https://localhost", "advertise_host": "", "enrollment_token": "tok", "use_sudo": True,
}


def test_a_mac_gets_no_advertise_host_and_no_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent offers 127.0.0.1, its packet filter lets only loopback in, and containers reach it there."""
    monkeypatch.setattr(local_node.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(local_node, "this_host_address", lambda: pytest.fail("not asked"))
    assert local_node.same_host_advertise_host("https://localhost") == ""
    assert local_node.same_host_advertise_host("https://localhost", "192.168.1.7") == "192.168.1.7"
    assert not local_node.loopback_is_unreachable("https://localhost")


def test_linux_still_warns_about_a_loopback_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    assert local_node.loopback_is_unreachable("https://localhost")
    assert not local_node.loopback_is_unreachable("https://ai.example.internal")


def test_a_mac_runs_the_install_line_with_sudo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    run = _mac(monkeypatch)
    ca = tmp_path / "ca.crt"
    assert local_node._provision_release(**MAC, ca_file=ca)
    (cmd,) = run
    assert cmd[:2] == ["sudo", "sh"]
    assert cmd[3] == "--token-file"
    assert cmd[5:] == ["--backend", "https://localhost", "--ca-file", str(ca)]
    assert "tok" not in cmd  # every account can read a command's arguments
    assert "No enrollment token" not in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_the_script_root_runs_lies_in_a_folder_of_the_users_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Between writing it and the password, no other account may put something else in its place."""
    _mac(monkeypatch)
    monkeypatch.setattr(local_node.Path, "home", lambda: tmp_path)
    seen: list[tuple[Any, ...]] = []

    def run(cmd: list[str], **kw: Any) -> Any:
        if cmd == ["sudo", "-v"]:
            return type("P", (), {"returncode": 0})()
        script, token = Path(cmd[2]), Path(cmd[4])
        assert token.parent == script.parent
        assert "FADEN_NODE_AGENT_ENROLLMENT_TOKEN" not in kw["env"]
        seen.append((script.parent.parent, script.parent.stat().st_mode & 0o777, script.read_text(),
                     token.stat().st_mode & 0o777, token.read_text()))
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(local_node.subprocess, "run", run)
    assert local_node._provision_release(**MAC)
    assert seen == [(tmp_path, 0o700, "#!/bin/sh\n", 0o600, "tok")]
    assert list(tmp_path.iterdir()) == []


def test_a_given_advertise_host_gets_through_sudo(monkeypatch: pytest.MonkeyPatch) -> None:
    """sudo drops the environment: what the arguments do not carry is set again behind it."""
    run = _mac(monkeypatch)
    assert local_node._provision_release(**{**MAC, "advertise_host": "192.168.1.7"})
    assert run[0][:4] == ["sudo", "env", "FADEN_NODE_AGENT_ADVERTISE_HOST=192.168.1.7", "sh"]


def test_root_on_a_mac_needs_no_sudo(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _mac(monkeypatch, root=True, tty=False)
    assert local_node._provision_release(**MAC)
    assert run[0][0] == "sh"


def test_passwordless_sudo_needs_no_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    run = _mac(monkeypatch, tty=False, sudo_n=0)
    assert local_node._provision_release(**MAC)
    assert run[0][:2] == ["sudo", "sh"]


@pytest.mark.skipif(sys.platform == "win32", reason="quotes a POSIX path, as a Mac shell reads it")
def test_without_a_terminal_the_command_is_printed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path,
) -> None:
    run = _mac(monkeypatch, tty=False)
    ca = tmp_path / "ca.crt"
    assert not local_node._provision_release(**{**MAC, "backend_url": "https://server.example"}, ca_file=ca)
    assert run == []
    out = capsys.readouterr().out
    assert (
        'd=$(mktemp -d "$HOME/.faden-agent-XXXXXX") && '
        f'curl -fsS --cacert {ca} -o "$d/faden-agent.sh" https://server.example/api/install/faden-agent.sh && '
        f'sudo sh "$d/faden-agent.sh" --join https://server.example --ca-file {ca}; rm -rf "$d"'
    ) in out
    assert "tok" not in out.split()  # a printed token can end up in a log
    assert "approve this Mac in the console" in out


@pytest.mark.parametrize(
    ("mac", "kw", "says"),
    [({}, {"use_sudo": False}, "--local-node-no-sudo"), ({"silicon": False}, {}, "Intel Mac")],
)
def test_what_a_mac_cannot_do_is_said(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    mac: dict[str, Any], kw: dict[str, Any], says: str,
) -> None:
    run = _mac(monkeypatch, **mac)
    assert not local_node._provision_release(**{**MAC, **kw})
    assert run == []
    assert says in " ".join(capsys.readouterr().out.split())


@pytest.fixture()
def https_console(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """A console on this machine over HTTPS with a certificate of the install's own authority: its URL, the authority."""
    from faden_cli.core import tls

    install = tmp_path / "install"
    install.mkdir()
    tls.generate(install)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/api/install/faden-agent.sh":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"#!/bin/sh\n")
            else:
                self.send_response(302)
                self.send_header("Location", "/api/install/faden-agent.sh")
                self.end_headers()

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(201)
            self.end_headers()
            self.wfile.write(b'{"token": "tok"}')

        def log_message(self, *_args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(install / tls.TLS_DIR / tls.CERT_FILE, install / tls.TLS_DIR / tls.KEY_FILE)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://localhost:{server.server_address[1]}", install / tls.TLS_DIR / tls.CA_PUBLIC_FILE
    server.shutdown()
    server.server_close()


def test_the_script_for_root_comes_from_a_checked_backend(https_console: tuple[str, Path], tmp_path: Path) -> None:
    """Checked on this machine too (``trust_for``), and without a redirect: root runs what comes back."""
    from faden_cli.core import tls

    url, ca = https_console
    assert local_node._fetch_install_line(url, ca) == "#!/bin/sh\n"
    other = tmp_path / "other"
    other.mkdir()
    tls.generate(other)
    assert local_node._fetch_install_line(url, other / tls.TLS_DIR / tls.CA_PUBLIC_FILE) is None
    assert local_node._fetch_install_line(url, None) is None  # not a public certificate
    assert local_node._fetch_install_line(url, tmp_path / "missing.crt") is None
    assert local_node._fetch_install_line(f"{url}/elsewhere", ca) is None  # a redirect


def test_the_enrollment_token_is_made_over_the_installs_own_certificate(
    https_console: tuple[str, Path], tmp_path: Path,
) -> None:
    """Refusing it, the deploy asked for the administrator's password it had just made up itself."""
    from faden_cli.core import tls

    url, ca = https_console
    install = ca.parent.parent
    assert local_node.create_enrollment_token(url, "api", install_dir=install) == "tok"
    assert local_node.create_enrollment_token(url, "api") is None  # the check is never switched off
    other = tmp_path / "other"
    other.mkdir()
    tls.generate(other)
    assert local_node.create_enrollment_token(url, "api", install_dir=other) is None
    assert local_node.create_enrollment_token(url, "api", install_dir=tmp_path / "missing") is None


def test_a_token_for_this_host_is_asked_for_as_one(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[dict[str, Any]] = []

    def post(_url: str, **kw: Any) -> httpx.Response:
        asked.append(kw["json"])
        return httpx.Response(201, json={"token": "tok"})

    monkeypatch.setattr(local_node.httpx, "post", post)
    local_node.create_enrollment_token("https://localhost", "api")
    local_node.create_enrollment_token("https://localhost", "api", this_host=True)
    assert asked == [{"note": "Auto-enrolled local node"}, {"note": "Auto-enrolled local node", "this_host": True}]


@pytest.mark.parametrize(
    ("system", "url", "given", "at_loopback"),
    [
        ("Darwin", "https://localhost", "", True),
        ("Darwin", "https://127.0.0.1:8443", " 127.0.0.1 ", True),
        ("Darwin", "https://localhost", "192.168.1.7", False),
        ("Darwin", "https://server.example", "", False),
        ("Linux", "https://localhost", "", False),
        ("Linux", "https://localhost", "127.0.0.1", False),
    ],
)
def test_only_a_mac_with_its_own_server_offers_models_at_loopback(
    monkeypatch: pytest.MonkeyPatch, system: str, url: str, given: str, at_loopback: bool,
) -> None:
    monkeypatch.setattr(local_node.platform, "system", lambda: system)
    assert local_node.offers_models_at_loopback(url, given) is at_loopback


@pytest.mark.parametrize("url", ["https://localhost", "https://server.example"])
def test_a_refused_password_leaves_the_command_to_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], url: str,
) -> None:
    """On the server's own Mac the deploy again: joined through the console it would be any machine."""
    run = _mac(monkeypatch)
    refused = type("P", (), {"returncode": 1})()
    monkeypatch.setattr(local_node.subprocess, "run", lambda cmd, **_kw: run.append(cmd) or refused)
    assert not local_node._provision_release(**{**MAC, "backend_url": url})
    assert run == [["sudo", "-v"]]
    out = capsys.readouterr().out
    assert "did not accept the password" in out
    if url == "https://localhost":
        assert "faden deploy --local-node" in " ".join(out.split())
        assert "--join" not in out
    else:
        assert "--join https://server.example" in out
    assert "tok" not in out.split()


@pytest.mark.parametrize("tty", [True, False])
def test_a_mac_takes_no_script_for_root_from_another_machine_over_http(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tty: bool,
) -> None:
    """Neither run here nor printed as a command to run, also with --local-node-allow-http."""
    run = _mac(monkeypatch, tty=tty)
    monkeypatch.setattr(local_node, "_fetch_install_line", lambda *_a: pytest.fail("fetched"))
    assert not local_node._provision_release(**{**MAC, "backend_url": "http://192.0.2.7"}, allow_http=True)
    assert run == []
    out = capsys.readouterr().out
    assert "HTTPS" in out
    assert "curl" not in out


# ── faden deploy --local-node, as a whole ─────────────────────────


@pytest.fixture()
def one_machine(deployable: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A deploy whose backend answers; what became of the agent and of the steps after it."""
    from faden_cli.commands import deploy
    from faden_cli.core import backup_key, bootstrap, compose, langfuse_login

    seen: dict[str, Any] = {
        "workspace": deployable, "creds": {"email": "admin@localhost", "api_token": "setup"}, "ok": True,
    }

    def token(url: str, api_token: str, **kw: Any) -> str:
        seen.update(url=url, api_token=api_token, install_dir=kw.get("install_dir"), this_host=kw.get("this_host"))
        return "tok"

    def provision(**kw: Any) -> bool:
        seen["node"] = kw
        return bool(seen["ok"])

    monkeypatch.setattr(compose, "up", lambda *_a, **_k: 0)
    monkeypatch.setattr(langfuse_login, "report_first_user", lambda *_a, **_k: None)
    monkeypatch.setattr(bootstrap, "wait_for_backend", lambda *_a, **_k: True)
    monkeypatch.setattr(bootstrap, "bootstrap_interactive", lambda *_a, **_k: seen["creds"])
    monkeypatch.setattr(bootstrap, "sign_in_with_saved_credentials", lambda *_a: seen.get("saved"))
    monkeypatch.setattr(deploy, "_login_for_api_token", lambda *_a: seen.setdefault("asked", True) and None)
    monkeypatch.setattr(local_node, "create_enrollment_token", token)
    monkeypatch.setattr(local_node, "provision_local_node_agent", provision)
    monkeypatch.setattr(backup_key, "key_step", lambda *_a, **_k: seen.setdefault("backup key", True))
    return seen


def test_a_deploy_joins_its_own_machine_without_asking(one_machine: dict[str, Any]) -> None:
    result = _deploy(one_machine["workspace"], "--local-node", "--tls", "generate")
    assert result.exit_code == 0, result.output
    assert one_machine["api_token"] == "setup"
    assert one_machine["url"].startswith("https://localhost")
    assert one_machine["node"]["enrollment_token"] == "tok"
    ca = one_machine["node"]["ca_file"]
    assert ca.is_file()
    assert ca.parent.parent == one_machine["install_dir"]
    assert "asked" not in one_machine


def test_a_second_deploy_signs_in_with_the_saved_password_before_asking(one_machine: dict[str, Any]) -> None:
    one_machine.update(creds=None, saved="session")
    assert _deploy(one_machine["workspace"], "--local-node").exit_code == 0
    assert one_machine["api_token"] == "session"
    assert "asked" not in one_machine
    one_machine["saved"] = None
    _deploy(one_machine["workspace"], "--local-node")
    assert one_machine["asked"]


def test_an_agent_that_was_not_installed_does_not_cost_the_backups(one_machine: dict[str, Any]) -> None:
    one_machine["ok"] = False
    result = _deploy(one_machine["workspace"], "--local-node")
    assert result.exit_code == 1
    assert one_machine["backup key"]
    assert "Deployment complete" not in result.output
    assert "installing the agent on the machine failed" in result.output


# ── no direct Loki address (Loki's gate, shared/gate/bearer.conf) ──────────────


def test_the_local_node_gets_no_loki_address() -> None:
    """The agent asks the backend where its logs go and pushes through it: Loki's gate asks for a token."""
    lines = local_node._build_env_lines("http://192.0.2.10:8000", "192.0.2.10", "enrol")
    assert not [line for line in lines if "LOKI" in line]
    assert lines[0] == "FADEN_NODE_AGENT_BACKEND_URL=http://192.0.2.10:8000"


def test_a_machine_set_up_over_ssh_gets_no_loki_address() -> None:
    script = local_node._build_remote_script(
        repo_url="https://example.org/repo.git", branch="main", workdir="/opt/faden",
        backend_url="https://faden.example.org", advertise_host="192.0.2.11",
        enrollment_token="enrol",  # noqa: S106 - not a token
        use_sudo=False,
    )
    assert "LOKI" not in script and ":3100" not in script
    assert 'printf "FADEN_NODE_AGENT_BACKEND_URL=%s\\n" "$BACKEND_URL"' in script


@pytest.mark.parametrize(
    ("system", "given", "this_host", "advertised"),
    [
        ("Darwin", None, True, ""),
        ("Darwin", "192.168.1.7", False, "192.168.1.7"),
        # On Linux the mark goes with every address but loopback: the server keeps its memory share there.
        ("Linux", "192.168.1.7", True, "192.168.1.7"),
        # The token's mark and the advertised address, from one answer for the name.
        ("Darwin", "spark", True, "127.0.0.1"),
        ("Darwin", "[::1]", True, "127.0.0.1"),
        ("Darwin", "mac.lan", False, "192.168.1.40"),
        ("Linux", "[2001:db8::7]", True, "[2001:db8::7]"),
    ],
)
def test_a_deploy_says_when_the_token_is_for_the_servers_own_mac(  # noqa: PLR0917 - one per parameter
    one_machine: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    system: str, given: str | None, this_host: bool, advertised: str,
) -> None:
    monkeypatch.setattr(local_node.platform, "system", lambda: system)
    names = {"spark": ["127.0.1.1"], "mac.lan": ["192.168.1.40"]}
    monkeypatch.setattr(local_node.socket, "getaddrinfo", _resolver(names))
    extra = ("--local-node-advertise-host", given) if given else ()
    result = _deploy(one_machine["workspace"], "--local-node", "--tls", "generate", *extra)
    assert result.exit_code == 0, result.output
    assert one_machine["this_host"] is this_host
    assert one_machine["node"]["advertise_host"] == advertised


def test_a_token_from_elsewhere_is_said_not_to_do_on_the_servers_own_mac(
    one_machine: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(local_node.platform, "system", lambda: "Darwin")
    result = _deploy(
        one_machine["workspace"], "--local-node", "--tls", "generate", "--local-node-enrollment-token", "given",
    )
    assert result.exit_code == 0, result.output
    assert "leave out --local-node-enrollment-token" in " ".join(result.output.split())
    assert one_machine["node"]["enrollment_token"] == "given"


def test_an_ipv6_address_goes_to_the_agent_in_brackets(monkeypatch: pytest.MonkeyPatch) -> None:
    """The agent writes the address into URLs (http://[2001:db8::7]:8000); [::1] is loopback."""
    warned: list[str] = []
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node, "warning", warned.append)
    monkeypatch.setattr(local_node, "this_host_address", lambda: pytest.fail("not asked"))
    monkeypatch.setattr(local_node.socket, "getaddrinfo", lambda *_: pytest.fail("not resolved"))
    for given in ("[2001:db8::7]", "2001:db8::7", " [2001:DB8::7] "):
        assert local_node.same_host_advertise_host("https://localhost", given) == "[2001:db8::7]"
    assert not warned
    assert local_node.same_host_advertise_host("https://localhost", "[::1]") == "[::1]"
    assert [w.split()[0] for w in warned] == ["[::1]"]  # the gateway's container cannot reach it
    monkeypatch.setattr(local_node.platform, "system", lambda: "Darwin")
    for given in ("[::1]", "::1", "127.0.0.1"):  # the Mac agent offers its models at 127.0.0.1 only
        assert local_node.same_host_advertise_host("https://localhost", given) == "127.0.0.1"


def test_dev_up_keeps_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """The gateway of faden dev up runs on the host: loopback reaches the models, listening on loopback."""
    warned: list[str] = []
    monkeypatch.setattr(local_node.socket, "getaddrinfo", _resolver(_ANSWERS))
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node, "warning", warned.append)
    monkeypatch.setattr(local_node, "this_host_address", lambda: pytest.fail("not asked"))
    dev = "http://localhost:8000"
    for given, advertised in (("localhost", "127.0.0.1"), ("spark", "127.0.0.1"), ("127.0.1.1", "127.0.1.1"),
                              ("", ""), ("spark.lan", "192.168.1.30")):
        assert local_node.advertised_and_mark(dev, given, gateway_in_container=False) == (advertised, False)
    assert not warned


def test_the_mark_and_the_advertised_address_come_from_one_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a Mac, a token marked for this host goes only with the loopback address of its models."""
    answers = {"spark": ["127.0.1.1"], "mac.lan": ["192.168.1.40"]}
    calls: list[str] = []
    resolve = _resolver(answers)

    def counted(name: str, *rest: object) -> object:
        calls.append(name)
        return resolve(name, *rest)

    monkeypatch.setattr(local_node.socket, "getaddrinfo", counted)
    monkeypatch.setattr(local_node.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(local_node, "this_host_address", lambda: pytest.fail("not asked"))
    url = "https://localhost"
    assert local_node.advertised_and_mark(url, "spark") == ("127.0.0.1", True)
    assert local_node.advertised_and_mark(url, "localhost") == ("127.0.0.1", True)
    assert local_node.advertised_and_mark(url) == ("", True)
    assert local_node.advertised_and_mark(url, "mac.lan") == ("192.168.1.40", False)
    assert local_node.advertised_and_mark(url, "[2001:db8::7]") == ("[2001:db8::7]", False)
    assert local_node.advertised_and_mark(url, " spark.lan ", remote=True) == ("spark.lan", False)
    assert calls == ["spark", "mac.lan"]  # each name looked up once
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node, "this_host_address", lambda: "192.168.1.30")
    monkeypatch.setattr(local_node, "info", lambda _: None)
    assert local_node.advertised_and_mark(url, "spark") == ("192.168.1.30", True)


def test_an_agent_on_the_servers_linux_host_joins_with_the_address_it_advertises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never at loopback, where a marked machine would count as the server's own host (is_this_host)."""
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")

    def joins_with(backend: str, advertised: str) -> list[str]:
        lines = local_node._build_env_lines(backend, advertised, "tok")
        return [line for line in lines if line.startswith("FADEN_NODE_AGENT_HOST=")]

    assert joins_with("https://localhost", "192.0.2.245") == ["FADEN_NODE_AGENT_HOST=192.0.2.245"]
    assert joins_with("https://localhost:8443", "[2001:db8::7]") == ["FADEN_NODE_AGENT_HOST=2001:db8::7"]
    assert joins_with("https://localhost", "127.0.0.1") == []  # kept at loopback with a warning, unmarked
    assert joins_with("https://localhost", "spark") == []  # a name that resolved to no address
    assert joins_with("https://localhost", "") == []
    # At any backend URL: a host name Ubuntu maps to 127.0.1.1 would have the agent join at loopback.
    assert joins_with("https://192.0.2.245", "192.0.2.245") == ["FADEN_NODE_AGENT_HOST=192.0.2.245"]
    assert joins_with("https://spark", "192.0.2.245") == ["FADEN_NODE_AGENT_HOST=192.0.2.245"]
    assert joins_with("https://localhost", "::ffff:192.0.2.245") == ["FADEN_NODE_AGENT_HOST=192.0.2.245"]
    monkeypatch.setattr(local_node.platform, "system", lambda: "Darwin")
    assert joins_with("https://localhost", "127.0.0.1") == []
    assert joins_with("https://localhost", "192.168.1.40") == []


@pytest.mark.parametrize(
    "given",
    [
        "0.0.0.0",  # noqa: S104 - an advertised value under test, nothing is bound
        "::",
        "[::]",
        "::127.0.0.1",
        "64:ff9b::7f00:1",
        "::ffff:127.0.0.1",
        "fe80::1%eth0",
        "[fe80::1]",
        "169.254.3.1",
    ],
)
def test_no_address_the_server_takes_for_loopback_carries_the_mark(
    monkeypatch: pytest.MonkeyPatch, given: str,
) -> None:
    """0.0.0.0, :: and loopback inside IPv6 count as loopback to the server (nodes/this_host.py).

    Link-local addresses reach no container.
    """
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node, "warning", lambda _: None)
    monkeypatch.setattr(local_node, "info", lambda _: None)
    for backend in ("https://localhost", "https://192.168.1.30"):
        address, marked = local_node.advertised_and_mark(backend, given)
        assert not marked, (backend, address)
        lines = local_node._build_env_lines(backend, address, "tok")
        assert not [line for line in lines if line.startswith("FADEN_NODE_AGENT_HOST=")], (backend, address)


def test_faden_deploy_on_linux_marks_the_servers_own_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """The mark tells the server which machine it shares its memory with.

    Only an address other than loopback carries it, and the agent joins with that address.
    """
    warned: list[str] = []
    monkeypatch.setattr(local_node.socket, "getaddrinfo", _resolver(_ANSWERS))
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node, "warning", warned.append)
    monkeypatch.setattr(local_node, "info", lambda _: None)
    lan = "https://192.168.1.30"
    # A backend another machine could use: the agent advertises its address on the route to it. No address
    # here to join with: unmarked.
    assert local_node.advertised_and_mark(lan) == ("", False)
    assert local_node.advertised_and_mark(lan, "192.168.1.30") == ("192.168.1.30", True)
    assert local_node.advertised_and_mark(lan, "::ffff:192.168.1.30") == ("192.168.1.30", True)
    assert local_node.advertised_and_mark(lan, " spark.lan ", remote=True) == ("spark.lan", False)
    assert local_node.advertised_and_mark(lan, gateway_in_container=False) == ("", False)
    monkeypatch.setattr(local_node, "this_host_address", lambda: "192.168.1.30")
    address, marked = local_node.advertised_and_mark("https://localhost")
    assert (address, marked) == ("192.168.1.30", True)
    lines = local_node._build_env_lines("https://localhost", address, "tok")
    assert "FADEN_NODE_AGENT_HOST=192.168.1.30" in lines  # it joins at the address it is marked with
    monkeypatch.setattr(local_node, "this_host_address", lambda: None)
    # No address found: the agent would offer its models at loopback, out of the gateway's reach.
    assert local_node.advertised_and_mark("https://localhost") == ("", False)
    assert local_node.advertised_and_mark(lan, "[::1]") == ("[::1]", False)
