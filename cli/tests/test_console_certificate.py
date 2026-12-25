"""How the CLI checks the console's certificate before a password or token goes to it (ASVS 5.0 V12.3.2).

The check is never switched off. On this machine it trusts the very certificate the install serves
(``tls/edge.crt``), whatever name it carries; elsewhere the system's authorities plus the install's
``tls/ca.crt``, with the name checked.
"""

from __future__ import annotations

import http.server
import shutil
import ssl
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from faden_cli.commands import deploy
from faden_cli.core import bootstrap, edge, local_node, tls

Serve = Callable[[Path, Path], str]
Pair = tuple[x509.Certificate, ec.EllipticCurvePrivateKey]
OK = httpx.codes.OK


@pytest.fixture()
def serve() -> Iterator[Serve]:
    """Start a console on 127.0.0.1 that presents *cert* (with its *key*); returns its localhost URL."""
    servers: list[http.server.ThreadingHTTPServer] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self) -> None:  # an enrolment token, as the console makes one
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"token": "enrol-1"}')

        def log_message(self, *_args: Any) -> None:
            pass

    def start(cert: Path, key: Path) -> str:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"https://localhost:{server.server_address[1]}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _made_here(folder: Path) -> Path:
    folder.mkdir()
    tls.generate(folder)
    return folder


def _served(install: Path) -> tuple[Path, Path]:
    return install / tls.TLS_DIR / tls.CERT_FILE, install / tls.TLS_DIR / tls.KEY_FILE


def _get(url: str, install: Path | None) -> int:
    return httpx.get(f"{url}/api/health", timeout=5, verify=edge.verify_for(url, install)).status_code


def _cert(names: list[str], issuer: Pair | None = None, *, ca: bool = False) -> Pair:
    """A certificate as an operator's issuer writes it (key identifiers too); self-signed without *issuer*."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])])
    signer_cert, signer_key = issuer if issuer else (None, key)
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(signer_cert.subject if signer_cert else subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(signer_key.public_key()), critical=False,
        )
    )
    if ca:
        builder = builder.add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
    else:
        sans = x509.SubjectAlternativeName([x509.DNSName(n) for n in names])
        builder = builder.add_extension(sans, critical=False)
    return builder.sign(signer_key, hashes.SHA256()), key


def _write(
    folder: Path, name: str, certs: list[x509.Certificate], key: ec.EllipticCurvePrivateKey,
) -> tuple[Path, Path]:
    cert_path, key_path = folder / f"{name}.crt", folder / f"{name}.key"
    cert_path.write_bytes(b"".join(c.public_bytes(serialization.Encoding.PEM) for c in certs))
    pkcs8, plain = serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, pkcs8, plain))
    return cert_path, key_path


# ── what verify_for gives ────────────────────────────────────────────────


def test_plain_http_has_nothing_to_check() -> None:
    assert edge.verify_for("http://localhost") is True
    assert edge.verify_for("http://console.example.org:8080") is True


@pytest.mark.parametrize("url", ["https://localhost:8443", "https://127.0.0.1", "https://[::1]", "https://a.b"])
def test_the_check_is_never_switched_off(url: str, tmp_path: Path) -> None:
    for install in (None, tmp_path):  # no install, or one without a served certificate
        context = edge.verify_for(url, install)
        assert isinstance(context, ssl.SSLContext)
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname


def test_another_host_is_checked_against_the_installs_authority_by_name(tmp_path: Path) -> None:
    install = _made_here(tmp_path / "install")
    context = edge.verify_for("https://console.example.org", install)
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname
    authority = x509.load_pem_x509_certificate((install / tls.TLS_DIR / tls.CA_PUBLIC_FILE).read_bytes())
    # OpenSSL writes the serial in whole bytes (a leading 0 for an odd count of hex digits): compare numbers.
    held = [int(c["serialNumber"], 16) for c in context.get_ca_certs()]
    assert authority.serial_number in held


# ── against a console that answers ──────────────────────────────────────


def test_this_machine_trusts_the_certificate_the_install_serves(serve: Serve, tmp_path: Path) -> None:
    install = _made_here(tmp_path / "install")
    url = serve(*_served(install))
    assert _get(url, install) == OK
    assert _get(url.replace("localhost", "127.0.0.1"), install) == OK
    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        _get(url, None)  # not a public certificate


def test_an_operators_certificate_for_another_name_is_trusted_here(serve: Serve, tmp_path: Path) -> None:
    """``--tls own``: issued for the name people use, seldom for localhost. A name check refuses it here."""
    install = tmp_path / "install"
    install.mkdir()
    own, own_key = _cert(["ai.example.internal"])
    tls.use_own(install, *_write(tmp_path, "own", [own], own_key))
    url = serve(*_served(install))
    assert _get(url, install) == OK
    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        httpx.get(url, timeout=5, verify=edge.trust_for(install / tls.TLS_DIR / tls.CA_PUBLIC_FILE))


def test_another_certificate_is_refused_here_even_from_the_installs_authority(
    serve: Serve, tmp_path: Path,
) -> None:
    """Someone else answering on the console's port holds no key to the certificate the install serves."""
    install = _made_here(tmp_path / "install")
    before = tmp_path / "before"
    before.mkdir()
    old_cert, old_key = (Path(shutil.copy(p, before)) for p in _served(install))
    tls.generate(install)  # a new certificate from the same authority
    other = _made_here(tmp_path / "other")
    for url in (serve(old_cert, old_key), serve(*_served(other))):
        with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            _get(url, install)


def test_only_the_first_certificate_of_the_served_file_is_trusted(serve: Serve, tmp_path: Path) -> None:
    """A chain after it must not let in every certificate its issuer signed."""
    issuer = _cert(["Operator Intermediate"], ca=True)
    leaf, leaf_key = _cert(["ai.example.internal"], issuer)
    stranger, stranger_key = _cert(["ai.example.internal"], issuer)
    install = tmp_path / "install"
    (install / tls.TLS_DIR).mkdir(parents=True)
    _write(install / tls.TLS_DIR, "edge", [leaf, issuer[0]], leaf_key)
    assert _get(serve(*_write(tmp_path, "leaf", [leaf, issuer[0]], leaf_key)), install) == OK
    with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
        _get(serve(*_write(tmp_path, "stranger", [stranger, issuer[0]], stranger_key)), install)


def test_the_enrolment_token_is_made_against_the_installs_certificate(serve: Serve, tmp_path: Path) -> None:
    """The default install: HTTPS, a certificate made here. Without a token the machine waits for approval."""
    install = _made_here(tmp_path / "install")
    url = serve(*_served(install))
    assert local_node.create_enrollment_token(url, "api", install_dir=install) == "enrol-1"
    assert local_node.create_enrollment_token(url, "api") is None  # not a public certificate


def test_the_health_gate_checks_against_the_install(serve: Serve, tmp_path: Path) -> None:
    install = _made_here(tmp_path / "install")
    url = serve(*_served(install))
    assert bootstrap.wait_for_backend(url, timeout=5, install_dir=install)
    assert not bootstrap.wait_for_backend(url, timeout=1)


def test_a_refused_certificate_is_named_when_the_health_gate_gives_up(
    serve: Serve, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """Not just "not healthy": an expired certificate, or another one, would leave the operator guessing."""
    url = serve(*_served(_made_here(tmp_path / "other")))
    assert not bootstrap.wait_for_backend(url, timeout=1, install_dir=_made_here(tmp_path / "install"))
    out = " ".join(capsys.readouterr().out.split())
    assert "certificate did not pass the check" in out
    assert "faden tls status" in out


def test_a_certificate_the_proxy_has_not_loaded_yet_names_the_reload(
    serve: Serve, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """A renewal (or faden tls --no-restart) wrote tls/edge.crt; the proxy still presents the one before."""
    install = _made_here(tmp_path / "install")
    url = serve(*_served(_made_here(tmp_path / "before")))  # what the proxy loaded
    assert not bootstrap.wait_for_backend(url, timeout=1, install_dir=install)
    out = " ".join(capsys.readouterr().out.split())
    assert "The proxy presents another certificate than tls/edge.crt." in out
    assert "reload the proxy: docker exec faden-nginx nginx -s reload." in out
    assert "faden tls status" in out


def test_a_certificate_the_proxy_serves_but_the_check_refuses_names_no_reload(
    serve: Serve, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The proxy presents tls/edge.crt and the check refuses it anyway (it ran out): no reload helps."""
    install = _made_here(tmp_path / "install")
    url = serve(*_served(install))
    monkeypatch.setattr(edge, "verify_for", lambda *_a, **_k: ssl.create_default_context())
    monkeypatch.setattr(bootstrap, "verify_for", lambda *_a, **_k: ssl.create_default_context())
    assert not bootstrap.wait_for_backend(url, timeout=1, install_dir=install)
    out = " ".join(capsys.readouterr().out.split())
    assert "certificate did not pass the check" in out
    assert "reload the proxy" not in out


# ── every caller names its install ──────────────────────────────────────


class _Answer:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status_code, self._body, self.text = status, body, ""

    def json(self) -> dict[str, Any]:
        return self._body


@pytest.fixture()
def checked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Path | None]]:
    """The (URL, install) pairs verify_for is asked about, in each module that calls it."""
    seen: list[tuple[str, Path | None]] = []

    def record(url: str, install_dir: Path | None = None) -> bool:
        seen.append((url, install_dir))
        return True

    for module in (bootstrap, deploy, local_node):
        monkeypatch.setattr(module, "verify_for", record, raising=False)
    monkeypatch.setattr("faden_cli.core.edge.verify_for", record)
    return seen


def test_the_first_administrator_is_made_against_the_install(
    checked: list[tuple[str, Path | None]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(httpx, "get", lambda *_a, **_k: _Answer(200, {"needs_bootstrap": True}))
    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: _Answer(201, {"email": "a@x", "password": "p"}))
    monkeypatch.setattr(bootstrap, "display_credentials", lambda _c: None)
    monkeypatch.setattr(bootstrap, "save_credentials_file", lambda _c, _d: None)
    bootstrap.bootstrap_interactive("https://localhost", tmp_path, auto_confirm=True)
    assert checked == [("https://localhost", tmp_path)] * 2


def test_sign_ins_and_tokens_are_checked_against_the_install(
    checked: list[tuple[str, Path | None]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    (tmp_path / ".bootstrap-credentials").write_text("ADMIN_EMAIL=a@x\nADMIN_PASSWORD=p\n", encoding="utf-8")
    # One httpx module for all three callers: one answer that suits each.
    monkeypatch.setattr(httpx, "post", lambda *_a, **_k: _Answer(200, {"access_token": "t", "token": "e"}))
    monkeypatch.setattr("click.prompt", lambda *_a, **_k: "p")
    bootstrap.sign_in_with_saved_credentials("https://localhost", tmp_path)
    deploy._login_for_api_token("https://localhost", "a@x", tmp_path)  # noqa: SLF001
    local_node.create_enrollment_token("https://localhost", "t", install_dir=tmp_path)
    assert checked == [("https://localhost", tmp_path)] * 3
