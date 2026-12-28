"""Grafana's anonymous viewer reads every data source: a gate asks the backend about the console session.

nginx asks the backend before every /grafana/ request (auth_request, nginx/locations.conf). Grafana's own port
and its container address skipped that check, and the anonymous viewer queried Loki and Prometheus through
Grafana's stored tokens. Grafana now listens on its container's loopback; grafana-gate takes :3000 and makes
the same check (shared/gate/console.conf). A development stack starts no gate and adds its own compose file.
ASVS 5.0 V8.2.2, V13.2.1.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from faden_cli.core.env_gen import default_env_vars, dev_env_vars
from faden_cli.core.registry import INFRA_SERVICES
from faden_cli.core.workspace import DEV_INFRA_OVERLAY, dev_compose_files

SHARED = Path(__file__).resolve().parents[2] / "shared"
SERVICES = yaml.safe_load((SHARED / "docker-compose.yaml").read_text(encoding="utf-8"))["services"]
ACCESS = "http://faden-backend:8000/api/admin/observability/grafana-access"


def test_grafana_listens_on_its_own_loopback_and_nothing_in_env_moves_it() -> None:
    """A development value in an install's .env made Grafana take :3000 itself, without the check."""
    environment = SERVICES["grafana"]["environment"]
    assert environment["GF_SERVER_HTTP_ADDR"] == "127.0.0.1"
    assert environment["GF_SERVER_HTTP_PORT"] == "3002"
    assert environment["GF_SERVER_ROOT_URL"] == "%(protocol)s://%(domain)s:3000/grafana/", "the gate's port"
    assert SERVICES["grafana"]["ports"] == ["${GRAFANA_BIND:-127.0.0.1}:3001:3000"]
    assert not [key for key in {**default_env_vars(), **dev_env_vars()} if "GRAFANA_HTTP" in key]


def test_the_gate_takes_grafana_s_port_and_asks_what_nginx_asks() -> None:
    gate = SERVICES["grafana-gate"]
    assert gate["network_mode"] == "service:grafana"
    assert "ports" not in gate
    expected = {"GATE_PORT": "3000", "GATE_UPSTREAM_PORT": "3002", "GATE_ACCESS_URL": ACCESS}
    assert gate["environment"] == expected
    assert "./gate/console.conf:/etc/nginx/templates/default.conf.template:ro" in gate["volumes"]
    locations = (SHARED / "nginx" / "locations.conf").read_text(encoding="utf-8")
    assert "proxy_pass $backend/api/admin/observability/grafana-access;" in locations, "the same check"


def test_only_the_health_answer_passes_without_the_check() -> None:
    conf = (SHARED / "gate" / "console.conf").read_text(encoding="utf-8")
    locations = re.findall(r"^\s*location ([^{]+)\{", conf, re.MULTILINE)
    assert [where.strip() for where in locations] == [
        "= /grafana/api/health", "/",
        # They only answer what the backend refused, after counting it.
        "@faden_gate_refused_401", "@faden_gate_refused_403", "= /_faden_gate_401", "= /_faden_gate_403",
        "= /_faden_gate_access",
    ]
    health = conf.split("location = /grafana/api/health {", 1)[1].split("\n    }", 1)[0]
    assert "limit_except" not in health, "its block skips this location's check: 403, logged twice"
    assert re.search(r"if \(\$faden_gate_not_health\) \{\s+return 400;", health), "a body would go to disk"
    allowed = re.search(r'map "\$request_method:\$http_content_length:\$http_transfer_encoding" '
                        r"\$faden_gate_not_health \{(.*?)\}", conf, re.DOTALL)
    assert allowed is not None
    assert re.findall(r'"([^"]*)"\s+0;', allowed.group(1)) == ["GET::", "GET:0:", "HEAD::", "HEAD:0:"]
    assert re.search(r"default\s+1;", allowed.group(1))
    for name in ("nginx.conf", "bearer.conf", "console.conf"):
        settings = [line for line in (SHARED / "gate" / name).read_text(encoding="utf-8").splitlines()
                    if not line.lstrip().startswith("#")]
        assert not [line for line in settings if "http2" in line], f"{name}: an HTTP/2 body needs no header"
    assert "proxy_pass http://127.0.0.1:${GATE_UPSTREAM_PORT}/grafana/api/health;" in health, "this path only"
    assert SERVICES["grafana"]["environment"]["GF_AUTH_ANONYMOUS_HIDE_VERSION"] == "true", "no version there"
    catch_all = conf.split("location / {", 1)[1].split("\n    }", 1)[0]
    assert "auth_request /_faden_gate_access;" in catch_all
    for status in ("401", "403"):
        assert f"error_page {status} = @faden_gate_refused_{status};" in catch_all
        refused = conf.split(f"location @faden_gate_refused_{status} {{", 1)[1].split("\n    }", 1)[0]
        assert "limit_req zone=faden_gate_refused burst=10 nodelay;" in refused, "what the backend refused"
        assert f"auth_request /_faden_gate_{status};" in refused, "answered after the count"
        assert not re.search(r"^\s*return\b", refused, re.MULTILINE), "a return answers before the count"
        answer = conf.split(f"location = /_faden_gate_{status} {{", 1)[1].split("\n    }", 1)[0]
        assert "internal;" in answer and f"return {status};" in answer, "the backend's own answer"
    assert "map $binary_remote_addr $faden_gate_refused_from {" in conf, "the zone's key (gate/nginx.conf)"
    access = conf.split("location = /_faden_gate_access {", 1)[1].split("\n    }", 1)[0]
    assert "internal;" in access and "proxy_pass_request_body off;" in access
    assert re.search(r"proxy_set_header Cookie\s+\$http_cookie;", access)
    assert "resolver 127.0.0.11" in conf, "the backend is found again when it is recreated"


def test_a_development_stack_runs_grafana_without_the_gate(tmp_path: Path) -> None:
    """Its backend runs on the host, out of the gate's reach: Grafana takes its port (dev's own file)."""
    assert "grafana-gate" not in INFRA_SERVICES
    overlay = yaml.safe_load((SHARED / DEV_INFRA_OVERLAY).read_text(encoding="utf-8"))
    assert overlay == {"services": {"grafana": {"environment": {
        "GF_SERVER_HTTP_ADDR": "0.0.0.0", "GF_SERVER_HTTP_PORT": "3000"}}}}  # noqa: S104 - what is checked
    compose = SHARED / "docker-compose.yaml"
    assert dev_compose_files(compose) == [str(compose), str(SHARED / DEV_INFRA_OVERLAY)]
    lone = tmp_path / "docker-compose.yaml"
    assert dev_compose_files(lone) == [str(lone)], "no overlay beside it, none added"


def test_only_the_development_commands_add_the_overlay() -> None:
    src = Path(__file__).resolve().parents[1] / "src" / "faden_cli"
    users = sorted(
        p.relative_to(src).as_posix() for p in src.rglob("*.py")
        if p.name != "workspace.py" and "dev_compose_files(" in p.read_text(encoding="utf-8")
    )
    assert users == ["commands/dev/dev_down.py", "commands/dev/dev_init.py", "commands/dev/dev_status.py",
                     "commands/dev/dev_up.py"]
