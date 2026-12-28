"""Prometheus asks for no sign-in: the gate Loki has (shared/gate/bearer.conf) asks every request for a token.

Prometheus listens on its own container's loopback. prometheus-gate shares that container's network and takes
the port the backend and Grafana use. Without it, whatever reached the published port or the container address
read every metric and reloaded Prometheus (--web.enable-lifecycle) (ASVS 5.0 V13.2.1).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from faden_cli.core.env_gen import (
    PROMETHEUS_TOKEN_KEY,
    REQUIRED_KEYS,
    SECRET_KEYS,
    default_env_vars,
    dev_env_vars,
    fill_required_env,
    read_env_file,
    write_env_file,
)

SHARED = Path(__file__).resolve().parents[2] / "shared"
COMPOSE = yaml.safe_load((SHARED / "docker-compose.yaml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]
#: secrets.token_urlsafe(32) is 43 characters; deploy writes 48 bytes' worth.
SHORTEST_TOKEN = 43


def mounted(service: str) -> dict[str, str]:
    """The compose secrets a service gets: source, target."""
    return {item["source"]: item["target"] for item in SERVICES[service].get("secrets", [])}


def test_prometheus_listens_on_its_own_loopback_only() -> None:
    command = SERVICES["prometheus"]["command"]
    assert "--web.listen-address=127.0.0.1:9091" in command
    assert "--web.enable-lifecycle" in command, "the backend still reloads it, through the gate"
    assert SERVICES["prometheus"]["ports"] == ["${PROM_BIND:-127.0.0.1}:${PROM_PORT:-9099}:9090"]


def test_the_gate_takes_prometheus_s_port_in_its_network() -> None:
    gate = SERVICES["prometheus-gate"]
    assert gate["network_mode"] == "service:prometheus"
    assert "ports" not in gate
    assert gate["environment"]["GATE_PORT"] == "9090"
    assert gate["environment"]["GATE_UPSTREAM_PORT"] == "9091"
    assert gate["environment"]["GATE_TOKEN_FILE"] == "/run/secrets/gate_token"
    assert mounted("prometheus-gate") == {"prometheus_token": "gate_token"}
    assert COMPOSE["secrets"]["prometheus_token"] == {"file": "./secrets/FADEN_PROMETHEUS_TOKEN"}
    assert gate["volumes"] == SERVICES["loki-gate"]["volumes"], "the same gate as Loki's"
    assert gate["image"] == SERVICES["loki-gate"]["image"]


def test_the_backend_and_grafana_send_the_token() -> None:
    backend = SERVICES["faden-backend"]["environment"]
    assert backend["FADEN_BACKEND_PROM_URL"] == "http://prometheus:9090"
    assert "FADEN_BACKEND_PROM_TOKEN" not in backend, "a file, never environment"
    assert mounted("faden-backend")["prometheus_token"] == "FADEN_BACKEND_PROM_TOKEN"
    assert mounted("grafana")["prometheus_token"] == "FADEN_PROMETHEUS_TOKEN"
    assert "${FADEN_PROMETHEUS_TOKEN" not in (SHARED / "docker-compose.yaml").read_text(encoding="utf-8")
    sources_file = SHARED / "grafana" / "provisioning" / "datasources" / "prometheus.yaml"
    source = yaml.safe_load(sources_file.read_text(encoding="utf-8"))["datasources"][0]
    assert source["uid"] == "prometheus" and source["url"] == "http://prometheus:9090"
    assert source["jsonData"]["httpHeaderName1"] == "Authorization"
    header = source["secureJsonData"]["httpHeaderValue1"]
    assert header == "Bearer $__file{/run/secrets/FADEN_PROMETHEUS_TOKEN}"


def test_deploy_writes_a_token_of_its_own_and_upgrade_adds_one(tmp_path: Path) -> None:
    from faden_cli.core.secret_files import REQUIRED, SECRET_FILES  # noqa: PLC0415

    assert PROMETHEUS_TOKEN_KEY in REQUIRED_KEYS and PROMETHEUS_TOKEN_KEY in SECRET_KEYS
    assert PROMETHEUS_TOKEN_KEY in SECRET_FILES and PROMETHEUS_TOKEN_KEY in REQUIRED
    values = default_env_vars()
    token = values[PROMETHEUS_TOKEN_KEY]
    assert len(token) >= SHORTEST_TOKEN and re.fullmatch(r"[A-Za-z0-9_-]+", token)
    assert token != values["FADEN_LOKI_TOKEN"], "each gate its own"
    assert len(dev_env_vars()[PROMETHEUS_TOKEN_KEY]) >= SHORTEST_TOKEN, "a gate starts with no shorter one"


def test_a_development_env_with_the_old_fixed_tokens_gets_new_ones(tmp_path) -> None:  # noqa: ANN001
    """They were 14 and 20 characters: the gates would not start with them (gate/run.sh)."""
    from faden_cli.core.env_gen import LOKI_TOKEN_KEY, fill_dev_env  # noqa: PLC0415

    env = tmp_path / ".env"
    old = {LOKI_TOKEN_KEY: "dev-loki-token", PROMETHEUS_TOKEN_KEY: "dev-prometheus-token", "KEEP": "me"}
    write_env_file(env, old)
    assert {LOKI_TOKEN_KEY, PROMETHEUS_TOKEN_KEY} <= set(fill_dev_env(env))
    values = read_env_file(env)
    assert min(len(values[LOKI_TOKEN_KEY]), len(values[PROMETHEUS_TOKEN_KEY])) >= SHORTEST_TOKEN
    assert values["KEEP"] == "me"
    assert not {LOKI_TOKEN_KEY, PROMETHEUS_TOKEN_KEY} & set(fill_dev_env(env)), "a usable one stays"
    env = tmp_path / ".env"
    write_env_file(env, {key: value for key, value in values.items() if key != PROMETHEUS_TOKEN_KEY})
    fill_required_env(env)
    added = read_env_file(env)[PROMETHEUS_TOKEN_KEY]
    fill_required_env(env)
    assert added and read_env_file(env)[PROMETHEUS_TOKEN_KEY] == added
