"""The install's front door: its ports, and whether it answers over HTTPS.

nginx serves HTTPS whenever ``<install>/tls`` holds ``edge.crt`` and
``edge.key``, and sends plain HTTP there (shared/nginx/select-config.sh).
Everything the CLI does against the console after ``docker compose up`` --
the health gate, the first-admin bootstrap, a login for an enrollment token
-- has to follow, or it talks to a redirect.

The two host ports nginx is published on are ``FADEN_HTTP_PORT`` and
``FADEN_HTTPS_PORT`` in the install's ``.env``; docker-compose.yaml
publishes both, the HTTPS one even while nothing listens on it.
"""

from __future__ import annotations

import contextlib
import ipaddress
import ssl
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

HTTP_PORT_KEY = "FADEN_HTTP_PORT"
HTTPS_PORT_KEY = "FADEN_HTTPS_PORT"
DEFAULT_HTTP_PORT = 80
DEFAULT_HTTPS_PORT = 443


def edge_material_present(install_dir: Path) -> bool:
    """Whether the install holds the certificate and key nginx serves HTTPS with."""
    tls = Path(install_dir) / "tls"
    return (tls / "edge.crt").is_file() and (tls / "edge.key").is_file()


def _port(env: Mapping[str, str], key: str, default: int) -> int:
    raw = (env.get(key) or "").strip().strip('"').strip("'")
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def ports(env: Mapping[str, str]) -> tuple[int, int]:
    """``(http, https)``: the host ports nginx is published on, from the install's ``.env``."""
    return _port(env, HTTP_PORT_KEY, DEFAULT_HTTP_PORT), _port(env, HTTPS_PORT_KEY, DEFAULT_HTTPS_PORT)


def check_ports(http: int, https: int) -> str | None:
    """Why this pair of ports cannot be used, or ``None`` when it can."""
    for label, value in (("HTTP", http), ("HTTPS", https)):
        if not 1 <= value <= 65535:  # noqa: PLR2004
            return f"The {label} port must be between 1 and 65535, not {value}."
    if http == https:
        return f"HTTP and HTTPS cannot share port {http}."
    return None


def url_for(host: str, *, https: bool, env: Mapping[str, str]) -> str:
    """``http[s]://host[:port]`` for *host*, leaving out the scheme's default port."""
    http_port, https_port = ports(env)
    scheme, port, default = ("https", https_port, 443) if https else ("http", http_port, 80)
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"  # an IPv6 address
    return f"{scheme}://{host}" if port == default else f"{scheme}://{host}:{port}"


def console_url(install_dir: Path, env: Mapping[str, str]) -> str:
    """``https://localhost[:port]`` with edge material in place, else ``http://localhost[:port]``.

    *env* is the install's ``.env``; the ports follow ``FADEN_HTTPS_PORT``
    and ``FADEN_HTTP_PORT`` the way docker-compose.yaml publishes them.
    """
    return url_for("localhost", https=edge_material_present(install_dir), env=env)


def _is_this_machine(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_this_machine_url(url: str) -> bool:
    """Whether *url* names this machine only: ``localhost`` or a loopback address."""
    return _is_this_machine(urlsplit(url).hostname or "")


def trust_for(ca_file: Path | None) -> ssl.SSLContext:
    """The system's certificate authorities plus *ca_file* (an install's ``tls/ca.crt``), the name checked.

    A *ca_file* that is missing or cannot be read adds nothing; the check stays on. ASVS 5.0 V12.3.2.
    """
    context = ssl.create_default_context()
    if ca_file is not None:
        with contextlib.suppress(OSError):  # ssl.SSLError is an OSError too
            context.load_verify_locations(cafile=str(ca_file))
    return context


def _first_pem(cert_file: Path) -> str | None:
    """The first certificate of a PEM file, as PEM; None without one."""
    try:
        text = Path(cert_file).read_text(encoding="ascii")
    except (OSError, UnicodeDecodeError):
        return None
    begin, end_mark = text.find("-----BEGIN CERTIFICATE-----"), "-----END CERTIFICATE-----"
    end = text.find(end_mark, begin)
    if begin < 0 or end < 0:
        return None
    return text[begin : end + len(end_mark)]


def first_certificate(cert_file: Path) -> bytes | None:
    """The first certificate of a PEM file (DER); None without one."""
    pem = _first_pem(cert_file)
    try:
        return ssl.PEM_cert_to_DER_cert(pem) if pem else None
    except ValueError:
        return None


#: The proxy's container (shared/docker-compose.yaml, container_name of the nginx service).
PROXY_CONTAINER = "faden-nginx"


def served_certificate(url: str, *, timeout: float = 5) -> bytes | None:
    """The certificate the server at *url* presents (DER), unchecked; None when nothing answers with TLS.

    It is only compared with a file of the install, and nothing is sent over the connection.
    """
    parts = urlsplit(url)
    try:
        pem = ssl.get_server_certificate((parts.hostname or "localhost", parts.port or 443), timeout=timeout)
        return ssl.PEM_cert_to_DER_cert(pem)
    except (OSError, ValueError):  # ssl.SSLError is an OSError
        return None


def _served_certificate_only(cert_file: Path) -> ssl.SSLContext | None:
    """Trust in the first certificate of *cert_file* and in nothing else; None without one.

    Its name is not checked: a server that does not hold the certificate's key cannot present it.
    """
    pem = _first_pem(cert_file)
    if pem is None:
        return None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # certificates required
    context.check_hostname = False
    try:
        context.load_verify_locations(cadata=pem)
    except ssl.SSLError:
        return None
    # The certificate itself is the trust anchor, not an authority above it.
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


def verify_for(url: str, install_dir: Path | None = None) -> bool | ssl.SSLContext:
    """How the CLI checks the certificate of the console at *url*: never switched off. ASVS 5.0 V12.3.2.

    A password, the bootstrap token or an API token may be about to go to it. Plain HTTP has no certificate
    (``True`` changes nothing). HTTPS to this machine, with *install_dir*'s served certificate at hand
    (``tls/edge.crt``): that very certificate and no other, whatever name it carries, since an operator's
    own certificate is seldom issued for ``localhost``. Any other HTTPS: the system's authorities plus
    *install_dir*'s ``tls/ca.crt``, with the name checked.
    """
    parts = urlsplit(url)
    if parts.scheme != "https":
        return True
    tls = Path(install_dir) / "tls" if install_dir is not None else None
    if tls is not None and _is_this_machine(parts.hostname or ""):
        served = _served_certificate_only(tls / "edge.crt")
        if served is not None:
            return served
    return trust_for(tls / "ca.crt" if tls is not None else None)
