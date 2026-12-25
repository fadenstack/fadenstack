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
    GATE_TOKEN_MIN,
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
from faden_cli.core.secret_files import REQUIRED, SECRET_FILES

SHARED = Path(__file__).resolve().parents[2] / "shared"
COMPOSE = yaml.safe_load((SHARED / "docker-compose.yaml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]
#: Where Loki listens inside its container (loki/local-config.yaml); the gate takes 3100.
LOKI_OWN_PORT = 3101
#: secrets.token_urlsafe(32) is 43 characters; deploy writes 48 bytes' worth.
SHORTEST_TOKEN = 43
#: subprocess.run before any test's monkeypatch of it.
REAL_RUN = subprocess.run


def mounted(service: str) -> dict[str, str]:
    """The compose secrets a service gets: source, target."""
    return {item["source"]: item["target"] for item in SERVICES[service].get("secrets", [])}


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
    assert gate["environment"]["GATE_TOKEN_FILE"] == "/run/secrets/gate_token", "run.sh refuses it empty"
    assert "GATE_TOKEN" not in gate["environment"], "never environment: docker inspect shows that"
    assert mounted("loki-gate") == {"loki_token": "gate_token"}
    assert gate["image"] == SERVICES["nginx"]["image"], "the image the stack already has"
    assert "./gate/bearer.conf:/etc/nginx/templates/default.conf.template:ro" in gate["volumes"]
    assert "./gate/nginx.conf:/etc/nginx/nginx.conf:ro" in gate["volumes"]


def test_the_gate_passes_on_only_requests_with_the_token() -> None:
    conf = (SHARED / "gate" / "bearer.conf").read_text(encoding="utf-8")
    token_map = r"map \$http_authorization \$faden_gate_ok \{\s+default 0;\s+\"Bearer \$\{GATE_TOKEN\}\" 1;"
    assert re.search(token_map, conf)
    catch_all = conf.split("location / {", 1)[1].split("\n    }", 1)[0]
    assert "auth_request /_faden_gate_token;" in catch_all
    check = conf.split("location = /_faden_gate_token {", 1)[1].split("\n    }", 1)[0]
    assert "internal;" in check and re.search(r"if \(\$faden_gate_ok = 0\) \{\s+return 401;", check)
    assert "proxy_pass http://127.0.0.1:${GATE_UPSTREAM_PORT};" in conf
    assert 'proxy_set_header Authorization "";' in conf, "the token goes no further"
    main = (SHARED / "gate" / "nginx.conf").read_text(encoding="utf-8")
    assert "access_log /dev/stdout combined if=$faden_gate_refused;" in main, "refused requests only"
    assert re.search(r"map \$status \$faden_gate_refused \{\s+401\s+1;\s+403\s+1;\s+default 0;", main), (
        "a line for every push would feed itself: Alloy pushes the gate's output through the gate"
    )
    assert re.search(r"map_hash_bucket_size (\d+);", main)
    assert main.index("map_hash_bucket_size") < main.index("map $"), "nginx refuses it after a map"
    assert int(re.search(r"map_hash_bucket_size (\d+);", main).group(1)) > len("Bearer ") + 64


def test_refused_requests_are_counted_and_past_the_count_not_logged() -> None:
    """Each refused request is a log line Alloy pushes into Loki: a flood of them could fill it."""
    main = (SHARED / "gate" / "nginx.conf").read_text(encoding="utf-8")
    assert "limit_req_zone $faden_gate_refused_from zone=faden_gate_refused:1m rate=1r/s;" in main
    assert "limit_req_status 429;" in main, "429 is not among the statuses the access log keeps"
    assert "limit_req_log_level info;" in main, "nor in the error log"
    assert "error_log /dev/stderr warn;" in main
    conf = (SHARED / "gate" / "bearer.conf").read_text(encoding="utf-8")
    assert re.search(r"map \$faden_gate_ok \$faden_gate_refused_from \{\s+1\s+\"\";\s+"
                     r"default \$binary_remote_addr;", conf), "a request with the token counts for nothing"
    catch_all = conf.split("location / {", 1)[1].split("\n    }", 1)[0]
    assert "limit_req zone=faden_gate_refused burst=10 nodelay;" in catch_all
    assert not re.search(r"^\s*(if|return)\b", catch_all, re.MULTILINE), (
        "a return answers before the count (rewrite comes before preaccess)"
    )


def test_the_token_is_a_file_the_cli_writes_from_env() -> None:
    """As a file: docker inspect does not show it, and an older release's .env passes the compose file."""
    assert COMPOSE["secrets"]["loki_token"] == {"file": "./secrets/FADEN_LOKI_TOKEN"}
    assert LOKI_TOKEN_KEY in SECRET_FILES and LOKI_TOKEN_KEY in REQUIRED, "faden up stops without it"
    compose = (SHARED / "docker-compose.yaml").read_text(encoding="utf-8")
    assert "${FADEN_LOKI_TOKEN" not in compose, "no service gets it as environment"


def test_every_loki_client_sends_the_token() -> None:
    for name in ("faden-backend", "faden-backend-worker"):
        assert SERVICES[name]["environment"]["FADEN_BACKEND_LOKI_BASE_URL"] == "http://faden-loki:3100"
        assert mounted(name)["loki_token"] == "FADEN_BACKEND_LOKI_TOKEN", "the settings' secrets_dir reads it"
    for name in ("grafana", "alloy"):
        assert mounted(name)["loki_token"] == "FADEN_LOKI_TOKEN"
        assert "loki-gate" in SERVICES[name]["depends_on"]
    alloy = (SHARED / "alloy" / "config.alloy").read_text(encoding="utf-8")
    assert re.search(r'local\.file "loki_token" \{\s+filename\s+=\s+"/run/secrets/FADEN_LOKI_TOKEN"\s+'
                     r"is_secret\s+=\s+true", alloy)
    assert re.search(r"bearer_token\s+=\s+local\.file\.loki_token\.content", alloy)
    sources_file = SHARED / "grafana" / "provisioning" / "datasources" / "ds.yaml"
    sources = yaml.safe_load(sources_file.read_text(encoding="utf-8"))
    loki = next(source for source in sources["datasources"] if source["type"] == "loki")
    assert loki["url"] == "http://loki:3100"
    assert loki["jsonData"]["httpHeaderName1"] == "Authorization"
    assert loki["secureJsonData"]["httpHeaderValue1"] == "Bearer $__file{/run/secrets/FADEN_LOKI_TOKEN}"


def test_deploy_writes_a_random_token_and_upgrade_adds_one_it_then_keeps(tmp_path: Path) -> None:
    assert LOKI_TOKEN_KEY in REQUIRED_KEYS and LOKI_TOKEN_KEY in SECRET_KEYS
    values, again = default_env_vars(), default_env_vars()
    token = values[LOKI_TOKEN_KEY]
    assert len(token) >= SHORTEST_TOKEN and token != again[LOKI_TOKEN_KEY]
    assert re.fullmatch(r"[A-Za-z0-9_-]+", token), "fits the gate's quoted map key as it is"
    assert len(dev_env_vars()[LOKI_TOKEN_KEY]) >= GATE_TOKEN_MIN, "a gate starts with no shorter one"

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


def test_compose_hands_the_gate_and_its_clients_the_one_file(tmp_path: Path) -> None:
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
    config = json.loads(result.stdout)
    assert values[LOKI_TOKEN_KEY] not in result.stdout, "in no service's environment"
    assert Path(config["secrets"]["loki_token"]["file"]) == tmp_path / "secrets" / LOKI_TOKEN_KEY
    for service in ("loki-gate", "grafana", "alloy", "faden-backend"):
        assert "loki_token" in [item["source"] for item in config["services"][service]["secrets"]], service
    assert config["services"]["loki-gate"]["network_mode"] == "service:loki"

    write_env_file(env, {key: value for key, value in values.items() if key != LOKI_TOKEN_KEY})
    older = REAL_RUN(
        [docker, "compose", "-f", str(SHARED / "docker-compose.yaml"), "--env-file", str(env),
         "--project-directory", str(tmp_path), "config", "--quiet", "loki-gate"],
        capture_output=True, text=True, check=False,
    )
    assert older.returncode == 0, "an older release's .env, put back by going back, passes (gate G1)"
