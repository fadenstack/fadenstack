"""``faden deploy``: a running proxy serves the install's HTTPS files once the services are up.

Step 5's ``docker compose up`` leaves a running proxy as it is when only the files it mounts changed. It kept
serving what it had loaded, which the console's health check at step 6 does not pass. After step 5 the deploy
compares the certificate the proxy serves with tls/edge.crt. It reloads the proxy when both hold a certificate
and restarts it when HTTPS is switched on or off.
"""

from __future__ import annotations

import http.server
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from test_console_certificate import Serve, serve  # noqa: F401  (the fixture)

from faden_cli.commands import deploy
from faden_cli.commands import tls as tls_cmd
from faden_cli.core import bootstrap, compose, edge, schedule, tls


@dataclass
class Deploy:
    """A checkout's shared/ to deploy, what its proxy serves, and what the deploy does, in order."""

    shared: Path
    serving: bytes | None = None
    events: list[str] = field(default_factory=list)

    def run(self, *tls_args: str) -> Any:
        """``faden deploy -y`` of this install, with the ``--tls`` arguments given."""
        return CliRunner().invoke(deploy.deploy_cmd, [
            str(self.shared.parent), "-y", "--skip-doctor", *tls_args, "--no-update-check",
            "--chat-retention-days", "30", "--runtime-images", "none",
            "--http-port", "8080", "--https-port", "8443",
        ])

    def on_disk(self) -> bytes | None:
        """The first certificate of the install's tls/edge.crt."""
        return edge.first_certificate(self.shared / tls.TLS_DIR / tls.CERT_FILE)


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Deploy:
    """A deploy that reaches no Docker and no backend, with a proxy that runs."""
    from faden_cli.commands import ports as ports_cmd  # noqa: PLC0415
    from faden_cli.commands import runtime_images as runtime_images_cmd  # noqa: PLC0415
    from faden_cli.core import backup_key, chat_retention  # noqa: PLC0415

    shared = tmp_path / "ws" / "shared"
    shared.mkdir(parents=True)
    (shared / "docker-compose.yaml").write_text("services: {}\n", encoding="utf-8")
    run = Deploy(shared)
    seen = run.events
    monkeypatch.setenv("FADEN_CONFIG", str(tmp_path / "faden.yaml"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setattr(tls, "machine_names", lambda: ["localhost", "127.0.0.1", "::1"])
    monkeypatch.setattr(ports_cmd, "port_conflicts", lambda *a, **k: [])
    monkeypatch.setattr(compose, "has_nvidia_gpu", lambda: False)
    monkeypatch.setattr(compose, "pull", lambda *a, **k: 0)
    monkeypatch.setattr(compose, "report_inactive_modules", lambda ctx: None)
    monkeypatch.setattr(deploy, "compose_up", lambda *a, **k: seen.append("compose up") or 0)
    monkeypatch.setattr(deploy, "_sync_postgres_password", lambda *a, **k: None)
    monkeypatch.setattr(deploy, "retire_fixed_logins", lambda *a, **k: [])
    monkeypatch.setattr(bootstrap, "wait_for_backend", lambda *a, **k: seen.append("health gate") and False)
    monkeypatch.setattr(runtime_images_cmd, "run_step", lambda *a, **k: True)
    monkeypatch.setattr(schedule, "available", lambda: False)
    monkeypatch.setattr(chat_retention, "apply_retention", lambda days: None)
    monkeypatch.setattr(backup_key, "key_step", lambda *a, **k: None)

    def served(url: str, **_k: Any) -> bytes | None:
        seen.append(f"served? {url}")
        return run.serving

    def proxy(directory: Path, *, reload: bool = False, **_k: Any) -> bool:
        seen.append(f"proxy {'reload' if reload else 'restart'} {directory.name}")
        return True

    monkeypatch.setattr(edge, "served_certificate", served)
    monkeypatch.setattr(tls_cmd, "apply_to_proxy", proxy)
    monkeypatch.setattr(tls_cmd, "_proxy_running", lambda: True)
    return run


STARTED = ["compose up", "compose up", "served? https://localhost:8443"]


def test_a_new_certificate_while_https_stays_on_reloads_the_proxy(install: Deploy) -> None:
    tls.generate(install.shared)
    install.serving = install.on_disk()

    result = install.run("--tls", "generate")

    assert result.exit_code == 0, result.output
    assert install.on_disk() != install.serving
    assert install.events == [*STARTED, "proxy reload shared", "health gate"]


def test_a_certificate_an_earlier_deploy_wrote_is_taken_by_the_next(install: Deploy) -> None:
    tls.generate(install.shared)
    install.serving = install.on_disk()
    tls.generate(install.shared)  # written, but that deploy stopped before the proxy took it

    result = install.run()

    assert result.exit_code == 0, result.output
    assert install.events == [*STARTED, "proxy reload shared", "health gate"]


def test_switching_https_on_restarts_the_proxy(install: Deploy) -> None:
    result = install.run("--tls", "generate")

    assert result.exit_code == 0, result.output
    assert install.events == [*STARTED, "proxy restart shared", "health gate"]


def test_switching_https_off_restarts_the_proxy(install: Deploy) -> None:
    tls.generate(install.shared)
    install.serving = install.on_disk()

    result = install.run("--tls", "off")

    assert result.exit_code == 0, result.output
    assert not tls.material_present(install.shared)
    assert install.events == [*STARTED, "proxy restart shared", "health gate"]


def test_a_proxy_serving_the_installs_certificate_is_left_as_it_is(install: Deploy) -> None:
    tls.generate(install.shared)
    install.serving = install.on_disk()

    result = install.run()

    assert result.exit_code == 0, result.output
    assert install.events == [*STARTED, "health gate"]


def test_https_off_on_both_sides_leaves_the_proxy_as_it_is(install: Deploy) -> None:
    result = install.run("--tls", "off")

    assert result.exit_code == 0, result.output
    assert install.events == [*STARTED, "health gate"]


def test_a_proxy_that_does_not_run_is_not_asked(install: Deploy, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tls_cmd, "_proxy_running", lambda: False)

    result = install.run("--tls", "generate")

    assert result.exit_code == 0, result.output
    assert install.events == ["compose up", "compose up", "health gate"]


# ── the two sides of the comparison ───────────────────────────────


def test_the_served_certificate_is_the_one_the_server_presents(serve: Serve, tmp_path: Path) -> None:  # noqa: F811
    tls.generate(tmp_path)
    cert, key = tmp_path / tls.TLS_DIR / tls.CERT_FILE, tmp_path / tls.TLS_DIR / tls.KEY_FILE
    url = serve(cert, key)

    assert edge.served_certificate(url) == edge.first_certificate(cert)
    tls.generate(tmp_path)  # the file changes; the server goes on presenting what it loaded
    assert edge.served_certificate(url) != edge.first_certificate(cert)


@pytest.fixture
def plain_http() -> Iterator[str]:
    """A server on 127.0.0.1 that answers without TLS."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_nothing_is_served_without_tls(plain_http: str, tmp_path: Path) -> None:
    assert edge.served_certificate(plain_http, timeout=2) is None
    assert edge.first_certificate(tmp_path / "missing.crt") is None
    (tmp_path / "empty.crt").write_text("no certificate here\n", encoding="ascii")
    assert edge.first_certificate(tmp_path / "empty.crt") is None
