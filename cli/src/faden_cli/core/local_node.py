"""Local node-agent provisioning helpers for dev/deploy workflows."""

from __future__ import annotations

import ipaddress
import os
import platform
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import httpx

from faden_cli.core.console import console, error, info, success, warning
from faden_cli.core.private_files import write_private
from faden_cli.core.edge import is_this_machine_url, trust_for, verify_for
from faden_cli.core.registry import CORE_REPO, core_repo_clone_url
from faden_cli.core.sysinfo import apple_silicon

# The agent lives in the core repository, under agent/.
_NODE_AGENT_DIR = "agent"


def create_enrollment_token(
    backend_url: str,
    api_token: str,
    *,
    note: str = "Auto-enrolled local node",
    install_dir: Path | None = None,
    this_host: bool = False,
) -> str | None:
    """Create an enrollment token via the backend API.

    Returns the plaintext token string, or None on failure. *install_dir* is the install the console's
    certificate is checked against (verify_for). *this_host* asks for a token that marks the machine as the
    server's own (``advertised_and_mark``).
    """
    url = f"{backend_url.rstrip('/')}/api/admin/system/nodes/enrollment-tokens"
    headers = {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }
    try:
        body = {"note": note, **({"this_host": True} if this_host else {})}
        resp = httpx.post(
            url, json=body, headers=headers, timeout=15,
            verify=verify_for(backend_url, install_dir),
        )
        if resp.status_code in (200, 201):
            token = resp.json().get("token", "")
            if token:
                success("Enrollment token created for local node.")
                return token
            error("Enrollment token response missing 'token' field.")
            return None
        error(f"Failed to create enrollment token (HTTP {resp.status_code}): {resp.text}")
        return None
    except (httpx.HTTPError, OSError) as exc:
        error(f"Could not reach backend for enrollment token: {exc}")
        return None


def remove_local_node_agent(*, workspace: Path, use_sudo: bool = True) -> bool:
    """Stop the local node agent (systemd service and/or running process).

    The cloned source directory is intentionally left in place so that
    unpushed work is never destroyed by ``faden down --all``.

    Returns True if cleanup succeeded (or nothing to clean up).
    """
    removed_anything = False

    # ── Stop and remove systemd service (Linux only) ──────────
    if platform.system() == "Linux" and use_sudo:
        systemctl = shutil.which("systemctl")
        if systemctl:
            # Check if the service unit exists before trying to stop it
            probe = subprocess.run(  # noqa: S603
                ["systemctl", "list-unit-files", "faden-agent.service"],
                capture_output=True, text=True,
            )
            if "faden-agent.service" in (probe.stdout or ""):
                info("Stopping faden-agent systemd service…")
                _run(["sudo", "systemctl", "disable", "--now", "faden-agent"], check=False)
                _run(["sudo", "rm", "-f", "/etc/systemd/system/faden-agent.service"], check=False)
                _run(["sudo", "rm", "-f", "/etc/faden-agent.env"], check=False)
                _run(["sudo", "systemctl", "daemon-reload"], check=False)
                removed_anything = True

    # ── Kill any running agent process (cross-platform) ───────
    if platform.system() == "Windows":
        # Best-effort: kill by process name
        kill_result = subprocess.run(  # noqa: S603
            ["taskkill", "/F", "/IM", "faden-agent.exe"],
            capture_output=True, text=True,
        )
        if kill_result.returncode == 0:
            removed_anything = True
    else:
        kill_result = subprocess.run(  # noqa: S603
            ["pkill", "-f", "fadenstack.node.agent"],
            capture_output=True, text=True,
        )
        if kill_result.returncode == 0:
            removed_anything = True

    if removed_anything:
        success("Local node agent stopped.")
    else:
        info("No local node agent service found to remove.")
    return True


def _is_loopback_host(host: str) -> bool:
    """Whether *host* only ever means this machine: ``localhost``, 127.0.0.0/8 or ``::1``."""
    bare = host.strip().strip("[]").lower()
    if bare == "localhost" or bare.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(bare).is_loopback
    except ValueError:
        return False


def this_host_address() -> str | None:
    """This host's address on its default route: how containers on it and other machines reach it.

    Connecting a UDP socket sends nothing; the kernel only picks the route and its source address.
    TEST-NET-1 (RFC 5737) is never a real destination. Without a default route, the first IPv4
    address of a real interface (``tls.machine_names``) is taken.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            address = str(probe.getsockname()[0])
        if address != "0.0.0.0" and not ipaddress.ip_address(address).is_loopback:  # noqa: S104 - compared, not bound
            return address
    except (OSError, ValueError):
        pass
    from faden_cli.core.tls import machine_names  # noqa: PLC0415

    for name in machine_names():
        try:
            ip = ipaddress.ip_address(name)
        except ValueError:
            continue
        if ip.version == 4 and not ip.is_loopback and not ip.is_link_local:  # noqa: PLR2004
            return name
    return None


def same_host_advertise_host(  # noqa: PLR0911 - one return for each kind of host given
    backend_url: str, advertise_host: str = "", *, gateway_in_container: bool = True
) -> str:
    """The address an agent on the server's own host advertises for the models it serves.

    One given (``--local-node-advertise-host``) wins, as an address. With a backend URL another machine could
    use, none: the agent takes its address on the route to the backend. With a loopback one --
    ``https://localhost``, which ``faden deploy --local-node`` hands the agent on its own host -- this host's
    address: the agent would otherwise advertise 127.0.0.1, and the gateway, in its container, would call its
    own loopback for the model. Empty when no address is found; the caller says so. On a Mac none is given
    either: the agent offers its models at 127.0.0.1, its packet filter lets only loopback in, and Docker
    Desktop's containers reach that at ``host.docker.internal``. *gateway_in_container* is false for
    ``faden dev up``, whose gateway runs on the host and reaches loopback. An IPv6 address comes in brackets:
    the agent writes it into URLs.
    """
    own = advertise_host.strip()
    darwin = platform.system() == "Darwin"
    if not own:
        if darwin or not gateway_in_container or not is_loopback_url(backend_url):
            return ""
        return this_host_address() or ""
    address = _as_address(own, warn=True)
    if not _is_loopback_host(address):
        return _in_url(address)
    if darwin:
        return "127.0.0.1"  # where the Mac agent offers its models, ::1 included
    if not gateway_in_container:
        return _in_url(address)
    if _is_address(own):
        warning(
            f"{own} is this host's loopback, which the gateway's container cannot reach:"
            " pass this host's own address with --local-node-advertise-host."
        )
        return _in_url(address)
    # A name for this machine only (Ubuntu maps the host name to 127.0.1.1): advertised, the gateway's
    # container would dial itself. This host's address on its default route is what was meant.
    found = this_host_address()
    if found:
        info(f"{own} means only this host's loopback here: its models are offered at {found} instead.")
        return found
    warning(
        f"{own} means only this host's loopback here, which the gateway's container cannot reach:"
        " pass this host's own address with --local-node-advertise-host."
    )
    return own


def advertised_and_mark(
    backend_url: str, advertise_host: str = "", *, remote: bool = False, gateway_in_container: bool = True
) -> tuple[str, bool]:
    """The address the local node's agent advertises, and whether its token marks it as the server's own host.

    Both come from one lookup. On a Mac the mark has the server reach the models at loopback, so it goes only
    with a loopback address. On Linux, under ``faden deploy``, it tells the server which of its machines it
    shares its memory with, so models there keep to the share ``faden tune`` keeps for them. There it goes
    only with an address of this host other than loopback. The agent also joins with that address
    (``_join_host``), so the server never takes the machine for the host it reaches at loopback. ``faden dev
    up`` (*gateway_in_container* off) keeps no such share and marks nothing on Linux. A node on another
    machine (*remote*) advertises what was given, unmarked.
    """
    if remote:
        return advertise_host.strip(), False
    address = same_host_advertise_host(backend_url, advertise_host, gateway_in_container=gateway_in_container)
    if platform.system() != "Darwin":
        return address, gateway_in_container and bool(_own_address(address))
    return address, offers_models_at_loopback(backend_url, address)


#: NAT64's well-known prefix (RFC 6052): the last 32 bits are an IPv4 address.
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")


def _own_address(address: str) -> str:
    """*address* as the server stores it, when it is an address of this host on a network; else empty.

    By the server's rules (the backend's ``nodes/this_host.py``): an IPv4 address inside IPv6 (mapped,
    compatible, NAT64) is that IPv4 address, and 0.0.0.0 and :: mean the machine itself, as loopback does.
    A link-local address (169.254.0.0/16, fe80::/10, any with a zone) reaches no container either.
    """
    bare = address.strip()
    if len(bare) >= 2 and bare.startswith("[") and bare.endswith("]"):  # noqa: PLR2004 - one pair of brackets
        bare = bare[1:-1]
    if "%" in bare:
        return ""
    try:
        parsed: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(bare)
    except ValueError:
        return ""
    if isinstance(parsed, ipaddress.IPv6Address):
        number = int(parsed)
        # ``::`` (0) and ``::1`` (1) are unspecified and loopback, not IPv4-compatible.
        if parsed.ipv4_mapped is not None or parsed in _NAT64 or (number > 1 and not number >> 32):
            parsed = ipaddress.IPv4Address(number & 0xFFFFFFFF)
    if parsed.is_loopback or parsed.is_unspecified or parsed.is_link_local:
        return ""
    return str(parsed)


#: What a token made for the server's own host starts with (the backend's ``nodes/this_host.TOKEN_PREFIX``).
_THIS_HOST_TOKEN_PREFIX = "here."  # noqa: S105 - a prefix the server puts in front, no secret


def _this_host_token_unfit(enrollment_token: str, advertise_host: str, *, remote: bool) -> str:
    """Why a token made for the server's own host cannot go to this agent; empty when it can.

    A machine that joins at loopback with such a token counts as the host the server reaches at loopback,
    and the join decides that for good. ``faden deploy`` asks for one only on a Mac, or where the agent
    joins with an address of its own (``_join_host``). A token passed by hand gets the same rule, and
    another machine never takes one.
    """
    if not enrollment_token.startswith(_THIS_HOST_TOKEN_PREFIX):
        return ""
    if remote:
        return (
            "This enrollment token is made for the server's own host, not for another machine. Leave out"
            " --local-node-enrollment-token: a token for that machine is made for you."
        )
    if platform.system() == "Darwin" or _join_host(advertise_host):
        return ""
    return (
        "This enrollment token is made for the server's own host, and the agent here has no address of its"
        " own to join with. Pass --local-node-advertise-host <this host's address>, or leave out"
        " --local-node-enrollment-token."
    )


def _join_host(advertise_host: str) -> str:
    """The address an agent off a Mac joins with: the one it advertises, when ``_own_address`` takes it.

    Left to it, the agent joins with its address on the route to the backend: 127.0.0.1 for
    ``https://localhost``, or for a host name that Ubuntu maps to 127.0.1.1. A machine that joins at loopback
    with a token made for the server's own host counts as that host (the backend's ``nodes/this_host.py``).
    Empty on a Mac, where the server reaches the models at loopback.
    """
    if platform.system() == "Darwin":
        return ""
    return _own_address(advertise_host)


def _as_address(host: str, *, warn: bool = False) -> str:
    """*host* as an address; unchanged when it resolves to none here, or only to link addresses.

    A name would reach the server from the Docker gateway, which the server refuses as its own host. An answer
    another machine can dial wins over loopback (Ubuntu maps the host name to 127.0.1.1); a name for this
    machine only (``localhost``) is 127.0.0.1, on a Mac where the agent offers its models. An IPv4 address
    written as IPv6 (``::ffff:192.168.1.7``) is the IPv4 one.
    """
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        mapped = getattr(address, "ipv4_mapped", None)
        return str(mapped or address)
    if _is_loopback_host(host):
        return "127.0.0.1"
    answers = _answers(host)
    usable = [a for a in answers if not (a.is_loopback or a.is_unspecified or a.is_link_local)]
    if usable:
        return str(usable[0])
    if any(a.is_loopback for a in answers):
        return "127.0.0.1"
    if answers and warn:
        warning(
            f"{host} names only this host's link here, which the gateway's container cannot reach:"
            " pass this host's own address with --local-node-advertise-host."
        )
    return host


def _is_address(text: str) -> bool:
    try:
        ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        return False
    return True


def _in_url(host: str) -> str:
    """*host* as a URL carries it: an IPv6 address in brackets, anything else as it is."""
    try:
        return f"[{host}]" if ipaddress.ip_address(host).version == 6 else host  # noqa: PLR2004 - IP version
    except ValueError:
        return host


def _answers(name: str) -> list[ipaddress.IPv4Address]:
    """The IPv4 addresses this host's resolver gives for *name*; none for one it cannot resolve or encode."""
    try:
        infos = socket.getaddrinfo(name, None, socket.AF_INET, socket.SOCK_STREAM)
    except (OSError, UnicodeError):  # UnicodeError: an empty or over-long label ("spark..lan")
        return []
    answers = []
    for info_ in infos:
        try:
            answers.append(ipaddress.IPv4Address(info_[4][0]))
        except (ValueError, IndexError, TypeError):
            continue
    return answers


def is_loopback_url(url: str) -> bool:
    """Whether *url* names this machine only (``https://localhost``, ``http://127.0.0.1:8000``)."""
    return _is_loopback_host(urlparse(url).hostname or "")


def offers_models_at_loopback(backend_url: str, advertise_host: str = "") -> bool:
    """Whether the agent on the server's own host will offer its models at loopback: a Mac, given no other address.

    The server trusts that address only from a machine that joins with a token made for its own host.
    """
    own = advertise_host.strip()
    if platform.system() != "Darwin" or not is_loopback_url(backend_url):
        return False
    # Decided from the address that is advertised (same_host_advertise_host), not the name given for it.
    return not own or _is_loopback_host(_as_address(own))


def loopback_is_unreachable(backend_url: str) -> bool:
    """Whether models on *backend_url*'s loopback are out of the containers' reach (not so on a Mac)."""
    return platform.system() != "Darwin" and is_loopback_url(backend_url)


def _build_env_lines(
    backend_url: str,
    advertise_host: str,
    enrollment_token: str,
) -> list[str]:
    """Build the common env lines for all provisioning paths.

    No Loki address: the agent asks the backend where its logs go (log-sink?via=backend) and pushes them over
    its own authenticated connection. Loki's gate asks for a token no machine holds (shared/gate/bearer.conf).
    """
    lines = [
        f"FADEN_NODE_AGENT_BACKEND_URL={backend_url}",
    ]
    if advertise_host:
        lines.append(f"FADEN_NODE_AGENT_ADVERTISE_HOST={advertise_host}")
    join_host = _join_host(advertise_host)
    if join_host:
        lines.append(f"FADEN_NODE_AGENT_HOST={join_host}")
    if enrollment_token:
        lines.append(f"FADEN_NODE_AGENT_ENROLLMENT_TOKEN={enrollment_token}")
    else:
        warning("No enrollment token provided. Agent will require later onboarding.")
    return lines


def core_agent_dir(workspace: Path) -> Path | None:
    """The agent's source in a core checkout, if there is one.

    *workspace* is the development workspace (``faden dev up``: the checkout is
    ``<workspace>/fadenstack``) or the checkout itself (``faden deploy`` run in
    it). A release install has neither, and takes the released agent from its
    server instead (see :func:`_provision_release`). The agent's
    ``pyproject.toml`` is what tells a checkout from a directory of that name.
    """
    for agent_dir in (workspace / CORE_REPO / _NODE_AGENT_DIR, workspace / _NODE_AGENT_DIR):
        if (agent_dir / "pyproject.toml").is_file():
            return agent_dir
    return None


def _find_agent_binary(agent_dir: Path) -> Path | None:
    """Locate a pre-built node agent binary in the core checkout's agent/dist."""
    candidates = [agent_dir / "dist" / "faden-agent", agent_dir / "dist" / "faden-agent.exe"]
    for path in candidates:
        if path.is_file():
            return path
    return None


def provision_local_node_agent(
    *,
    workspace: Path,
    branch: str,
    backend_url: str,
    advertise_host: str,
    enrollment_token: str,
    remote_host: str | None,
    use_sudo: bool,
    method: str = "https",
    github_token: str = "",
    workdir_override: str | None = None,
    ca_file: Path | None = None,
    allow_http: bool = False,
) -> bool:
    """Install the node agent on this or a remote host.

    From a core checkout (the development case) the agent is built from that
    checkout's own source; the checkout is never cloned over, switched or
    pulled. Without one (a release install) the released agent is fetched
    through the running backend's install line, which checks it against the
    SHA-256 this core release pins. *ca_file* is the install's ``tls/ca.crt``
    for a backend on HTTPS: the line fetches from the backend through it, and
    the agent keeps it. *allow_http* (development only) lets the line come
    over plain HTTP from this machine.
    """
    agent_dir = core_agent_dir(workspace)
    branch = branch.strip() or "main"
    backend_url = backend_url.strip() or "http://127.0.0.1:8000"
    advertise_host = advertise_host.strip()
    enrollment_token = enrollment_token.strip()
    unfit = _this_host_token_unfit(enrollment_token, advertise_host, remote=bool(remote_host))
    if unfit:
        error(unfit)
        return False

    if remote_host:
        if agent_dir is None:
            return _provision_remote_release(
                remote_host=remote_host,
                backend_url=backend_url,
                advertise_host=advertise_host,
                enrollment_token=enrollment_token,
                use_sudo=use_sudo,
                ca_file=ca_file,
            )
        return _provision_remote(
            remote_host=remote_host,
            repo_url=core_repo_clone_url(method=method, token=github_token),
            branch=branch,
            backend_url=backend_url,
            advertise_host=advertise_host,
            enrollment_token=enrollment_token,
            use_sudo=use_sudo,
            workdir_override=workdir_override,
        )

    if agent_dir is None:
        return _provision_release(
            backend_url=backend_url,
            advertise_host=advertise_host,
            enrollment_token=enrollment_token,
            use_sudo=use_sudo,
            ca_file=ca_file,
            allow_http=allow_http,
        )

    # Try binary-first: if a pre-built executable exists, skip the venv.
    binary = _find_agent_binary(agent_dir)
    if binary:
        return _provision_local_binary(
            binary=binary,
            agent_dir=agent_dir,
            backend_url=backend_url,
            advertise_host=advertise_host,
            enrollment_token=enrollment_token,
            use_sudo=use_sudo,
        )

    return _provision_local(
        repo_dir=agent_dir,
        backend_url=backend_url,
        advertise_host=advertise_host,
        enrollment_token=enrollment_token,
        use_sudo=use_sudo,
    )


def _provision_release(
    *,
    backend_url: str,
    advertise_host: str,
    enrollment_token: str,
    use_sudo: bool,
    ca_file: Path | None = None,
    allow_http: bool = False,
) -> bool:
    """Install the released agent through the backend's own install line (Linux, or a Mac).

    The line downloads the build this core release pins and refuses it unless
    it hashes to the pinned SHA-256, so what runs here is what was released.
    """
    if platform.system() not in ("Linux", "Darwin"):
        error(
            "No core checkout found, and the released agent runs on Linux or on a Mac. "
            "Install the agent on this machine from the console's install line, "
            "or run from a development workspace."
        )
        return False
    refused = _install_line_refusal(backend_url, allow_http=allow_http)
    if refused:
        error(refused)
        return False
    if platform.system() == "Darwin":
        return _provision_mac_release(
            backend_url=backend_url,
            advertise_host=advertise_host,
            enrollment_token=enrollment_token,
            use_sudo=use_sudo,
            ca_file=ca_file,
        )
    script = _fetch_install_line(backend_url, ca_file)
    if script is None:
        return False
    env = {**os.environ}
    for line in _build_env_lines(backend_url, advertise_host, enrollment_token):
        key, _, value = line.partition("=")
        if key != _TOKEN_VARIABLE:  # the line reads the token from a file
            env[key] = value
    # The line and the token lie in a new folder of this user's own (0700, in the home folder, not a shared
    # /tmp). The token is a file there (0600), not an argument: every account can read a command's arguments.
    with tempfile.TemporaryDirectory(prefix=".faden-agent-", dir=Path.home()) as folder:
        path = Path(folder) / "faden-agent.sh"
        path.write_text(script, encoding="utf-8", newline="\n")
        token_file = ""
        if enrollment_token:
            token_file = str(write_private(Path(folder) / "token", enrollment_token.encode()))
        args = _install_line_args(backend_url, token_file, use_sudo, str(ca_file) if ca_file else None)
        info("Installing the released node agent through the backend's install line.")
        proc = subprocess.run(["sh", str(path), *args], env=env)  # noqa: S603, S607
    if proc.returncode != 0:
        error("Installing the released node agent failed.")
        return False
    success("Released node agent installed.")
    return True


def _provision_mac_release(
    *,
    backend_url: str,
    advertise_host: str,
    enrollment_token: str,
    use_sudo: bool,
    ca_file: Path | None,
) -> bool:
    """The install line on a Mac, where the agent is always a system service and the script demands root."""
    if not apple_silicon():
        error("This is an Intel Mac. The Fadenstack agent needs a Mac with Apple Silicon.")
        return False
    if not use_sudo:
        error("On a Mac the agent is a system service, which needs sudo: leave out --local-node-no-sudo.")
        return False
    ca = str(ca_file) if ca_file else None
    # The arguments carry the backend, and a file the token: neither is set in the environment as well.
    in_args = ("FADEN_NODE_AGENT_BACKEND_URL=", f"{_TOKEN_VARIABLE}=")
    env_lines = _build_env_lines(backend_url, advertise_host, enrollment_token)
    kept = [line for line in env_lines if not line.startswith(in_args)]
    env = {**os.environ, **dict(line.split("=", 1) for line in kept)}
    sudo: list[str] = []
    if os.geteuid() != 0:
        # sudo drops the environment: what the arguments do not carry is set again behind it.
        sudo = ["sudo", "env", *kept] if kept else ["sudo"]
        why = ""
        if not sys.stdin.isatty():
            # Without a terminal sudo cannot ask for the password.
            if _run(["sudo", "-n", "true"], check=False) != 0:
                why = "Installing the agent needs your password, and there is no terminal to ask in."
        else:
            # Asked for on its own, so that a refused password is told from a failed installation.
            info("The agent is a system service on this Mac: sudo asks for your Mac password.")
            if subprocess.run(["sudo", "-v"], check=False).returncode != 0:  # noqa: S607
                why = "sudo did not accept the password, so the agent was not installed."
        if why:
            if offers_models_at_loopback(backend_url, advertise_host):
                # Joined through the console it would be any machine, not the server's own.
                error(f"{why} Run `faden deploy --local-node` again in a terminal.")
                return False
            # Asking to join, not with the token: what is printed here may end up in a log.
            error(f"{why} Run this in a terminal:")
            join = _install_line_args(backend_url, "", True, ca)
            _print_mac_install_command(backend_url, sudo, join, ca_file)
            return False
    script = _fetch_install_line(backend_url, ca_file)
    if script is None:
        return False
    # Root runs this file, after a wait for the password: it lies in a new folder of this user's own (0700, in
    # the home folder, not a shared /tmp), where no other account can put something else in its place. The
    # token is a file there (0600), not an argument: every account can read a command's arguments.
    with tempfile.TemporaryDirectory(prefix=".faden-agent-", dir=Path.home()) as folder:
        path = Path(folder) / "faden-agent.sh"
        path.write_text(script, encoding="utf-8", newline="\n")
        token_file = ""
        if enrollment_token:
            token_file = str(write_private(Path(folder) / "token", enrollment_token.encode()))
        args = _install_line_args(backend_url, token_file, True, ca)
        info(f"Installing the released node agent through the backend's install line ({path}).")
        proc = subprocess.run([*sudo, "sh", str(path), *args], env=env, check=False)  # noqa: S603
    if proc.returncode != 0:
        error("Installing the released node agent failed.")
        return False
    success("Released node agent installed.")
    return True


def _print_mac_install_command(
    backend_url: str, sudo: list[str], args: list[str], ca_file: Path | None,
) -> None:
    """What to run in a terminal instead: fetch the install line into a folder of one's own, then run it."""
    trust = ["--cacert", str(ca_file)] if ca_file else []
    url = f"{backend_url.rstrip('/')}/api/install/faden-agent.sh"
    # As it is: no markup (an IPv6 address has brackets) and no wrapping, so that it can be copied.
    command = (
        'd=$(mktemp -d "$HOME/.faden-agent-XXXXXX") && '
        f'{shlex.join(["curl", "-fsS", *trust])} -o "$d/faden-agent.sh" {shlex.quote(url)} && '
        f'{shlex.join([*sudo, "sh"])} "$d/faden-agent.sh" {shlex.join(args)}; rm -rf "$d"'
    )
    console.print(command, markup=False, highlight=False, soft_wrap=True)
    info("Then approve this Mac in the console, under Machines.")


#: Where the agent finds its enrolment token. The install line takes it from a file (--token-file).
_TOKEN_VARIABLE = "FADEN_NODE_AGENT_ENROLLMENT_TOKEN"  # noqa: S105 - the variable's name, not a token


def _install_line_args(backend_url: str, token_file: str, use_sudo: bool, ca_file: str | None) -> list[str]:
    """The install line's options: with *token_file* it enrols with the token there, else it asks to join.

    The token itself is never an argument: every account on the machine can read a command's arguments.
    """
    args = ["--token-file", token_file, "--backend", backend_url] if token_file else ["--join", backend_url]
    if ca_file:
        args += ["--ca-file", ca_file]
    return args if use_sudo else [*args, "--user"]


def _install_line_refusal(backend_url: str, *, remote: bool = False, allow_http: bool = False) -> str | None:
    """Why the install line is not taken from *backend_url*, or None.

    The line runs with root rights (it calls sudo), so it comes over HTTPS (ASVS 5.0 V12.3.1). Plain HTTP
    only with *allow_http*, for development, and only from this machine (``localhost`` or a loopback
    address): any account here that answers on that port while the console is down could hand over its own
    line. On a *remote* host, never: there those addresses name that host, not this one's console.
    """
    scheme = urlparse(backend_url).scheme
    if scheme == "https":
        return None
    if scheme == "http" and allow_http and not remote and is_this_machine_url(backend_url):
        return None
    if remote:
        why = "on the remote host, so it is taken from an https:// address only"
    else:
        why = (
            "so it comes over HTTPS. For development only, --local-node-allow-http takes it over plain HTTP "
            "from this machine (localhost)"
        )
    return (
        f"{backend_url} is not an HTTPS address. The install line runs with root rights {why}. Give an "
        "https:// address with --local-node-backend-url, or turn HTTPS on first (faden tls generate)."
    )


def _fetch_install_line(backend_url: str, ca_file: Path | None) -> str | None:
    """The backend's install line, from a server whose certificate was checked, without a redirect.

    The line runs with root rights. Its server's certificate is checked against the system's authorities and
    *ca_file*, the install's own ``tls/ca.crt``, with the name checked (ASVS 5.0 V12.3.2), as the line's own
    curl checks it. A redirect is refused: it could lead to another server, or to plain HTTP.
    """
    url = f"{backend_url.rstrip('/')}/api/install/faden-agent.sh"
    try:
        resp = httpx.get(url, timeout=30, verify=trust_for(ca_file), follow_redirects=False)
        resp.raise_for_status()
    except (httpx.HTTPError, OSError) as exc:
        error(f"Could not fetch the install line from {url}: {exc}")
        if "CERTIFICATE_VERIFY_FAILED" in str(exc):
            checked = f"{ca_file} and the system's authorities" if ca_file else "the system's authorities"
            info(
                f"Its certificate is checked against {checked}, for the name in the address. If the "
                "certificate names another, give that name with --local-node-backend-url."
            )
        return None
    return resp.text


def _provision_remote_release(
    *,
    remote_host: str,
    backend_url: str,
    advertise_host: str,
    enrollment_token: str,
    use_sudo: bool,
    ca_file: Path | None = None,
) -> bool:
    """Run the backend's install line on *remote_host*, which checks the pinned SHA-256.

    With *ca_file* the install's authority goes along in the script itself: the
    remote host fetches the line through it, and the agent keeps it.
    """
    refused = _install_line_refusal(backend_url, remote=True)
    if refused:
        error(refused)
        return False
    if not enrollment_token.isprintable():
        error("The enrolment token holds a character that does not fit on one line.")
        return False
    ssh = shutil.which("ssh")
    if not ssh:
        error("ssh is not installed or not on PATH.")
        return False
    q = shlex.quote
    env = " ".join(
        f"{q(key)}={q(value)}"
        for key, _, value in (line.partition("=") for line in _build_env_lines(backend_url, advertise_host, enrollment_token))
        if key != _TOKEN_VARIABLE
    )
    ca_pem = ca_file.read_text(encoding="ascii").strip() if ca_file else ""
    # The token goes to the remote host on ssh's input, into a file the script makes there (mktemp: 0600).
    token_file = '"$TOKF"' if enrollment_token else ""
    options = _install_line_args(backend_url, token_file, use_sudo, None)
    args = " ".join(a if a == token_file else q(a) for a in options)
    line_url = q(backend_url.rstrip("/") + "/api/install/faden-agent.sh")
    files = ['"$TMP"']
    setup = ""
    if ca_pem:
        files.append('"$CA"')
        cleanup = " ".join(files)
        setup += f"""CA=$(mktemp)
trap 'rm -f {cleanup}' EXIT
cat > "$CA" <<'FADEN_CA'
{ca_pem}
FADEN_CA
"""
        args += ' --ca-file "$CA"'
    if enrollment_token:
        files.append('"$TOKF"')
        cleanup = " ".join(files)
        setup += f"""TOKF=$(mktemp)
trap 'rm -f {cleanup}' EXIT
cat > "$TOKF" <<'FADEN_TOKEN'
{enrollment_token}
FADEN_TOKEN
"""
    trust = '--cacert "$CA" ' if ca_pem else ""
    # No redirect is followed (--max-redirs 0): it could lead to another server, or to plain HTTP.
    script = f"""set -eu
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
{setup}curl -fsSL --max-redirs 0 {trust}-o "$TMP" {line_url}
env {env} sh "$TMP" {args}
"""
    info(f"Installing the released node agent on remote host '{remote_host}'")
    proc = subprocess.run([ssh, remote_host, "bash -s"], input=script, text=True, capture_output=True)  # noqa: S603
    if proc.returncode != 0:
        error("Remote node-agent provisioning failed.")
        detail = (proc.stderr or proc.stdout or "").strip()
        if detail:
            error(detail)
        return False
    success(f"Remote node agent installed on {remote_host}.")
    return True


def _provision_local(
    *,
    repo_dir: Path,
    backend_url: str,
    advertise_host: str,
    enrollment_token: str,
    use_sudo: bool,
) -> bool:
    """Run the agent from the core checkout's own ``agent/`` (no clone, no pull)."""
    info(f"Provisioning local node agent from {repo_dir}")
    if not _install_agent_dependencies(repo_dir):
        return False

    env_lines = _build_env_lines(backend_url, advertise_host, enrollment_token)

    if platform.system() != "Linux":
        return _start_agent_foreground(repo_dir, env_lines)

    if not use_sudo:
        info("No sudo — starting node agent as user background process.")
        return _start_agent_foreground(repo_dir, env_lines)

    service_file = repo_dir / "deploy" / "systemd" / "faden-agent.service"
    if not service_file.exists():
        error(f"Systemd service file missing: {service_file}")
        return False

    # Pre-check: verify sudo access before attempting systemd install.
    if _run(["sudo", "-n", "true"], check=False) != 0:
        warning("sudo not available — falling back to user background process.")
        return _start_agent_foreground(repo_dir, env_lines)

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
        handle.write("\n".join(env_lines))
        handle.write("\n")
        temp_env = Path(handle.name)

    try:
        if _run(["sudo", "install", "-m", "0644", str(service_file), "/etc/systemd/system/faden-agent.service"]) != 0:
            return False
        if _run(["sudo", "install", "-m", "0600", str(temp_env), "/etc/faden-agent.env"]) != 0:
            return False
        if _run(["sudo", "systemctl", "daemon-reload"]) != 0:
            return False
        if _run(["sudo", "systemctl", "enable", "--now", "faden-agent"]) != 0:
            return False
    finally:
        try:
            temp_env.unlink(missing_ok=True)
        except Exception:
            pass

    success("Local node agent installed and started via systemd.")
    return True


def _provision_local_binary(
    *,
    binary: Path,
    agent_dir: Path,
    backend_url: str,
    advertise_host: str,
    enrollment_token: str,
    use_sudo: bool,
) -> bool:
    """Install a pre-built node agent binary (no Python/venv required)."""
    info(f"Found pre-built binary: {binary}")
    env_lines = _build_env_lines(backend_url, advertise_host, enrollment_token)

    is_linux = platform.system() == "Linux"
    install_path = Path("/usr/local/bin/faden-agent") if is_linux else binary

    if is_linux and use_sudo:
        # Install binary to /usr/local/bin
        if _run(["sudo", "-n", "true"], check=False) != 0:
            warning("sudo not available — running binary in foreground.")
            return _start_binary_foreground(binary, env_lines)

        if _run(["sudo", "install", "-m", "0755", str(binary), str(install_path)]) != 0:
            return False
        info(f"Installed binary to {install_path}")

        # Write env file
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            handle.write("\n".join(env_lines) + "\n")
            temp_env = Path(handle.name)

        # Install systemd service (use the template from workspace if available)
        service_src = agent_dir / "deploy" / "systemd" / "faden-agent.service"
        if not service_src.exists():
            # Write a minimal service file inline
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".service") as sf:
                sf.write(
                    "[Unit]\n"
                    "Description=fadenstack node agent\n"
                    "After=network-online.target docker.service\n"
                    "Wants=network-online.target\n"
                    # A start that can never succeed must stop retrying and say so.
                    # The agent handles a backend outage itself -- it reconnects with backoff
                    # and never exits for that -- so a failed *start* means something
                    # structural, most often a second agent already holding the state lock.
                    # Without a limit systemd retries every 5s forever while reporting
                    # "activating (auto-restart)", which reads like a slow boot rather than
                    # a wedged service: observed on the DGX head at restart counter 9259,
                    # roughly fifteen hours of looping that nothing surfaced.
                    "StartLimitIntervalSec=300\n"
                    "StartLimitBurst=10\n\n"
                    "[Service]\n"
                    "Type=simple\n"
                    "EnvironmentFile=-/etc/faden-agent.env\n"
                    f"ExecStart={install_path}\n"
                    "Restart=always\n"
                    "RestartSec=5\n\n"
                    "[Install]\n"
                    "WantedBy=multi-user.target\n"
                )
                service_src = Path(sf.name)

        try:
            if _run(["sudo", "install", "-m", "0644", str(service_src), "/etc/systemd/system/faden-agent.service"]) != 0:
                return False
            if _run(["sudo", "install", "-m", "0600", str(temp_env), "/etc/faden-agent.env"]) != 0:
                return False
            if _run(["sudo", "systemctl", "daemon-reload"]) != 0:
                return False
            if _run(["sudo", "systemctl", "enable", "--now", "faden-agent"]) != 0:
                return False
        finally:
            try:
                temp_env.unlink(missing_ok=True)
            except Exception:
                pass

        success("Node agent binary installed and started via systemd.")
        return True

    return _start_binary_foreground(binary, env_lines)


def _start_binary_foreground(binary: Path, env_lines: list[str]) -> bool:
    """Start a pre-built binary as a detached background process."""
    proc_env = {**os.environ}
    for line in env_lines:
        if "=" in line:
            k, v = line.split("=", 1)
            proc_env[k] = v

    if platform.system() == "Windows":
        creationflags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(  # noqa: S603
            [str(binary)],
            env=proc_env,
            creationflags=creationflags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        proc = subprocess.Popen(  # noqa: S603
            [str(binary)],
            env=proc_env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    success(f"Node agent binary started (PID {proc.pid}).")
    return True


def _start_agent_foreground(repo_dir: Path, env_lines: list[str]) -> bool:
    """Write a .env file and start the node agent as a background process (non-Linux)."""
    # Write env file
    env_file = repo_dir / ".env"
    # Owner-only: it carries the enrollment token.
    write_private(env_file, ("\n".join(env_lines) + "\n").encode("utf-8"))
    info(f"Wrote agent env to {env_file}")

    # Resolve the Python interpreter from the uv venv
    if platform.system() == "Windows":
        venv_python = repo_dir / ".venv" / "Scripts" / "python.exe"
    else:
        venv_python = repo_dir / ".venv" / "bin" / "python"

    if not venv_python.exists():
        # Fallback to system python
        python = shutil.which("python3") or shutil.which("python")
        if not python:
            error("Cannot locate Python to start node agent.")
            return False
        venv_python = Path(python)

    # Build environment with the agent env vars
    proc_env = {**os.environ}
    for line in env_lines:
        if "=" in line:
            k, v = line.split("=", 1)
            proc_env[k] = v

    # When running as a non-root user, override the default state path
    # (/var/lib/...) to a writable location inside the repo dir.
    if "FADEN_NODE_AGENT_STATE_PATH" not in proc_env:
        state_dir = repo_dir / ".agent-state"
        state_dir.mkdir(parents=True, exist_ok=True)
        proc_env["FADEN_NODE_AGENT_STATE_PATH"] = str(state_dir / "state.json")

    # Launch as detached background process
    cmd = [str(venv_python), "-m", "faden_agent"]
    if platform.system() == "Windows":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        creationflags = 0x00000008 | 0x00000200
        proc = subprocess.Popen(  # noqa: S603
            cmd,
            cwd=str(repo_dir),
            env=proc_env,
            creationflags=creationflags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        proc = subprocess.Popen(  # noqa: S603
            cmd,
            cwd=str(repo_dir),
            env=proc_env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    success(f"Node agent started (PID {proc.pid}).")
    return True


def _provision_remote(
    *,
    remote_host: str,
    repo_url: str,
    branch: str,
    backend_url: str,
    advertise_host: str,
    enrollment_token: str,
    use_sudo: bool,
    workdir_override: str | None,
) -> bool:
    ssh = shutil.which("ssh")
    if not ssh:
        error("ssh is not installed or not on PATH.")
        return False

    workdir = (workdir_override or "").strip() or "/opt/faden_agent"
    script = _build_remote_script(
        repo_url=repo_url,
        branch=branch,
        workdir=workdir,
        backend_url=backend_url,
        advertise_host=advertise_host,
        enrollment_token=enrollment_token,
        use_sudo=use_sudo,
    )
    info(f"Provisioning node agent on remote host '{remote_host}'")
    proc = subprocess.run(  # noqa: S603
        [ssh, remote_host, "bash -s"],
        input=script,
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        error("Remote node-agent provisioning failed.")
        if detail:
            error(detail)
        if use_sudo:
            warning(
                "Remote install used sudo. Ensure remote user has passwordless sudo for "
                "install/systemctl, or rerun with --local-node-no-sudo and a writable --local-node-workdir."
            )
        return False

    if proc.stdout.strip():
        info(proc.stdout.strip())
    success(f"Remote node agent provisioned on {remote_host}.")
    return True


def _build_remote_script(
    *,
    repo_url: str,
    branch: str,
    workdir: str,
    backend_url: str,
    advertise_host: str,
    enrollment_token: str,
    use_sudo: bool,
) -> str:
    q = shlex.quote
    use_sudo_int = "1" if use_sudo else "0"
    return f"""set -euo pipefail
REPO_URL={q(repo_url)}
BRANCH={q(branch)}
WORKDIR={q(workdir)}
BACKEND_URL={q(backend_url)}
ADVERTISE_HOST={q(advertise_host)}
ENROLLMENT_TOKEN={q(enrollment_token)}
USE_SUDO={use_sudo_int}

mkdir -p "$(dirname "$WORKDIR")"
if [ -d "$WORKDIR/.git" ]; then
  git -C "$WORKDIR" fetch --all --prune
elif [ -d "$WORKDIR" ] && [ -n "$(ls -A "$WORKDIR" 2>/dev/null)" ]; then
  # Directory exists but is not a git repo (e.g. rsynced without .git/).
  # Skip clone — use the existing source tree as-is.
  echo "Directory $WORKDIR exists without .git — using existing source."
else
  git clone "$REPO_URL" "$WORKDIR"
fi

if [ -d "$WORKDIR/.git" ] && [ -n "$BRANCH" ]; then
  git -C "$WORKDIR" checkout "$BRANCH" || git -C "$WORKDIR" checkout -b "$BRANCH" "origin/$BRANCH" || true
  git -C "$WORKDIR" pull --ff-only origin "$BRANCH" || true
fi

if command -v uv >/dev/null 2>&1; then
  (cd "$WORKDIR/agent" && uv sync)
else
  python3 -m pip install --user -e "$WORKDIR/agent"
fi

if [ "$USE_SUDO" != "1" ]; then
  echo "Skipping systemd install (--local-node-no-sudo)."
  exit 0
fi

if ! command -v systemctl >/dev/null 2>&1; then
  echo "systemctl not available on remote host; skipping service install."
  exit 0
fi

SUDO_BIN="sudo"
if [ "$(id -u)" -eq 0 ]; then
  SUDO_BIN=""
fi

if [ -n "$SUDO_BIN" ]; then
  $SUDO_BIN -n true >/dev/null 2>&1 || {{
    echo "sudo permission check failed (passwordless sudo required for non-interactive install)."
    exit 2
  }}
fi

# Render the systemd service template by replacing @@PLACEHOLDER@@ values
SVC_USER="$(id -un)"
SVC_GROUP="$(id -gn)"
HOME_DIR="$(eval echo ~"$SVC_USER")"
STATE_DIR="$HOME_DIR/.local/share/faden-agent"
[ "$(id -u)" -eq 0 ] && STATE_DIR="/var/lib/faden-agent"
CONFIG_DIR="$HOME_DIR/.config/faden-agent"
# The model store is the agent's to choose and to make (faden_agent.model_store):
# made here with sudo, the folders above it in the user's home would be root's.
PROTECT_HOME="yes"
RW_PATHS="$STATE_DIR"
case "$STATE_DIR" in "$HOME_DIR"*) PROTECT_HOME="read-only"; RW_PATHS="$RW_PATHS $CONFIG_DIR" ;; esac
USER_ENV_FILE="$CONFIG_DIR/agent.env"

# Find the agent binary for ExecStart
AGENT_BIN=""
if [ -x "$WORKDIR/agent/.venv/bin/faden-agent" ]; then
  AGENT_BIN="$WORKDIR/agent/.venv/bin/faden-agent"
elif command -v faden-agent >/dev/null 2>&1; then
  AGENT_BIN="$(command -v faden-agent)"
else
  AGENT_BIN="/usr/local/bin/faden-agent"
fi

TMP_SVC="$(mktemp)"
sed -e "s|@@USER@@|$SVC_USER|g" \
    -e "s|@@GROUP@@|$SVC_GROUP|g" \
    -e "s|@@PROTECT_HOME@@|$PROTECT_HOME|g" \
    -e "s|@@READ_WRITE_PATHS@@|$RW_PATHS|g" \
    -e "s|@@USER_ENV_FILE@@|$USER_ENV_FILE|g" \
    -e "s|^ExecStart=.*|ExecStart=$AGENT_BIN run|" \
    "$WORKDIR/agent/deploy/systemd/faden-agent.service" > "$TMP_SVC"

if [ -n "$SUDO_BIN" ]; then
  $SUDO_BIN install -m 0644 "$TMP_SVC" /etc/systemd/system/faden-agent.service
else
  install -m 0644 "$TMP_SVC" /etc/systemd/system/faden-agent.service
fi
rm -f "$TMP_SVC"

# Ensure the state directory exists with correct ownership
if [ -n "$SUDO_BIN" ]; then
  $SUDO_BIN mkdir -p "$STATE_DIR" || true
  $SUDO_BIN chown "$SVC_USER:$SVC_GROUP" "$STATE_DIR" || true
else
  mkdir -p "$STATE_DIR" || true
fi

# No Loki address: the agent asks the backend where its logs go and pushes them through it.

TMP_ENV="$(mktemp)"
{{
  printf "FADEN_NODE_AGENT_BACKEND_URL=%s\\n" "$BACKEND_URL"
  if [ -n "$ADVERTISE_HOST" ]; then
    printf "FADEN_NODE_AGENT_ADVERTISE_HOST=%s\\n" "$ADVERTISE_HOST"
  fi
  if [ -n "$ENROLLMENT_TOKEN" ]; then
    printf "FADEN_NODE_AGENT_ENROLLMENT_TOKEN=%s\\n" "$ENROLLMENT_TOKEN"
  fi
}} >"$TMP_ENV"

if [ -n "$SUDO_BIN" ]; then
  $SUDO_BIN install -m 0600 "$TMP_ENV" /etc/faden-agent.env
  $SUDO_BIN systemctl daemon-reload
  $SUDO_BIN systemctl enable --now faden-agent
else
  install -m 0600 "$TMP_ENV" /etc/faden-agent.env
  systemctl daemon-reload
  systemctl enable --now faden-agent
fi
rm -f "$TMP_ENV"

echo "Node agent service installed and started."
"""


def _install_agent_dependencies(repo_dir: Path) -> bool:
    uv = shutil.which("uv")
    if uv:
        if _run([uv, "sync"], cwd=repo_dir) == 0:
            success("Node agent dependencies installed via uv.")
            return True
        return False

    python = shutil.which("python3") or shutil.which("python")
    if not python:
        error("Neither uv nor python is available for node agent install.")
        return False
    if _run([python, "-m", "pip", "install", "-e", "."], cwd=repo_dir) != 0:
        return False
    success("Node agent installed via pip editable mode.")
    return True


def _run(cmd: list[str], *, cwd: Path | None = None, check: bool = True) -> int:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    proc = subprocess.run(  # noqa: S603
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        env=env,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        error(f"Command failed: {' '.join(cmd)}")
        if detail:
            error(detail)
    return proc.returncode


def _has_uncommitted_changes(repo_dir: Path) -> bool:
    """Return True if *repo_dir* is a git repo with uncommitted changes."""
    git = shutil.which("git")
    if not git or not (repo_dir / ".git").exists():
        # Not a git repo — be safe and assume there are changes.
        return True
    proc = subprocess.run(  # noqa: S603
        [git, "status", "--porcelain"],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
    )
    return bool(proc.stdout.strip())
