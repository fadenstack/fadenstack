"""The installer the operator runs, and what it refuses to pretend.

The point of generating this server-side is that the human assembles nothing:
the address, the build and the digest are all filled in before the script
leaves the backend. The tests below pin the three things that would quietly
undo that -- a script that guesses a platform, a plan that claims a digest it
did not compute, and an install that says "verified" when nothing was checked.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from faden_backend.web.api import install as install_api

ORIGIN = "http://192.0.2.220:8000"


def _script() -> str:
    return install_api.render_installer(ORIGIN)


# ── what the script is, and is not ───────────────────────────────────────


class TestScript:
    def test_carries_this_backend_so_nobody_has_to_type_it(self) -> None:
        assert f'BACKEND="{ORIGIN}"' in _script()

    def test_is_never_piped_into_a_shell(self) -> None:
        """The whole security argument against the neighbours rests on this.

        The script lands on disk so it can be read before it is run.
        """
        script = _script()
        assert "| bash" not in script
        assert "| sh" not in script

    def test_verifies_what_it_downloads(self) -> None:
        script = _script()
        assert "sha256sum" in script
        assert 'ACTUAL" != "$SHA"' in script

    def test_refuses_to_install_what_it_cannot_verify(self) -> None:
        """There is no "nothing was verified" path: no valid digest, no install."""
        script = _script()
        assert "nothing was verified" not in script
        assert "Refusing to install" in script

    def test_does_not_ask_the_operator_to_pick_an_architecture(self) -> None:
        script = _script()
        assert "uname -m" in script
        assert "uname -s" in script

    @pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
    def test_is_valid_posix_shell(self, tmp_path: Path) -> None:
        path = tmp_path / "install.sh"
        path.write_text(_script(), encoding="utf-8", newline="\n")
        result = subprocess.run(
            ["sh", "-n", str(path)], capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stderr

    @pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
    def test_rejects_an_option_it_does_not_understand(self, tmp_path: Path) -> None:
        path = tmp_path / "install.sh"
        path.write_text(_script(), encoding="utf-8", newline="\n")
        result = subprocess.run(
            ["sh", str(path), "--wat"], capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 2
        assert "Unknown option" in result.stderr


# ── the plan: where the build comes from, and what it hashes to ──────────

PIN = {
    "linux-aarch64": hashlib.sha256(b"agent 0.2.8 aarch64").hexdigest(),
    "linux-x86_64": hashlib.sha256(b"agent 0.2.8 x86_64").hexdigest(),
}


@pytest.fixture()
def pinned(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setattr(install_api, "pinned_digest", PIN.get)
    return PIN


async def _plan(client: AsyncClient, platform: str = "linux-aarch64") -> dict[str, str | None]:
    return (await client.get("/api/install/plan", params={"platform": platform})).json()


def test_the_release_pins_the_agent_it_hands_out() -> None:
    """The tracked agent_release.json is for AGENT_VERSION and names both architectures."""
    for build in ("linux-x86_64", "linux-aarch64"):
        digest = install_api.pinned_digest(build)
        assert digest is not None and len(digest) == 64
        int(digest, 16)


def test_a_pin_for_another_version_pins_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pin = tmp_path / "agent_release.json"
    pin.write_text(
        '{"version": "0.0.1", "sha256": {"linux-x86_64": "' + "a" * 64 + '"}}', encoding="utf-8"
    )
    monkeypatch.setattr(install_api, "__file__", str(tmp_path / "__init__.py"))
    assert install_api.pinned_digest("linux-x86_64") is None


@pytest.mark.anyio()
async def test_plan_carries_the_pinned_digest_with_no_local_copy(
    client: AsyncClient, fastapi_app: FastAPI, monkeypatch: pytest.MonkeyPatch, pinned: dict[str, str]
) -> None:
    """A pip-installed server holds no agent, and still says what it must hash to."""
    monkeypatch.setattr(install_api, "local_binary", lambda _build: None)
    body = await _plan(client)
    assert body["platform"] == "linux-aarch64"
    assert str(body["url"]).startswith("https://github.com/")
    assert body["source"] == "release"
    assert body["sha256"] == pinned["linux-aarch64"]


@pytest.mark.anyio()
async def test_a_mac_plan_offers_the_notarized_package_when_it_is_pinned(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin = {"macos-arm64": "a" * 64, "macos-arm64-pkg": "b" * 64, "linux-aarch64": "c" * 64}
    monkeypatch.setattr(install_api, "pinned_digest", pin.get)
    monkeypatch.setattr(install_api, "local_binary", lambda _build: None)
    body = await _plan(client, "darwin-arm64")
    assert body["sha256"] == "a" * 64
    assert body["package_sha256"] == "b" * 64
    assert str(body["package_url"]).endswith(
        f"/node-agent-v{install_api.AGENT_VERSION}/faden-agent-macos-arm64.pkg"
    )
    assert body["package_binary"] == f"/Library/Fadenstack/staging/faden-agent-{install_api.AGENT_VERSION}"
    # Linux never gets one, whatever the pin holds.
    assert "package_url" not in await _plan(client, "linux-aarch64")


@pytest.mark.anyio()
async def test_a_mac_plan_without_a_pinned_package_is_the_bare_binary(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(install_api, "pinned_digest", {"macos-arm64": "a" * 64}.get)
    monkeypatch.setattr(install_api, "local_binary", lambda _build: None)
    body = await _plan(client, "darwin-arm64")
    assert body["sha256"] == "a" * 64
    assert not any(key.startswith("package_") for key in body)


@pytest.mark.anyio()
async def test_plan_offers_no_build_it_cannot_verify(
    client: AsyncClient, fastapi_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(install_api, "local_binary", lambda _build: None)
    monkeypatch.setattr(install_api, "pinned_digest", lambda _build: None)
    body = await _plan(client)
    assert body["url"] is None and body["sha256"] is None
    assert "pins no agent" in str(body["reason"])


@pytest.mark.anyio()
async def test_plan_serves_the_pinned_local_copy_as_a_fallback(
    client: AsyncClient,
    fastapi_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pinned: dict[str, str],
) -> None:
    """The air-gapped case: the node never needs to reach the internet.

    Both sources are offered and the *node* chooses, because whether there is
    internet is a fact about the node rather than about this server. The digest
    is the pinned one either way.
    """
    binary = tmp_path / "faden-agent-linux-aarch64"
    binary.write_bytes(b"agent 0.2.8 aarch64")
    monkeypatch.setattr(install_api, "local_binary", lambda _build: binary)
    body = await _plan(client)
    assert body["source"] == "release+backend"
    assert "/api/install/binary/linux-aarch64" in str(body["fallback_url"])
    assert str(body["url"]).startswith("https://github.com/")
    assert body["sha256"] == pinned["linux-aarch64"]


@pytest.mark.anyio()
async def test_a_local_copy_that_is_not_the_pinned_build_is_set_aside(
    client: AsyncClient,
    fastapi_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pinned: dict[str, str],
) -> None:
    """Nothing replaces the server's copy when the server is upgraded.

    A stale copy used to be pinned by its own digest, so the new release failed
    the install script's check. Now the pin decides: the copy is not offered,
    not as a fallback and not from the binary endpoint.
    """
    binary = tmp_path / "faden-agent-linux-aarch64"
    binary.write_bytes(b"agent 0.1.12")
    monkeypatch.setattr(install_api, "local_binary", lambda _build: binary)
    body = await _plan(client)
    assert (body["source"], body["sha256"], body["fallback_url"]) == (
        "release", pinned["linux-aarch64"], None,
    )
    assert (await client.get("/api/install/binary/linux-aarch64")).status_code == 404


@pytest.mark.anyio()
async def test_the_pinned_local_copy_is_served(
    client: AsyncClient,
    fastapi_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pinned: dict[str, str],
) -> None:
    binary = tmp_path / "faden-agent-linux-aarch64"
    binary.write_bytes(b"agent 0.2.8 aarch64")
    monkeypatch.setattr(install_api, "local_binary", lambda _build: binary)
    r = await client.get("/api/install/binary/linux-aarch64")
    assert r.status_code == 200
    assert r.content == b"agent 0.2.8 aarch64"


@pytest.mark.anyio()
async def test_a_developers_own_build_carries_its_own_digest(
    client: AsyncClient,
    fastapi_app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pinned: dict[str, str],
) -> None:
    """A build in the checkout's dist/ differs from the release by construction."""
    binary = tmp_path / "faden-agent-linux-aarch64"
    binary.write_bytes(b"agent 0.2.8, built just now")
    monkeypatch.setattr(install_api, "local_binary", lambda _build: binary)
    monkeypatch.setattr(install_api, "_source_checkout_binary_dir", lambda: tmp_path)
    body = await _plan(client)
    assert body["source"] == "checkout"
    assert "/api/install/binary/linux-aarch64" in str(body["url"])
    assert body["fallback_url"] is None
    assert body["sha256"] == hashlib.sha256(binary.read_bytes()).hexdigest()
    assert (await client.get("/api/install/binary/linux-aarch64")).status_code == 200


# ── the install line refuses what does not match ─────────────────────────


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
class TestInstallLineVerification:
    """Run the generated script against a stand-in curl that serves a plan and a file."""

    GOOD = b"#!/bin/sh\nexit 0\n"

    def _run(
        self, tmp_path: Path, plan_sha: str | None, served: bytes, args: tuple[str, ...] = ()
    ) -> subprocess.CompletedProcess[str]:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (tmp_path / "served").write_bytes(served)
        sha = f'"sha256": "{plan_sha}",' if plan_sha is not None else ""
        (tmp_path / "plan.json").write_text(
            f'{{"url": "https://example.invalid/agent", {sha} "source": "release"}}',
            encoding="utf-8", newline="\n",
        )
        curl = bin_dir / "curl"
        curl.write_text(
            "#!/bin/sh\n"
            'out=""\n'
            'while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift ;; esac; shift; done\n'
            f'if [ -n "$out" ]; then cat "{tmp_path.as_posix()}/served" > "$out"; '
            f'else cat "{tmp_path.as_posix()}/plan.json"; fi\n',
            encoding="utf-8", newline="\n",
        )
        curl.chmod(0o755)
        # Linux whatever runs the test: these are about the digest, not the Mac path.
        _stub(bin_dir, "uname", 'case "$1" in -s) echo Linux ;; -m) echo x86_64 ;; esac')
        script = tmp_path / "install.sh"
        script.write_text(_script(), encoding="utf-8", newline="\n")
        target = tmp_path / "out" / "faden-agent"
        return subprocess.run(
            ["sh", str(script), "--user", "--install-path", str(target), "--backend", ORIGIN, *args],
            capture_output=True, text=True, timeout=60,
            env={**os.environ, "PATH": f"{bin_dir.as_posix()}{os.pathsep}{os.environ['PATH']}",
                 "HOME": str(tmp_path), "AGENT_ARGS": str(tmp_path / "agent-args")},
        )

    def test_a_download_that_does_not_match_is_refused(self, tmp_path: Path) -> None:
        pin = hashlib.sha256(self.GOOD).hexdigest()
        result = self._run(tmp_path, pin, b"someone else's binary")
        assert result.returncode == 1
        assert "does not match the expected SHA-256" in result.stderr
        assert pin in result.stderr
        assert not (tmp_path / "out" / "faden-agent").exists()

    def test_a_plan_with_no_digest_is_refused(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, None, self.GOOD)
        assert result.returncode == 1
        assert "Refusing to install" in result.stderr
        assert not (tmp_path / "out" / "faden-agent").exists()

    def test_a_download_that_matches_is_installed(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, hashlib.sha256(self.GOOD).hexdigest(), self.GOOD)
        assert "Verified." in result.stdout, result.stdout + result.stderr
        assert (tmp_path / "out" / "faden-agent").read_bytes() == self.GOOD

    def test_a_token_from_a_file_enrols_on_linux(self, tmp_path: Path) -> None:
        """The token reaches the agent from the file, as one from --token would."""
        token = tmp_path / "token"
        token.write_text("tok-from-file\n")
        agent = b'#!/bin/sh\necho "$1 $FADEN_NODE_AGENT_ENROLLMENT_TOKEN" > "$AGENT_ARGS"\n'
        result = self._run(tmp_path, hashlib.sha256(agent).hexdigest(), agent, ("--token-file", str(token)))
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "agent-args").read_text().split() == ["start", "tok-from-file"]


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
class TestTheJoinRunsWhereTheServiceRuns:
    """The join runs as the account the service will run as, in the same kind of service.

    An update on a machine whose agent was a user service set up a system service
    beside it and joined again as root: approving that cut the running agent off.
    A first install under sudo saved the credential in root's place, while the new
    service ran as the account behind sudo and looked in that account's home.
    uname, id, getent and sudo are stand-ins; the "agent" records how it was
    called and what it was handed.
    """

    AGENT = (b'#!/bin/sh\necho "$*|SUDO_USER=${SUDO_USER-unset}|XDG=${XDG_RUNTIME_DIR-unset}'
             b'|HOME=$HOME|STORE=${FADEN_NODE_AGENT_MODEL_STORE-unset}" > "$AGENT_ARGS"\n'
             b'for a in "$@"; do case "$a" in *server-ca.crt) cat "$a" > "$AGENT_ARGS.ca" ;; esac; done\n')

    def _run(
        self,
        tmp_path: Path,
        *,
        uid: int = 0,
        sudo_user: str | None = "tester",
        user_unit: bool = False,
        system_unit: str | None = None,
        system_on: bool = False,
        system_env: str | None = None,
        passwordless: bool = True,
        args: tuple[str, ...] = ("--join", ORIGIN),
    ) -> subprocess.CompletedProcess[str]:
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        home = tmp_path / "home"
        home.mkdir()
        systemd = tmp_path / "systemd"
        (systemd / "multi-user.target.wants").mkdir(parents=True)
        (tmp_path / "served").write_bytes(self.AGENT)
        sha = hashlib.sha256(self.AGENT).hexdigest()
        (tmp_path / "plan.json").write_text(
            f'{{"url": "https://example.invalid/agent", "sha256": "{sha}", "source": "release"}}',
            encoding="utf-8", newline="\n",
        )
        _stub(bin_dir, "curl",
              'out=""\n'
              'while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift ;; esac; shift; done\n'
              f'echo fetched >> "{tmp_path.as_posix()}/requests"\n'
              f'if [ -n "$out" ]; then cat "{tmp_path.as_posix()}/served" > "$out"; '
              f'else cat "{tmp_path.as_posix()}/plan.json"; fi')
        _stub(bin_dir, "uname", 'case "$1" in -s) echo Linux ;; -m) echo x86_64 ;; esac')
        name = "root" if uid == 0 else "tester"
        _stub(bin_dir, "id",
              f'case "$1" in -u) if [ $# -gt 1 ]; then echo 1000; else echo {uid}; fi ;; -un) echo {name} ;; esac')
        # $PWD, not tmp_path: a Windows path's drive colon would split the passwd line.
        _stub(bin_dir, "getent",
              'case "$2" in 1000) n=tester ;; *) n=$2 ;; esac\necho "$n:x:1000:1000::$PWD/home:/bin/sh"')
        _stub(bin_dir, "sudo",
              f'echo "$*" >> "{tmp_path.as_posix()}/sudo"\n'
              f'case "$1" in -n) exit {0 if passwordless else 1} ;; esac\n'
              'while [ $# -gt 0 ]; do case "$1" in -u) shift 2 ;; --preserve-env=*) shift ;; *) break ;; esac; done\n'
              'exec "$@"')
        if user_unit:
            wants = home / ".config" / "systemd" / "user" / "default.target.wants"
            wants.mkdir(parents=True)
            (wants / "faden-agent.service").write_text("enabled", encoding="utf-8")
        if system_unit is not None:
            (systemd / "faden-agent.service").write_text(system_unit, encoding="utf-8", newline="\n")
            if system_on:
                (systemd / "multi-user.target.wants" / "faden-agent.service").write_text(
                    system_unit, encoding="utf-8", newline="\n")
        env_file = tmp_path / "faden-agent.env"
        if system_env is not None:
            env_file.write_text(system_env, encoding="utf-8", newline="\n")
        script = tmp_path / "install.sh"
        script.write_text(
            _script()
            .replace(install_api.LINUX_SYSTEMD_DIR, systemd.as_posix())
            .replace(install_api.LINUX_SYSTEM_ENV_FILE, env_file.as_posix()),
            encoding="utf-8", newline="\n",
        )
        env = {"PATH": f"{bin_dir.as_posix()}{os.pathsep}{os.environ['PATH']}",
               "HOME": "/root" if uid == 0 else str(home), "AGENT_ARGS": str(tmp_path / "agent-args")}
        if sudo_user is not None:
            env["SUDO_USER"] = sudo_user
        return subprocess.run(["sh", str(script), *args], capture_output=True, text=True,
                              timeout=60, env=env, cwd=tmp_path)

    @staticmethod
    def _agent(tmp_path: Path) -> dict[str, str]:
        called, *rest = (tmp_path / "agent-args").read_text().strip().split("|")
        return {"args": called.strip(), **dict(field.split("=", 1) for field in rest)}

    @staticmethod
    def _sudo(tmp_path: Path) -> str:
        log = tmp_path / "sudo"
        return log.read_text() if log.exists() else ""

    def _system_path(self, tmp_path: Path, *extra: str) -> tuple[str, ...]:
        """A system install's binary goes here, not into the real /usr/local/bin."""
        return ("--join", ORIGIN, "--install-path", (tmp_path / "out" / "faden-agent").as_posix(), *extra)

    def test_an_update_under_sudo_keeps_the_user_service(self, tmp_path: Path) -> None:
        """The DGX case: a user service, a system unit left over and turned off, the console's sudo line."""
        result = self._run(tmp_path, user_unit=True, system_unit="[Service]\nUser=tester\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "tester's user service: updating it there" in result.stdout
        agent = self._agent(tmp_path)
        assert agent["args"] == f"join --user {ORIGIN}"
        assert agent["SUDO_USER"] == "unset"
        assert agent["XDG"] == "/run/user/1000"
        assert agent["HOME"].endswith("/home")
        assert (tmp_path / "home" / ".local" / "bin" / "faden-agent").read_bytes() == self.AGENT
        sudo = self._sudo(tmp_path)
        assert "-u tester install -m 0755" in sudo
        assert "-u tester env -u SUDO_USER" in sudo

    def test_an_update_without_sudo_keeps_the_user_service(self, tmp_path: Path) -> None:
        """Passwordless sudo used to make this a system install beside the user service."""
        result = self._run(tmp_path, uid=1000, sudo_user=None, user_unit=True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._agent(tmp_path)["args"] == f"join --user {ORIGIN}"
        assert (tmp_path / "home" / ".local" / "bin" / "faden-agent").read_bytes() == self.AGENT
        assert self._sudo(tmp_path) == ""

    def test_roots_own_user_service_stays_a_user_service(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, sudo_user=None, user_unit=True, args=self._system_path(tmp_path))
        assert result.returncode == 0, result.stdout + result.stderr
        agent = self._agent(tmp_path)
        assert agent["args"] == f"join --user {ORIGIN}"
        assert agent["SUDO_USER"] == "unset"
        assert self._sudo(tmp_path) == ""

    def test_a_first_install_under_sudo_joins_as_the_account_behind_sudo(self, tmp_path: Path) -> None:
        """The service runs as that account, so the credential is saved by that account."""
        result = self._run(tmp_path, args=self._system_path(tmp_path))
        assert result.returncode == 0, result.stdout + result.stderr
        agent = self._agent(tmp_path)
        assert agent["args"] == f"join {ORIGIN}"
        assert agent["SUDO_USER"] == "unset"
        # no user manager: the agent must not fall back to a user service
        assert agent["XDG"] == "unset"
        assert agent["HOME"].endswith("/home")
        assert "-u tester env -u SUDO_USER" in self._sudo(tmp_path)
        assert (tmp_path / "out" / "faden-agent").read_bytes() == self.AGENT

    def test_the_account_behind_sudo_gets_a_copy_of_the_authority_it_can_read(self, tmp_path: Path) -> None:
        ca = tmp_path / "private" / "server-ca.crt"
        ca.parent.mkdir()
        ca.write_text("the authority\n", encoding="utf-8")
        result = self._run(tmp_path, args=self._system_path(tmp_path, "--ca-file", ca.as_posix()))
        assert result.returncode == 0, result.stdout + result.stderr
        called = self._agent(tmp_path)["args"].split()
        assert called[:2] == ["join", "--ca-file"]
        assert "private" not in called[2]
        assert (tmp_path / "agent-args.ca").read_text() == "the authority\n"

    def test_a_first_install_as_root_itself_is_roots_service(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, sudo_user=None, args=self._system_path(tmp_path))
        assert result.returncode == 0, result.stdout + result.stderr
        agent = self._agent(tmp_path)
        assert agent["args"] == f"join {ORIGIN}"
        assert agent["SUDO_USER"] == "unset"
        assert self._sudo(tmp_path) == ""

    def test_an_update_of_a_system_service_joins_as_its_account_with_its_settings(
        self, tmp_path: Path
    ) -> None:
        """The settings file is root's alone; they reach the account through its environment.

        Never on a command line, which every account on the machine can read (ASVS 5.0 V13.3.2)."""
        result = self._run(
            tmp_path, system_unit="[Service]\nUser=svc\n", system_on=True,
            system_env="# kept\nFADEN_NODE_AGENT_MODEL_STORE=/data/models\nnot-a-setting=1\n",
            args=self._system_path(tmp_path),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "a system service: updating it there" in result.stdout
        agent = self._agent(tmp_path)
        assert agent["args"] == f"join {ORIGIN}"
        assert agent["SUDO_USER"] == "unset"
        assert agent["XDG"] == "unset"
        assert agent["STORE"] == "/data/models"
        sudo = self._sudo(tmp_path)
        assert "-u svc --preserve-env=FADEN_NODE_AGENT_MODEL_STORE env -u SUDO_USER" in sudo
        assert "/data/models" not in sudo  # never on a command line

    def test_a_service_account_given_as_a_number_is_named(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, system_unit="[Service]\nUser=1000\r\n", system_on=True,
                           args=self._system_path(tmp_path))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "-u tester env -u SUDO_USER" in self._sudo(tmp_path)

    def test_a_system_service_of_root_is_updated_by_root(self, tmp_path: Path) -> None:
        """Not rewritten for whoever ran sudo: that would move the agent's credential."""
        result = self._run(tmp_path, system_unit="[Service]\nType=simple\n", system_on=True,
                           args=self._system_path(tmp_path))
        assert result.returncode == 0, result.stdout + result.stderr
        agent = self._agent(tmp_path)
        assert agent["args"] == f"join {ORIGIN}"
        assert agent["SUDO_USER"] == "unset"
        assert self._sudo(tmp_path) == ""

    def test_two_agents_are_refused_before_anything_is_downloaded(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, user_unit=True, system_unit="[Service]\nUser=tester\n",
                           system_on=True)
        assert result.returncode == 1
        assert "two agents are set up here" in result.stderr
        assert not (tmp_path / "requests").exists()
        assert not (tmp_path / "agent-args").exists()

    @pytest.mark.parametrize("passwordless", [True, False])
    def test_a_system_service_without_sudo_is_refused_before_anything_is_downloaded(
        self, tmp_path: Path, passwordless: bool
    ) -> None:
        """Without root its settings cannot be read, and a user install beside it would cut it off."""
        result = self._run(tmp_path, uid=1000, sudo_user=None, system_unit="[Service]\nUser=tester\n",
                           system_on=True, passwordless=passwordless)
        assert result.returncode == 1
        assert "with sudo in front" in result.stderr
        assert not (tmp_path / "requests").exists()

    def test_user_scope_beside_a_system_service_is_refused(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, system_unit="[Service]\nUser=tester\n", system_on=True,
                           args=("--user", "--join", ORIGIN))
        assert result.returncode == 2
        assert "second agent" in result.stderr
        assert not (tmp_path / "requests").exists()

    def test_a_token_enrolment_is_left_as_it_was(self, tmp_path: Path) -> None:
        """The token path enrols from the service itself, under its own account: not changed here."""
        token = tmp_path / "token"
        token.write_text("tok\n")
        result = self._run(tmp_path, user_unit=True,
                           args=("--backend", ORIGIN, "--token-file", str(token),
                                 "--install-path", (tmp_path / "out" / "faden-agent").as_posix()))
        assert result.returncode == 0, result.stdout + result.stderr
        agent = self._agent(tmp_path)
        assert agent["args"] == "start"
        assert agent["SUDO_USER"] == "tester"


def _stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8", newline="\n")
    path.chmod(0o755)


# What the script runs besides the stubs, linked into a PATH that has nothing else,
# so a test can take a hashing tool away.
_SCRIPT_TOOLS = ("sh", "sed", "tr", "mktemp", "rm", "cat", "dirname", "basename", "chmod",
                 "mkdir", "install", "printf", "env")


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
class TestInstallerOnAMac:
    """The script as a Mac runs it: uname, sw_vers, id and sysctl are stand-ins.

    Nothing here touches the real machine: the "agent" the script hands over
    to is a stand-in that records how it was called.
    """

    AGENT = b"#!/bin/sh\necho \"$@\" > \"$AGENT_ARGS\"\n"

    def _run(
        self,
        tmp_path: Path,
        *,
        arch: str = "arm64",
        translated: str = "0",
        macos: str = "27.0",
        uid: int = 0,
        args: tuple[str, ...] = ("--join", ORIGIN),
        served: bytes | None = None,
        plan_sha: str | None = None,
        hashers: dict[str, str] | None = None,
        isolated_path: bool = False,
        package: dict[str, str] | None = None,
        package_bytes: bytes | None = None,
        installer: str = "exit 0",
        stat: str = 'echo "0 755"',
    ) -> subprocess.CompletedProcess[str]:
        served = self.AGENT if served is None else served
        plan_sha = hashlib.sha256(self.AGENT).hexdigest() if plan_sha is None else plan_sha
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        (tmp_path / "served").write_bytes(served)
        extra = "".join(f', "{key}": "{value}"' for key, value in (package or {}).items())
        (tmp_path / "plan.json").write_text(
            f'{{"platform": "macos-arm64", "url": "{ORIGIN}/api/install/binary/macos-arm64", '
            f'"sha256": "{plan_sha}", "source": "checkout"{extra}}}',
            encoding="utf-8", newline="\n",
        )
        if package_bytes is not None:
            (tmp_path / "served.pkg").write_bytes(package_bytes)
        _stub(bin_dir, "curl",
              'out=""; url=""\n'
              'while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift ;; -*) ;; *) url="$1" ;; esac; shift; done\n'
              f'echo "$url" >> "{tmp_path.as_posix()}/requests"\n'
              'case "$url" in *.pkg)\n'
              f'  [ -f "{tmp_path.as_posix()}/served.pkg" ] || exit 22\n'
              f'  cat "{tmp_path.as_posix()}/served.pkg" > "$out"; exit 0 ;;\n'
              'esac\n'
              f'if [ -n "$out" ]; then cat "{tmp_path.as_posix()}/served" > "$out"; '
              f'else cat "{tmp_path.as_posix()}/plan.json"; fi')
        _stub(bin_dir, "installer", f'echo "$@" >> "{tmp_path.as_posix()}/installer"\n{installer}')
        _stub(bin_dir, "pkgutil", f'echo "$@" >> "{tmp_path.as_posix()}/pkgutil"')
        _stub(bin_dir, "stat", stat)
        _stub(bin_dir, "uname", f'case "$1" in -s) echo Darwin ;; -m) echo {arch} ;; esac')
        _stub(bin_dir, "sysctl", f"echo {translated}")
        _stub(bin_dir, "sw_vers", f"echo {macos}")
        _stub(bin_dir, "id", f'case "$1" in -u) echo {uid} ;; -un) echo tester ;; esac')
        _stub(bin_dir, "sudo", "echo sudo must not be used >&2; exit 99")
        for name, body in (hashers or {}).items():
            _stub(bin_dir, name, body)
        path = bin_dir.as_posix()
        if isolated_path:
            for tool in _SCRIPT_TOOLS:
                found = shutil.which(tool)
                if found and not (bin_dir / tool).exists():
                    (bin_dir / tool).symlink_to(found)
        else:
            path = f"{path}{os.pathsep}{os.environ['PATH']}"
        script = tmp_path / "install.sh"
        # The pkg's /Library/Fadenstack, relocated under tmp_path: no test touches the real one.
        script.write_text(_script().replace(install_api.MAC_PKG_LIBRARY, self._library(tmp_path)),
                          encoding="utf-8", newline="\n")
        return subprocess.run(
            ["sh", str(script), *args], capture_output=True, text=True, timeout=60,
            env={"PATH": path, "HOME": str(tmp_path), "AGENT_ARGS": str(tmp_path / "agent-args")},
        )

    @staticmethod
    def _fetched(tmp_path: Path) -> bool:
        return (tmp_path / "requests").exists()

    def test_an_intel_mac_is_refused_before_anything_is_downloaded(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, arch="x86_64")
        assert result.returncode == 1
        assert "Intel Mac" in result.stderr and "Apple Silicon" in result.stderr
        assert not self._fetched(tmp_path)

    def test_an_apple_silicon_shell_under_rosetta_is_not_an_intel_mac(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, arch="x86_64", translated="1")
        assert result.returncode == 0, result.stderr
        assert "platform=darwin-arm64" in (tmp_path / "requests").read_text()

    def test_a_macos_older_than_the_certified_one_is_refused_before_download(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, macos="15.7.2")
        assert result.returncode == 1
        assert f"macOS {install_api.MIN_MACOS_MAJOR} or newer" in result.stderr
        assert "15.7.2" in result.stderr
        assert not self._fetched(tmp_path)

    @pytest.mark.parametrize("macos", ["26.0", "26.1", "26.4.1"])
    def test_a_macos_26_is_refused_before_download(self, tmp_path: Path, macos: str) -> None:
        result = self._run(tmp_path, macos=macos)
        assert result.returncode == 1
        assert f"macOS {install_api.MIN_MACOS_MAJOR} or newer" in result.stderr
        assert install_api.MIN_MACOS_MAJOR == 27
        assert macos in result.stderr
        assert not self._fetched(tmp_path)

    @pytest.mark.parametrize("macos", ["27.0", "27.2", "28.0"])
    def test_macos_27_and_newer_pass_the_version_check(self, tmp_path: Path, macos: str) -> None:
        result = self._run(tmp_path, macos=macos)
        assert result.returncode == 0, result.stderr
        assert "or newer" not in result.stderr
        assert self._fetched(tmp_path)

    def test_without_root_it_asks_for_sudo_and_never_falls_back_to_a_user_service(
        self, tmp_path: Path
    ) -> None:
        result = self._run(tmp_path, uid=501)
        assert result.returncode == 1
        assert "Run this with sudo" in result.stderr
        # the file's name, not $0 -- which is "sh" when the script came through a pipe
        assert f"sudo sh faden-agent.sh --join {ORIGIN}" in result.stderr
        assert "sudo must not be used" not in result.stderr
        assert not self._fetched(tmp_path)

    def test_the_sudo_hint_keeps_the_ca_file(self, tmp_path: Path) -> None:
        (tmp_path / "server-ca.crt").write_text("ca", encoding="utf-8")
        result = self._run(tmp_path, uid=501, args=("--join", ORIGIN, "--ca-file", str(tmp_path / "server-ca.crt")))
        assert result.returncode == 1
        ca = f"{tmp_path.resolve()}/server-ca.crt"
        assert f"sudo sh faden-agent.sh --join {ORIGIN} --ca-file '{ca}'" in result.stderr

    def test_the_sudo_hint_quotes_a_ca_path_with_a_quote_in_it(self, tmp_path: Path) -> None:
        folder = tmp_path / "it's here"
        folder.mkdir()
        (folder / "server-ca.crt").write_text("ca", encoding="utf-8")
        result = self._run(tmp_path, uid=501, args=("--join", ORIGIN, "--ca-file", str(folder / "server-ca.crt")))
        assert result.returncode == 1
        hint = next(line for line in result.stderr.splitlines() if "sudo sh faden-agent.sh" in line)
        # What a shell makes of the pasted hint: the path comes back whole.
        words = subprocess.run(
            ["sh", "-c", 'eval "set -- $1"; printf "%s\\n" "$@"', "_", hint.split("sudo ", 1)[1]],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout.splitlines()
        assert words[-2:] == ["--ca-file", f"{folder.resolve()}/server-ca.crt"]

    def test_user_scope_is_refused(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, args=("--user", "--join", ORIGIN))
        assert result.returncode == 2
        assert "not available on a Mac" in result.stderr

    def test_root_hands_the_verified_download_to_the_agent_to_join(self, tmp_path: Path) -> None:
        result = self._run(tmp_path)
        assert result.returncode == 0, result.stderr
        assert "Verified." in result.stdout
        assert "platform=darwin-arm64" in (tmp_path / "requests").read_text()
        assert (tmp_path / "agent-args").read_text().split() == ["join", ORIGIN]

    def test_a_token_is_handed_to_start(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, args=("--backend", ORIGIN, "--token", "tok"))
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "agent-args").read_text().split() == ["start"]

    def test_a_token_from_a_file_enrols_as_one_from_the_command(self, tmp_path: Path) -> None:
        token = tmp_path / "token"
        token.write_text("tok-from-file\n")
        # The agent notes the token it was started with.
        agent = b'#!/bin/sh\necho "$1 $FADEN_NODE_AGENT_ENROLLMENT_TOKEN" > "$AGENT_ARGS"\n'
        result = self._run(tmp_path, args=("--backend", ORIGIN, "--token-file", str(token)), served=agent,
                           plan_sha=hashlib.sha256(agent).hexdigest())
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "agent-args").read_text().split() == ["start", "tok-from-file"]

    @pytest.mark.parametrize("content", [None, ""])
    def test_a_token_file_without_a_token_stops_before_any_download(self, tmp_path: Path, content: str | None) -> None:
        token = tmp_path / "token"
        if content is not None:
            token.write_text(content)
        result = self._run(tmp_path, args=("--backend", ORIGIN, "--token-file", str(token)))
        assert result.returncode == 1
        assert "holds no token" in result.stderr
        assert not (tmp_path / "requests").exists()

    def test_a_download_that_does_not_match_is_never_run(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, served=b"#!/bin/sh\ntouch \"$AGENT_ARGS\"\n")
        assert result.returncode == 1
        assert "does not match the expected SHA-256" in result.stderr
        assert not (tmp_path / "agent-args").exists()

    def test_a_mac_hashes_with_shasum_not_its_bsd_sha256sum(self, tmp_path: Path) -> None:
        # macOS's /sbin/sha256sum: other options, other output. It must not be used.
        result = self._run(tmp_path, hashers={"sha256sum": "echo bsd sha256sum used >&2; exit 64"})
        assert result.returncode == 0, result.stderr
        assert "bsd sha256sum used" not in result.stderr

    def test_a_failing_hash_tool_is_a_refusal_not_an_empty_match(self, tmp_path: Path) -> None:
        # The old pipeline: sha256sum failed, cut exited 0, and the fallback never ran.
        result = self._run(tmp_path, hashers={"shasum": "echo broken >&2; exit 1"})
        assert result.returncode == 1
        assert "shasum -a 256 failed" in result.stderr
        assert not (tmp_path / "agent-args").exists()

    def test_a_hash_tool_that_prints_no_digest_is_refused(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, hashers={"shasum": 'echo "not-a-digest  $3"'})
        assert result.returncode == 1
        assert "gave no SHA-256" in result.stderr

    # ── the notarized pkg, when the release has one ──────────────────────────

    PKG = b"xar! a flat package"
    STAGED_NAME = "faden-agent-0.0.0-test"

    @staticmethod
    def _library(tmp_path: Path) -> str:
        return f"{tmp_path.as_posix()}/Library/Fadenstack"

    def _staged(self, tmp_path: Path) -> Path:
        return Path(self._library(tmp_path)) / "staging" / self.STAGED_NAME

    def _package(self, tmp_path: Path, **overrides: str) -> dict[str, str]:
        return {
            "package_url": "https://github.com/x/faden-agent-macos-arm64.pkg",
            "package_sha256": hashlib.sha256(self.PKG).hexdigest(),
            "package_binary": self._staged(tmp_path).as_posix(),
        } | overrides

    def _stages(self, tmp_path: Path, content: bytes | None = None, *, link: bool = False) -> str:
        """An Installer stand-in that stages *content* (the served agent) as the pkg would."""
        source = tmp_path / "to-stage"
        source.write_bytes(self.AGENT if content is None else content)
        staged = self._staged(tmp_path).as_posix()
        put = f'ln -s "{source.as_posix()}" "{staged}"' if link else f'cp "{source.as_posix()}" "{staged}"'
        return f'mkdir -p "$(dirname "{staged}")"\n{put}'

    def test_a_package_is_installed_and_its_verified_copy_joins(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, package=self._package(tmp_path), package_bytes=self.PKG,
                           installer=self._stages(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "Package verified and installed." in result.stdout
        assert "-pkg" in (tmp_path / "installer").read_text()
        assert (tmp_path / "agent-args").read_text().split() == ["join", ORIGIN]
        # Cleaned up: the staged copy, the staging directory and the receipt.
        assert not self._staged(tmp_path).exists()
        assert not self._staged(tmp_path).parent.exists()
        assert "--forget com.fadenstack.agent.pkg" in (tmp_path / "pkgutil").read_text()

    def test_the_agent_runs_from_its_own_copy_not_from_staging(self, tmp_path: Path) -> None:
        # The stand-in agent records where it ran from.
        agent = b'#!/bin/sh\necho "$0" > "$AGENT_ARGS"\n'
        result = self._run(tmp_path, served=agent, plan_sha=hashlib.sha256(agent).hexdigest(),
                           package=self._package(tmp_path), package_bytes=self.PKG,
                           installer=self._stages(tmp_path, agent))
        assert result.returncode == 0, result.stderr
        ran_from = (tmp_path / "agent-args").read_text().strip()
        assert ran_from.endswith("/faden-agent-pkg")
        assert "/staging/" not in ran_from

    def test_without_a_package_nothing_is_installed_with_installer(self, tmp_path: Path) -> None:
        result = self._run(tmp_path)
        assert result.returncode == 0, result.stderr
        assert not (tmp_path / "installer").exists()

    def test_an_unreachable_package_falls_back_to_the_verified_agent(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, package=self._package(tmp_path))
        assert result.returncode == 0, result.stderr
        assert "installing the verified agent itself" in result.stdout
        assert not (tmp_path / "installer").exists()
        assert (tmp_path / "agent-args").read_text().split() == ["join", ORIGIN]

    def test_a_package_that_does_not_match_is_never_installed(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, package=self._package(tmp_path), package_bytes=b"something else")
        assert result.returncode == 1
        assert "package does not match the expected SHA-256" in result.stderr
        assert not (tmp_path / "installer").exists()
        assert not (tmp_path / "agent-args").exists()

    def test_a_package_without_a_valid_digest_is_refused(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, package=self._package(tmp_path, package_sha256="nope"),
                           package_bytes=self.PKG)
        assert result.returncode == 1
        assert "without a valid SHA-256" in result.stderr
        assert not (tmp_path / "installer").exists()

    @pytest.mark.parametrize("staged", ["/usr/local/bin/faden-agent", "", "../x", "a/b"])
    def test_a_package_staged_elsewhere_is_refused(self, tmp_path: Path, staged: str) -> None:
        # The script removes the staged copy afterwards: it must name nothing else.
        where = staged if staged.startswith("/") else f"{self._library(tmp_path)}/staging/{staged}"
        result = self._run(tmp_path, package=self._package(tmp_path, package_binary=where),
                           package_bytes=self.PKG)
        assert result.returncode == 1
        assert "stages the agent outside" in result.stderr
        assert not (tmp_path / "installer").exists()

    @pytest.mark.parametrize("owner_mode", ["501 755", "0 775", "0 757", "0 777"])
    def test_a_staging_directory_not_roots_alone_is_refused_before_installer(
        self, tmp_path: Path, owner_mode: str
    ) -> None:
        (tmp_path / "Library" / "Fadenstack").mkdir(parents=True)
        result = self._run(tmp_path, package=self._package(tmp_path), package_bytes=self.PKG,
                           installer=self._stages(tmp_path), stat=f'echo "{owner_mode}"')
        assert result.returncode == 1
        assert "is not root's alone" in result.stderr
        assert not (tmp_path / "installer").exists()
        assert not (tmp_path / "agent-args").exists()

    def test_a_staging_directory_that_is_a_symlink_is_refused(self, tmp_path: Path) -> None:
        (tmp_path / "Library").mkdir()
        (tmp_path / "elsewhere").mkdir()
        (tmp_path / "Library" / "Fadenstack").symlink_to(tmp_path / "elsewhere")
        result = self._run(tmp_path, package=self._package(tmp_path), package_bytes=self.PKG,
                           installer=self._stages(tmp_path))
        assert result.returncode == 1
        assert "is not root's alone" in result.stderr
        assert not (tmp_path / "installer").exists()

    def test_a_staged_symlink_is_not_run(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, package=self._package(tmp_path), package_bytes=self.PKG,
                           installer=self._stages(tmp_path, link=True))
        assert result.returncode == 1
        assert "staged no plain file" in result.stderr
        assert not (tmp_path / "agent-args").exists()
        assert not self._staged(tmp_path).is_symlink()  # cleaned up all the same

    def test_a_package_installer_refuses_is_not_joined(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, package=self._package(tmp_path), package_bytes=self.PKG,
                           installer="exit 1")
        assert result.returncode == 1
        assert "Installer refused" in result.stderr
        assert "-target /" in (tmp_path / "installer").read_text()
        assert not (tmp_path / "agent-args").exists()
        # ...and the receipt is forgotten on the way out.
        assert "--forget com.fadenstack.agent.pkg" in (tmp_path / "pkgutil").read_text()

    def test_a_package_that_staged_another_build_is_not_joined(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, package=self._package(tmp_path), package_bytes=self.PKG,
                           installer=self._stages(tmp_path, b"#!/bin/sh\necho other build\n"))
        assert result.returncode == 1
        assert "staged another build" in result.stderr
        assert not (tmp_path / "agent-args").exists()
        assert not self._staged(tmp_path).exists()

    def test_no_hash_tool_at_all_is_a_refusal(self, tmp_path: Path) -> None:
        result = self._run(tmp_path, isolated_path=True)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "neither sha256sum nor shasum" in result.stderr
        assert not (tmp_path / "agent-args").exists()


def _outside_darwin(script: str) -> str:
    """The script as Linux runs it: without its top-level ``if [ "$OS" = darwin ]`` blocks."""
    kept: list[str] = []
    skipping = False
    for line in script.splitlines(keepends=True):
        if not skipping and line.startswith('if [ "$OS" = darwin ]; then'):
            skipping = True
        elif skipping:
            skipping = line.rstrip("\n") != "fi"
        else:
            kept.append(line)
    return "".join(kept)


#: The Linux part of the script as rendered for https://x.example by the core the
#: Mac work started from (054b177b), plus the --token-file option, which changes nothing
#: when it is not given. The Mac changes must leave the rest byte for byte;
#: a deliberate change to the Linux installer updates this digest with it.
#: Since node agent 0.3.2: AGENT_VERSION="0.3.2" is the one line that differs.
#: Since 0.7.4.1: the join runs where the service runs (TestTheJoinRunsWhereTheServiceRuns).
#: Since node agent 0.3.3 (0.7.5): AGENT_VERSION="0.3.3" is the one line that differs.
LINUX_SCRIPT_SHA256 = "8497afb15a9f4daca957d50ac3c7391fad665f0913f1d1365df30a34d48f328f"


def test_the_linux_script_is_unchanged_by_the_mac_work() -> None:
    script = install_api.render_installer("https://x.example")
    assert script.count('if [ "$OS" = darwin ]; then') == 2
    linux = _outside_darwin(script)
    assert "PKG_" not in linux and "installer -pkg" not in linux
    assert hashlib.sha256(linux.encode()).hexdigest() == LINUX_SCRIPT_SHA256


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
class TestHashToolOnLinux:
    """Linux keeps GNU sha256sum, and falls back to shasum only when it is missing."""

    def _hash_block(self, tmp_path: Path, tools: dict[str, str]) -> subprocess.CompletedProcess[str]:
        script = _script()
        block = script[script.index('echo "  Checking it is'):script.index('echo "  Verified."')]
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for tool in _SCRIPT_TOOLS:
            found = shutil.which(tool)
            if found:
                (bin_dir / tool).symlink_to(found)
        for name, body in tools.items():
            _stub(bin_dir, name, body)
        (tmp_path / "faden-agent").write_bytes(b"x")
        harness = tmp_path / "h.sh"
        harness.write_text(
            f'set -eu\nOS=linux\nTMP="{tmp_path.as_posix()}"\nSHA={"ab" * 32}\n{block}echo VERIFIED\n',
            newline="\n",
        )
        return subprocess.run(["sh", str(harness)], capture_output=True, text=True, timeout=30,
                              env={"PATH": bin_dir.as_posix()})

    def test_gnu_sha256sum_is_used_when_present(self, tmp_path: Path) -> None:
        result = self._hash_block(tmp_path, {"sha256sum": f'echo "{"ab" * 32}  $1"',
                                             "shasum": "exit 1"})
        assert "VERIFIED" in result.stdout, result.stderr

    def test_shasum_is_the_fallback(self, tmp_path: Path) -> None:
        result = self._hash_block(tmp_path, {"shasum": f'echo "{"ab" * 32}  $3"'})
        assert "VERIFIED" in result.stdout, result.stderr


@pytest.mark.anyio()
async def test_a_release_backend_offers_no_mac_build_until_one_is_pinned(
    client: AsyncClient, fastapi_app: FastAPI, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, pinned: dict[str, str],
) -> None:
    """The checkout source is a developer's build: an installed backend never hands one out.

    Until A2 pins a signed Mac release, a backend that is not a checkout says it
    has nothing to verify -- even holding a stray copy of the file.
    """
    assert "macos-arm64" not in pinned
    stray = tmp_path / "faden-agent-macos-arm64"
    stray.write_bytes(b"somebody's Mac build")
    monkeypatch.setattr(install_api, "local_binary", lambda _build: stray)
    monkeypatch.setattr(install_api, "_source_checkout_binary_dir", lambda: None)
    body = await _plan(client, "darwin-arm64")
    assert body["platform"] == "macos-arm64"
    assert body["url"] is None and body["sha256"] is None
    assert "pins no agent" in str(body["reason"])
    assert (await client.get("/api/install/binary/macos-arm64")).status_code == 404


@pytest.mark.anyio()
async def test_a_checkout_serves_its_own_mac_build_with_its_digest(
    client: AsyncClient, fastapi_app: FastAPI, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """How a development Mac build reaches the installer before A2: verified all the same."""
    binary = tmp_path / "faden-agent-macos-arm64"
    binary.write_bytes(b"agent built on a Mac just now")
    monkeypatch.setattr(install_api, "local_binary", lambda _build: binary)
    monkeypatch.setattr(install_api, "_source_checkout_binary_dir", lambda: tmp_path)
    body = await _plan(client, "darwin-arm64")
    assert body["source"] == "checkout"
    assert body["sha256"] == hashlib.sha256(binary.read_bytes()).hexdigest()


@pytest.mark.anyio()
async def test_an_intel_mac_has_no_build(client: AsyncClient, fastapi_app: FastAPI) -> None:
    body = await _plan(client, "darwin-x86_64")
    assert body["url"] is None and body["sha256"] is None


@pytest.mark.anyio()
async def test_arm64_and_aarch64_are_the_same_build(
    client: AsyncClient, fastapi_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``uname -m`` says aarch64; plenty of tooling says arm64."""
    monkeypatch.setattr(install_api, "local_binary", lambda _build: None)
    a = (await client.get("/api/install/plan", params={"platform": "linux-arm64"})).json()
    b = (await client.get("/api/install/plan", params={"platform": "linux-aarch64"})).json()
    assert a["url"] == b["url"]


@pytest.mark.anyio()
async def test_an_unpublished_platform_says_so_rather_than_guessing(
    client: AsyncClient, fastapi_app: FastAPI
) -> None:
    r = await client.get("/api/install/plan", params={"platform": "linux-riscv64"})
    body = r.json()
    assert body["url"] is None
    assert "riscv64" in body["reason"]


@pytest.mark.anyio()
async def test_the_script_is_downloadable_without_a_login(
    client: AsyncClient, fastapi_app: FastAPI
) -> None:
    """A machine that has never enrolled has no credential to present."""
    r = await client.get("/api/install/faden-agent.sh")
    assert r.status_code == 200
    assert "faden-agent.sh" in r.headers.get("content-disposition", "")
    assert "#!/bin/sh" in r.text


@pytest.mark.anyio()
async def test_binary_endpoint_404s_for_an_unknown_build(
    client: AsyncClient, fastapi_app: FastAPI
) -> None:
    r = await client.get("/api/install/binary/linux-vax")
    assert r.status_code == 404


@pytest.mark.anyio()
async def test_the_installer_unescapes_the_urls_it_is_given(
    client: AsyncClient, fastapi_app: FastAPI
) -> None:
    r"""JSON may escape forward slashes, and this encoder does.

    The script pulls URLs out of the plan with sed. Without unescaping, every
    one arrived as ``https:\/\/host\/path`` and curl rejected it with "URL
    using bad/illegal format" -- from both sources, so the installer could
    never fetch the agent at all.
    """
    script = (await client.get("/api/install/faden-agent.sh")).text
    assert r"sed 's|\\/|/|g'" in script, "the plan's escaped slashes are never undone"


@pytest.mark.anyio()
async def test_enrolling_as_root_is_not_handed_a_bare_flag(
    client: AsyncClient, fastapi_app: FastAPI
) -> None:
    """``sudo -E`` keeps the environment; root has no sudo to pass it to.

    Running the token path as root -- the ordinary case for an installer --
    executed a bare ``-E`` and died with "-E: not found", after the agent had
    already been installed. It read as a broken agent rather than a broken
    installer.
    """
    script = (await client.get("/api/install/faden-agent.sh")).text
    assert "$SUDO -E " not in script
    assert "SUDO_E=\"\"" in script and 'SUDO_E="sudo -E"' in script


# -- where the served binary comes from -----------------------------------


class TestBinaryResolution:
    """One built file, not two that are supposed to match.

    `build-binary.sh` writes into agent/dist/. That output used
    to be copied into `agent_binary_dir` by hand, and the served copy drifted
    a build behind the built one with nothing to say so -- the served x86_64
    agent was a build old and carried no licence, while the aarch64 build
    existed and had never been copied at all, so the backend reported having
    no aarch64 agent.
    """

    def test_prefers_the_build_output_when_nothing_is_configured(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "dist"
        checkout.mkdir()
        monkeypatch.setattr(
            install_api.settings,
            "agent_binary_dir",
            install_api.DEFAULT_AGENT_BINARY_DIR,
        )
        monkeypatch.setattr(
            install_api, "_source_checkout_binary_dir", lambda: checkout
        )

        assert install_api._local_binary_dirs()[0] == checkout

    def test_an_operators_directory_outranks_a_checkout_on_the_same_disk(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Configuring it is a deliberate act and has to mean something.

        An air-gapped site that places binaries somewhere specific must not
        have a checkout that happens to sit above the backend quietly win.
        """
        chosen = tmp_path / "chosen"
        chosen.mkdir()
        monkeypatch.setattr(install_api.settings, "agent_binary_dir", str(chosen))
        monkeypatch.setattr(
            install_api, "_source_checkout_binary_dir", lambda: tmp_path / "dist"
        )

        assert install_api._local_binary_dirs() == [chosen]

    def test_a_deployment_with_no_checkout_still_reads_its_own_directory(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            install_api.settings,
            "agent_binary_dir",
            install_api.DEFAULT_AGENT_BINARY_DIR,
        )
        monkeypatch.setattr(install_api, "_source_checkout_binary_dir", lambda: None)

        assert install_api._local_binary_dirs() == [
            Path(install_api.DEFAULT_AGENT_BINARY_DIR)
        ]

    def test_finds_every_platform_the_build_produced(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The aarch64 build existed in dist/ and was invisible to the API."""
        checkout = tmp_path / "dist"
        checkout.mkdir()
        for build in ("linux-x86_64", "linux-aarch64"):
            (checkout / f"faden-agent-{build}").write_bytes(b"ELF")
        monkeypatch.setattr(
            install_api.settings,
            "agent_binary_dir",
            install_api.DEFAULT_AGENT_BINARY_DIR,
        )
        monkeypatch.setattr(
            install_api, "_source_checkout_binary_dir", lambda: checkout
        )

        assert install_api.local_binary("linux-aarch64") is not None
        assert install_api.local_binary("linux-x86_64") is not None
        assert install_api.local_binary("macos-arm64") is None

    def test_the_checkout_path_points_at_the_agents_real_build_output(self) -> None:
        """Guards the parents[5] hop: a moved module breaks this silently."""
        if not (Path(install_api.__file__).resolve().parents[5] / "agent" / "dist").is_dir():
            pytest.skip("agent/dist is not built here (sh agent/build-binary.sh makes it)")
        found = install_api._source_checkout_binary_dir()
        assert found is not None, "running from a checkout, so this must resolve"
        assert found.name == "dist"
        assert found.parent.name == "agent"
        assert (found.parent / "build-binary.sh").is_file()


# -- the address the console tells operators to install against ------------


class TestInstallAddress:
    """The console must not hand out an address only it can reach.

    It built the install command from the browser's own URL, on the
    assumption that the operator and the machine see this backend the same
    way. On a dev proxy the operator is at localhost:5173, so the command
    read `curl -fsSLO http://localhost:5173/...` -- which on the machine
    being added fetches from that machine, and finds nothing. The failure is
    silent until somebody runs it on real hardware.
    """

    @pytest.mark.parametrize(
        ("host", "expected"),
        [
            ("localhost", True),
            ("localhost:5173", True),
            ("127.0.0.1", True),
            ("127.0.0.1:8000", True),
            ("::1", True),
            ("[::1]:8000", True),
            ("192.0.2.220", False),
            ("192.0.2.220:8000", False),
            ("faden.internal", False),
        ],
    )
    def test_knows_which_addresses_mean_only_this_machine(
        self, host: str, expected: bool
    ) -> None:
        assert install_api._is_loopback(host) is expected

    def test_offers_only_addresses_another_machine_could_use(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import socket as _socket
        from collections import namedtuple

        Addr = namedtuple("Addr", "family address")
        monkeypatch.setattr(
            install_api.psutil,
            "net_if_addrs",
            lambda: {
                "Loopback": [Addr(_socket.AF_INET, "127.0.0.1")],
                "Ethernet": [Addr(_socket.AF_INET, "192.0.2.220")],
                # Windows hands out one of these when DHCP fails; it reaches
                # nothing.
                "Unplugged": [Addr(_socket.AF_INET, "169.254.10.1")],
                "IPv6 only": [Addr(_socket.AF_INET6, "fe80::1")],
            },
        )

        urls = [c["url"] for c in install_api.reachable_origins()]

        assert urls == [f"http://192.0.2.220:{install_api.settings.port}"]

    def test_ranks_a_real_adapter_above_the_virtual_ones(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A workstation has many, and all but one are useless here."""
        import socket as _socket
        from collections import namedtuple

        Addr = namedtuple("Addr", "family address")
        monkeypatch.setattr(
            install_api.psutil,
            "net_if_addrs",
            lambda: {
                "VirtualBox Host-Only Network": [Addr(_socket.AF_INET, "192.168.56.1")],
                "vEthernet (Default Switch)": [Addr(_socket.AF_INET, "172.24.224.1")],
                "Tailscale": [Addr(_socket.AF_INET, "100.64.0.59")],
                "Wi-Fi 3": [Addr(_socket.AF_INET, "192.0.2.220")],
            },
        )

        first = install_api.reachable_origins()[0]

        assert first["interface"] == "Wi-Fi 3"
        assert "192.0.2.220" in first["url"]

    def test_names_the_interface_so_the_operator_can_choose(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import socket as _socket
        from collections import namedtuple

        Addr = namedtuple("Addr", "family address")
        monkeypatch.setattr(
            install_api.psutil,
            "net_if_addrs",
            lambda: {"Ethernet 2": [Addr(_socket.AF_INET, "10.0.0.5")]},
        )

        assert install_api.reachable_origins()[0]["interface"] == "Ethernet 2"

    def test_an_inventory_failure_does_not_block_onboarding(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom() -> dict[str, list[object]]:
            raise OSError("no such device")

        monkeypatch.setattr(install_api.psutil, "net_if_addrs", _boom)

        assert install_api.reachable_origins() == []


def test_the_logger_can_print_the_characters_this_service_uses() -> None:
    """Log lines were lost, not mangled, and only when running headless.

    Windows gives a redirected stdout the cp1252 codec. Several log messages
    here contain an arrow; each one raised UnicodeEncodeError inside loguru's
    sink, which swallowed it as "--- End of logging error ---" and dropped
    the line -- so the log lacked exactly the messages describing what was
    happening, in the mode where the log is all there is.
    """
    import io

    from faden_backend import log as backend_log

    class _Cp1252Stdout(io.TextIOWrapper):
        def __init__(self) -> None:
            super().__init__(io.BytesIO(), encoding="cp1252", errors="strict")
            self.reconfigured: dict[str, object] = {}

        def reconfigure(self, **kwargs: object) -> None:  # type: ignore[override]
            self.reconfigured = kwargs

    stream = _Cp1252Stdout()
    original = backend_log.sys.stdout
    backend_log.sys.stdout = stream  # type: ignore[assignment]
    try:
        backend_log._use_utf8_stdout()
    finally:
        backend_log.sys.stdout = original  # type: ignore[assignment]

    assert stream.reconfigured == {"encoding": "utf-8", "errors": "replace"}


# -- installing without root -------------------------------------------------


def _privilege_block() -> str:
    script = _script()
    start = script.index("# -- with what privilege")
    end = script.index("# -- which build")
    return script[start:end]


def _decide(tmp_path: Path, *, sudo_ok: bool, uid: int = 1000, extra: str = "") -> dict[str, str]:
    """Run the installer's privilege decision against stub sudo and id."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "sudo").write_text(f"#!/bin/sh\nexit {0 if sudo_ok else 1}\n", newline="\n")
    (bin_dir / "id").write_text(
        f'#!/bin/sh\ncase "$1" in -u) echo {uid} ;; -un) echo tester ;; esac\n', newline="\n"
    )
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)
    harness = tmp_path / "decide.sh"
    harness.write_text(
        "set -eu\n"
        'INSTALL_PATH="/usr/local/bin/faden-agent"\n'
        "INSTALL_PATH_SET=0\nFORCE_USER=0\n"
        # set by the block before it: nobody else's agent is on the machine
        'RUN_AS=""\nOWNER_HOME=""\nKEEP_USER=0\n'
        f"{extra}\n"
        + _privilege_block()
        + 'echo "ROOTLESS=$ROOTLESS"\necho "INSTALL_PATH=$INSTALL_PATH"\n',
        newline="\n",
    )
    result = subprocess.run(
        ["sh", str(harness)],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "HOME": "/home/tester"},
    )
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


@pytest.mark.skipif(shutil.which("sh") is None, reason="no POSIX sh available")
class TestInstallingWithoutRoot:
    """On both DGX nodes sudo needs a password.

    A run without root installed the binary and then died writing the service
    unit, leaving an agent that ran only while somebody's shell was open.
    """

    def test_no_root_and_no_passwordless_sudo_means_a_home_install(self, tmp_path: Path) -> None:
        decided = _decide(tmp_path, sudo_ok=False)
        assert decided["ROOTLESS"] == "1"
        assert decided["INSTALL_PATH"] == "/home/tester/.local/bin/faden-agent"

    def test_passwordless_sudo_keeps_the_system_install(self, tmp_path: Path) -> None:
        decided = _decide(tmp_path, sudo_ok=True)
        assert decided["ROOTLESS"] == "0"
        assert decided["INSTALL_PATH"] == "/usr/local/bin/faden-agent"

    def test_root_is_a_system_install(self, tmp_path: Path) -> None:
        decided = _decide(tmp_path, sudo_ok=False, uid=0)
        assert decided["ROOTLESS"] == "0"

    def test_user_can_be_asked_for_even_with_sudo(self, tmp_path: Path) -> None:
        decided = _decide(tmp_path, sudo_ok=True, extra="FORCE_USER=1")
        assert decided["ROOTLESS"] == "1"

    def test_an_explicit_path_is_kept(self, tmp_path: Path) -> None:
        decided = _decide(
            tmp_path,
            sudo_ok=False,
            extra='INSTALL_PATH="/opt/me/faden-agent"\nINSTALL_PATH_SET=1',
        )
        assert decided["INSTALL_PATH"] == "/opt/me/faden-agent"

    def test_the_service_it_starts_is_a_user_one(self) -> None:
        script = _script()
        assert '"$INSTALL_PATH" join $SCOPE "$@" "$BACKEND"' in script
        assert 'SCOPE="--user"' in script


def test_the_backend_expects_the_agent_version_the_checkout_builds() -> None:
    """The installer pins a version; it must be the one build-binary.sh produces.

    Skipped outside a checkout, where there is no agent source to compare to.
    """
    import tomllib

    agent_pyproject = Path(install_api.__file__).resolve().parents[5] / "agent" / "pyproject.toml"
    if not agent_pyproject.is_file():
        pytest.skip("no agent source beside this backend")
    version = tomllib.loads(agent_pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert install_api.AGENT_VERSION == version


@pytest.mark.parametrize(
    ("running", "announced"),
    [("0.1.18", True), ("v0.2.2", True), (install_api.AGENT_VERSION, False), ("9.0.0", False), (None, False), ("dev", False)],
    ids=["older", "older-with-v", "current", "newer", "unknown", "unparsable"],
)
def test_a_newer_agent_is_announced_for_an_older_machine_only(running: str | None, announced: bool) -> None:
    """Shown on the machine (NodeDTO.agent_update); updating stays the operator's step."""
    from faden_backend.web.api.admin.system.schema import NodeDTO  # noqa: PLC0415

    node = NodeDTO(id="n", agent_id="a", host="192.0.2.49", status="healthy", version=running,
                   created_at="2026-09-29T00:00:00Z", updated_at="2026-09-29T00:00:00Z")
    assert node.model_dump()["agent_update"] == (install_api.AGENT_VERSION if announced else None)


@pytest.mark.anyio()
async def test_a_clients_forwarded_host_does_not_reach_the_install_script(
    client: AsyncClient, fastapi_app: FastAPI
) -> None:
    """The script is run as root on a new machine; the address in it is the one the caller reached."""
    r = await client.get(
        "/api/install/faden-agent.sh",
        headers={"Host": "faden.example:8443", "X-Forwarded-Host": "probe.invalid", "X-Forwarded-Proto": "https"},
    )
    assert r.status_code == 200
    assert "probe.invalid" not in r.text
    assert "https://faden.example:8443" in r.text


@pytest.mark.anyio()
async def test_a_host_that_is_not_a_plain_name_is_not_put_in_the_script(
    client: AsyncClient, fastapi_app: FastAPI
) -> None:
    r = await client.get("/api/install/faden-agent.sh", headers={"Host": 'evil.invalid";touch /x;"'})
    assert r.status_code == 200
    assert "evil.invalid" not in r.text
