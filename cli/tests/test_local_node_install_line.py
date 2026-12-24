"""The backend's install line, which a release install runs for a local node with root rights.

It is fetched from a server whose certificate was checked (the install's own authority for this machine's own
console), never through a redirect, and over plain HTTP only from the machine itself with a development option.
The enrolment token goes to it in a file of the user's own, never as an argument: every account can read a
command's arguments.
"""

from __future__ import annotations

import http.server
import ssl
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from faden_cli.core import local_node, tls

DONE = type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()


@pytest.fixture()
def linux(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[list[str]]:
    """A Linux release install whose home folder is *tmp_path*: the commands it would run."""
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node.Path, "home", lambda: tmp_path)
    run: list[list[str]] = []
    monkeypatch.setattr(local_node.subprocess, "run", lambda cmd, **_kw: run.append(cmd) or DONE)
    monkeypatch.setattr(local_node.shutil, "which", lambda _name: "ssh")
    return run


@pytest.mark.parametrize("url", ["http://192.0.2.7:8000", "http://ai.example.internal", "ftp://localhost"])
def test_plain_http_from_another_machine_is_refused(
    linux: list[list[str]], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], url: str,
) -> None:
    """Neither fetched here nor sent to a remote host to fetch, not even for development."""
    monkeypatch.setattr(local_node, "_fetch_install_line", lambda *_a: pytest.fail("fetched"))
    common = {"backend_url": url, "advertise_host": "", "enrollment_token": "tok", "use_sudo": True}
    assert not local_node._provision_release(**common)
    assert not local_node._provision_release(**common, allow_http=True)
    assert not local_node._provision_remote_release(remote_host="u@h", **common)
    assert linux == []
    assert "not an HTTPS address" in " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize("url", ["https://localhost", "https://127.0.0.1:8443", "https://ai.example.internal"])
def test_https_is_taken(url: str) -> None:
    assert local_node._install_line_refusal(url) is None
    assert local_node._install_line_refusal(url, remote=True) is None


@pytest.mark.parametrize("url", ["http://127.0.0.1:8000", "http://localhost", "http://[::1]:8080"])
def test_plain_http_from_this_machine_only_for_development(
    linux: list[list[str]], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], url: str,
) -> None:
    """Any account here that answers on that port while the console is down could hand over its own line."""
    monkeypatch.setattr(local_node, "_fetch_install_line", lambda *_a: pytest.fail("fetched"))
    assert not local_node._provision_release(
        backend_url=url, advertise_host="", enrollment_token="tok", use_sudo=True,
    )
    assert linux == []
    out = " ".join(capsys.readouterr().out.split())
    assert "--local-node-allow-http" in out
    assert "faden tls generate" in out
    assert local_node._install_line_refusal(url, allow_http=True) is None


def test_deploy_offers_plain_http_only_as_a_development_option() -> None:
    from faden_cli.commands.deploy import deploy_cmd  # noqa: PLC0415

    option = next(p for p in deploy_cmd.params if p.name == "local_node_allow_http")
    assert option.is_flag
    assert option.default is False
    assert "Development only" in (option.help or "")


@pytest.mark.parametrize("url", ["http://localhost", "http://127.0.0.1:8000"])
def test_a_remote_host_takes_https_only(
    linux: list[list[str]], capsys: pytest.CaptureFixture[str], url: str,
) -> None:
    """There, localhost is the remote host itself, where any account could answer on that port."""
    assert not local_node._provision_remote_release(
        remote_host="u@h", backend_url=url, advertise_host="", enrollment_token="tok", use_sudo=True,
    )
    assert linux == []
    assert "on the remote host" in " ".join(capsys.readouterr().out.split())
    assert local_node._install_line_refusal(url, remote=True, allow_http=True)


def test_a_token_that_is_not_one_line_is_not_sent(linux: list[list[str]]) -> None:
    assert not local_node._provision_remote_release(
        remote_host="u@h", backend_url="https://ai.example.internal", advertise_host="",
        enrollment_token="tok\nFADEN_TOKEN\nid", use_sudo=True,
    )
    assert linux == []


def test_the_token_is_a_file_of_the_users_own_not_an_argument(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(local_node.platform, "system", lambda: "Linux")
    monkeypatch.setattr(local_node.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(local_node, "_fetch_install_line", lambda *_a: "#!/bin/sh\n")
    seen: list[tuple[Any, ...]] = []

    def run(cmd: list[str], **kw: Any) -> Any:
        script, token = Path(cmd[1]), Path(cmd[3])
        assert cmd[2] == "--token-file"
        assert token.parent == script.parent
        assert local_node._TOKEN_VARIABLE not in kw["env"]
        seen.append((script.parent.parent, script.read_text(), token.read_text()))
        if sys.platform != "win32":
            seen.append((script.parent.stat().st_mode & 0o777, token.stat().st_mode & 0o777))
        return DONE

    monkeypatch.setattr(local_node.subprocess, "run", run)
    assert local_node._provision_release(
        backend_url="https://localhost", advertise_host="", enrollment_token="tok", use_sudo=True
    )
    assert seen[0] == (tmp_path, "#!/bin/sh\n", "tok")
    if sys.platform != "win32":
        assert seen[1] == (0o700, 0o600)
    assert list(tmp_path.iterdir()) == []  # both are gone again


def test_without_a_token_the_line_asks_to_join(
    linux: list[list[str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(local_node, "_fetch_install_line", lambda *_a: "#!/bin/sh\n")
    assert local_node._provision_release(
        backend_url="https://localhost", advertise_host="", enrollment_token="", use_sudo=True
    )
    (cmd,) = linux
    assert cmd[2:] == ["--join", "https://localhost"]


def test_a_remote_host_gets_the_token_on_ssh_input_into_a_file(
    linux: list[list[str]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(local_node.subprocess, "run", lambda cmd, **kw: sent.append(kw["input"]) or DONE)
    assert local_node._provision_remote_release(
        remote_host="u@h", backend_url="https://ai.example.internal", advertise_host="",
        enrollment_token="tok-123", use_sudo=True,
    )
    (script,) = sent
    lines = script.splitlines()
    # The token is only the content of the file it is written to, never on a command line.
    assert [line for line in lines if "tok-123" in line] == ["tok-123"]
    assert lines[lines.index("tok-123") - 1] == "cat > \"$TOKF\" <<'FADEN_TOKEN'"
    assert "trap 'rm -f \"$TMP\" \"$TOKF\"' EXIT" in lines
    assert lines[-1].endswith('sh "$TMP" --token-file "$TOKF" --backend https://ai.example.internal')
    assert "ENROLLMENT_TOKEN" not in script
    fetch = 'curl -fsSL --max-redirs 0 -o "$TMP" https://ai.example.internal/api/install/faden-agent.sh'
    assert fetch in lines


# ── fetched from a checked server ────────────────────────────────────────


#: What the console below serves as its install line.
SERVED = {"line": b"#!/bin/sh\n"}


@pytest.fixture()
def https_console(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """A console here over HTTPS, its certificate from the install's own authority: (URL, authority)."""
    install = tmp_path / "install"
    install.mkdir()
    tls.generate(install)
    SERVED["line"] = b"#!/bin/sh\n"

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/api/install/faden-agent.sh":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(SERVED["line"])
            else:
                self.send_response(302)
                self.send_header("Location", "/api/install/faden-agent.sh")
                self.end_headers()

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


def test_the_line_comes_from_a_checked_server(https_console: tuple[str, Path], tmp_path: Path) -> None:
    """Checked against the install's authority by name, as the line's own curl checks it: root runs it."""
    url, ca = https_console
    assert local_node._fetch_install_line(url, ca) == "#!/bin/sh\n"
    other = tmp_path / "other"
    other.mkdir()
    tls.generate(other)
    assert local_node._fetch_install_line(url, other / tls.TLS_DIR / tls.CA_PUBLIC_FILE) is None
    assert local_node._fetch_install_line(url, None) is None  # not a public certificate
    assert local_node._fetch_install_line(url, tmp_path / "missing.crt") is None
    assert local_node._fetch_install_line(f"{url}/elsewhere", ca) is None  # a redirect


@pytest.fixture()
def http_console() -> Iterator[str]:
    """A console on this machine over plain HTTP that sends every request elsewhere."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", "http://192.0.2.7/api/install/faden-agent.sh")
            self.end_headers()

        def log_message(self, *_args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_a_redirect_from_this_machine_to_another_is_not_followed(http_console: str) -> None:
    assert local_node._fetch_install_line(http_console, None) is None


@pytest.mark.skipif(sys.platform != "linux", reason="reads another process's arguments in /proc")
def test_on_linux_the_running_line_carries_no_token(
    https_console: tuple[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """End to end: the line as fetched runs, and what any account can read of it holds no token."""
    url, ca = https_console
    home = tmp_path / "home"
    home.mkdir()
    out = tmp_path / "seen"
    monkeypatch.setattr(local_node.Path, "home", lambda: home)
    monkeypatch.setenv("SEEN", str(out))
    line = (
        "#!/bin/sh\n"
        'while [ $# -gt 0 ]; do case "$1" in --token-file) tf="$2"; shift ;; esac; shift; done\n'
        '{ tr "\\0" " " < /proc/$$/cmdline; echo; stat -c %a "$tf" "$(dirname "$tf")"; cat "$tf"; }'
        ' > "$SEEN"\n'
    )
    SERVED["line"] = line.encode()
    assert local_node._provision_release(
        backend_url=url, advertise_host="", enrollment_token="tok-e2e", use_sudo=True, ca_file=ca
    )
    cmdline, *rest = out.read_text().splitlines()
    assert "--token-file" in cmdline
    assert "tok-e2e" not in cmdline
    assert rest == ["600", "700", "tok-e2e"]
    assert list(home.iterdir()) == []
