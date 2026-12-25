"""Grafana's anonymous viewer reads every data source: a gate asks the backend about the console session.

nginx asks the backend before every /grafana/ request (auth_request, nginx/locations.conf). Grafana's own port
and its container address skipped that check, and the anonymous viewer queried Loki and Prometheus through
Grafana's stored tokens. Grafana now listens on its container's loopback; grafana-gate takes :3000 and makes
the same check (shared/gate/console.conf). A development stack starts no gate.
ASVS 5.0 V8.2.2, V13.2.1.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from faden_cli.core.env_gen import DEV_SETTINGS, default_env_vars, dev_env_vars, fill_dev_env, read_env_file
from faden_cli.core.registry import INFRA_SERVICES

SHARED = Path(__file__).resolve().parents[2] / "shared"
SERVICES = yaml.safe_load((SHARED / "docker-compose.yaml").read_text(encoding="utf-8"))["services"]
ACCESS = "http://faden-backend:8000/api/admin/observability/grafana-access"


def test_grafana_listens_on_its_own_loopback_unless_a_development_stack_says_otherwise() -> None:
    environment = SERVICES["grafana"]["environment"]
    assert environment["GF_SERVER_HTTP_ADDR"] == "${FADEN_GRAFANA_HTTP_ADDR:-127.0.0.1}"
    assert environment["GF_SERVER_HTTP_PORT"] == "${FADEN_GRAFANA_HTTP_PORT:-3002}"
    assert SERVICES["grafana"]["ports"] == ["${GRAFANA_BIND:-127.0.0.1}:3001:3000"]
    assert not set(DEV_SETTINGS) & set(default_env_vars()), "an install keeps the defaults"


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
    locations = re.findall(r"location ([^{]+)\{", conf)
    assert [where.strip() for where in locations] == ["= /grafana/api/health", "/", "= /_faden_gate_access"]
    catch_all = conf.split("location / {", 1)[1].split("\n    }", 1)[0]
    assert "auth_request /_faden_gate_access;" in catch_all
    access = conf.split("location = /_faden_gate_access {", 1)[1].split("\n    }", 1)[0]
    assert "internal;" in access and "proxy_pass_request_body off;" in access
    assert re.search(r"proxy_set_header Cookie\s+\$http_cookie;", access)
    assert "resolver 127.0.0.11" in conf, "the backend is found again when it is recreated"


def test_a_development_stack_runs_grafana_without_the_gate(tmp_path: Path) -> None:
    assert "grafana-gate" not in INFRA_SERVICES, "the dev backend runs on the host, out of the gate's reach"
    assert dev_env_vars()["FADEN_GRAFANA_HTTP_ADDR"] == "0.0.0.0"  # noqa: S104 - what is checked
    assert dev_env_vars()["FADEN_GRAFANA_HTTP_PORT"] == "3000"
    env = tmp_path / ".env"
    env.write_text("FADEN_GRAFANA_HTTP_PORT=3005\n", encoding="utf-8")
    added = fill_dev_env(env)
    values = read_env_file(env)
    assert "FADEN_GRAFANA_HTTP_ADDR" in added and values["FADEN_GRAFANA_HTTP_ADDR"] == "0.0.0.0"  # noqa: S104
    assert values["FADEN_GRAFANA_HTTP_PORT"] == "3005", "a value already set stays"
