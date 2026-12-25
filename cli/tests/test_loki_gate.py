"""Loki has no sign-in of its own: a gate in front of it asks every request for FADEN_LOKI_TOKEN.

Loki listens on its own container's loopback. loki-gate shares that container's network and takes the port the
backend, Grafana and Alloy use (shared/gate/bearer.conf). Whatever reaches the published port or the container
address meets the gate first (ASVS 5.0 V13.2.1).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from faden_cli.core.env_gen import (
    LOKI_TOKEN_KEY,
    REQUIRED_KEYS,
    SECRET_KEYS,
    default_env_vars,
    dev_env_vars,
    fill_required_env,
    read_env_file,
    write_env_file,
)
from faden_cli.core.registry import INFRA_SERVICES

SHARED = Path(__file__).resolve().parents[2] / "shared"
SERVICES = yaml.safe_load((SHARED / "docker-compose.yaml").read_text(encoding="utf-8"))["services"]
REQUIRED = "${FADEN_LOKI_TOKEN:?"
#: Where Loki listens inside its container (loki/local-config.yaml); the gate takes 3100.
LOKI_OWN_PORT = 3101
#: secrets.token_urlsafe(32) is 43 characters; deploy writes 48 bytes' worth.
SHORTEST_TOKEN = 43
#: subprocess.run before any test's monkeypatch of it.
REAL_RUN = subprocess.run


def test_loki_listens_on_its_own_loopback_only() -> None:
    config = yaml.safe_load((SHARED / "loki" / "local-config.yaml").read_text(encoding="utf-8"))
    assert config["auth_enabled"] is False, "the gate asks for the token, not Loki"
    assert config["server"]["http_listen_address"] == "127.0.0.1"
    assert config["server"]["http_listen_port"] == LOKI_OWN_PORT
    assert config["server"]["grpc_listen_address"] == "127.0.0.1"
    assert config["common"]["instance_addr"] == "127.0.0.1", "Loki's parts reach each other there"


def test_the_gate_takes_loki_s_port_in_loki_s_network() -> None:
    gate = SERVICES["loki-gate"]
    assert gate["network_mode"] == "service:loki"
    assert "ports" not in gate, "published on loki, whose network the gate shares"
    assert SERVICES["loki"]["ports"] == ["${LOKI_BIND:-127.0.0.1}:3100:3100"]
    assert gate["environment"]["GATE_PORT"] == "3100"
    assert gate["environment"]["GATE_UPSTREAM_PORT"] == "3101"
    assert gate["environment"]["GATE_TOKEN"].startswith(REQUIRED), "no gate without a token"
    assert gate["image"] == SERVICES["nginx"]["image"], "the image the stack already has"
    assert "./gate/bearer.conf:/etc/nginx/templates/default.conf.template:ro" in gate["volumes"]
    assert "./gate/nginx.conf:/etc/nginx/nginx.conf:ro" in gate["volumes"]


def test_the_gate_passes_on_only_requests_with_the_token() -> None:
    conf = (SHARED / "gate" / "bearer.conf").read_text(encoding="utf-8")
    token_map = r"map \$http_authorization \$faden_gate_ok \{\s+default 0;\s+\"Bearer \$\{GATE_TOKEN\}\" 1;"
    assert re.search(token_map, conf)
    assert re.search(r"if \(\$faden_gate_ok = 0\) \{\s+return 401;", conf)
    assert "proxy_pass http://127.0.0.1:${GATE_UPSTREAM_PORT};" in conf
    assert 'proxy_set_header Authorization "";' in conf, "the token goes no further"
    main = (SHARED / "gate" / "nginx.conf").read_text(encoding="utf-8")
    assert "access_log off;" in main, "Alloy would push the gate's own line for every push"
    assert re.search(r"map_hash_bucket_size (\d+);", main)
    assert int(re.search(r"map_hash_bucket_size (\d+);", main).group(1)) > len("Bearer ") + 64


def test_every_loki_client_sends_the_token() -> None:
    for name in ("faden-backend", "faden-backend-worker"):
        environment = SERVICES[name]["environment"]
        assert environment["FADEN_BACKEND_LOKI_BASE_URL"] == "http://faden-loki:3100"
        assert environment["FADEN_BACKEND_LOKI_TOKEN"].startswith(REQUIRED)
    for name in ("grafana", "alloy"):
        assert SERVICES[name]["environment"]["FADEN_LOKI_TOKEN"].startswith(REQUIRED)
        assert "loki-gate" in SERVICES[name]["depends_on"]
    alloy = (SHARED / "alloy" / "config.alloy").read_text(encoding="utf-8")
    assert re.search(r'bearer_token\s+=\s+sys\.env\("FADEN_LOKI_TOKEN"\)', alloy)
    sources_file = SHARED / "grafana" / "provisioning" / "datasources" / "ds.yaml"
    sources = yaml.safe_load(sources_file.read_text(encoding="utf-8"))
    loki = next(source for source in sources["datasources"] if source["type"] == "loki")
    assert loki["url"] == "http://loki:3100"
    assert loki["jsonData"]["httpHeaderName1"] == "Authorization"
    assert loki["secureJsonData"]["httpHeaderValue1"] == "Bearer ${FADEN_LOKI_TOKEN}"


def test_deploy_writes_a_random_token_and_upgrade_adds_one_it_then_keeps(tmp_path: Path) -> None:
    assert LOKI_TOKEN_KEY in REQUIRED_KEYS and LOKI_TOKEN_KEY in SECRET_KEYS
    values, again = default_env_vars(), default_env_vars()
    token = values[LOKI_TOKEN_KEY]
    assert len(token) >= SHORTEST_TOKEN and token != again[LOKI_TOKEN_KEY]
    assert re.fullmatch(r"[A-Za-z0-9_-]+", token), "fits the gate's quoted map key as it is"
    assert dev_env_vars()[LOKI_TOKEN_KEY]

    env = tmp_path / ".env"
    write_env_file(env, {key: value for key, value in values.items() if key != LOKI_TOKEN_KEY})
    fill_required_env(env)
    added = read_env_file(env)[LOKI_TOKEN_KEY]
    assert added and added != token
    fill_required_env(env)
    assert read_env_file(env)[LOKI_TOKEN_KEY] == added, "an upgrade keeps it"


def test_alloy_answers_its_own_loopback_only() -> None:
    """Nothing connects to Alloy; its page showed its configuration and the containers it reads."""
    alloy = SERVICES["alloy"]
    assert "--server.http.listen-addr=127.0.0.1:12345" in alloy["command"].split()
    assert "ports" not in alloy
    assert "loki.source.api" not in (SHARED / "alloy" / "config.alloy").read_text(encoding="utf-8"), "no receiver"


def test_a_development_stack_starts_the_gate_with_loki() -> None:
    assert INFRA_SERVICES.index("loki-gate") == INFRA_SERVICES.index("loki") + 1


def test_compose_hands_the_gate_and_its_clients_the_one_token(tmp_path: Path) -> None:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("needs the docker CLI (not its daemon)")
    values = default_env_vars()
    env = tmp_path / ".env"
    write_env_file(env, values)
    result = REAL_RUN(
        [docker, "compose", "-f", str(SHARED / "docker-compose.yaml"), "--env-file", str(env),
         "--project-directory", str(tmp_path), "config", "--format", "json",
         "loki-gate", "grafana", "alloy", "faden-backend"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr[-400:]
    services = json.loads(result.stdout)["services"]
    token = values[LOKI_TOKEN_KEY]
    assert services["loki-gate"]["environment"]["GATE_TOKEN"] == token
    assert services["loki-gate"]["network_mode"] == "service:loki"
    assert services["grafana"]["environment"]["FADEN_LOKI_TOKEN"] == token
    assert services["alloy"]["environment"]["FADEN_LOKI_TOKEN"] == token
    assert services["faden-backend"]["environment"]["FADEN_BACKEND_LOKI_TOKEN"] == token

    write_env_file(env, {key: value for key, value in values.items() if key != LOKI_TOKEN_KEY})
    refused = REAL_RUN(
        [docker, "compose", "-f", str(SHARED / "docker-compose.yaml"), "--env-file", str(env),
         "--project-directory", str(tmp_path), "config", "--quiet", "loki-gate"],
        capture_output=True, text=True, check=False,
    )
    assert refused.returncode != 0 and "FADEN_LOKI_TOKEN" in refused.stderr
