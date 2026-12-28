"""A gate runs in its service's network namespace; a restart must not leave it behind (shared/gate/run.sh).

Tried on a compose stack. After `docker restart` of the service, the gate stayed in the old namespace and the
published port reached nothing. `docker compose restart` started gate and service together; the gate found the
service stopped and did not start again.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

SHARED = Path(__file__).resolve().parents[2] / "shared"
SERVICES = yaml.safe_load((SHARED / "docker-compose.yaml").read_text(encoding="utf-8"))["services"]
GATES = {"loki-gate": "loki", "prometheus-gate": "prometheus", "grafana-gate": "grafana"}


@pytest.mark.parametrize(("gate", "service"), GATES.items())
def test_each_gate_runs_the_watch_and_restarts_after_its_service(gate: str, service: str) -> None:
    spec = SERVICES[gate]
    assert spec["network_mode"] == f"service:{service}"
    assert spec["entrypoint"] == ["sh", "/etc/nginx/faden-gate.sh"], "sh: the script needs no exec bit"
    assert "./gate/run.sh:/etc/nginx/faden-gate.sh:ro" in spec["volumes"]
    assert spec["depends_on"] == {service: {"condition": "service_started", "restart": True}}
    assert spec["restart"] == "unless-stopped", "the restart policy starts the gate again in the new network"


def test_the_watch_leaves_only_after_the_network_has_been_gone_a_while() -> None:
    script = (SHARED / "gate" / "run.sh").read_text(encoding="utf-8")
    assert "\r" not in script
    assert "ls /sys/class/net | grep -vx lo" in script, "the old namespace keeps the loopback interface only"
    assert re.search(r'\[ "\$gone" -ge 10 \]', script), "Docker tries once: the service must run by then"
    assert "kill -TERM 1" in script
    last = script.rstrip().splitlines()[-1]
    assert last == "exec /docker-entrypoint.sh nginx -g 'daemon off;'", "the image's template step still runs"


@pytest.mark.parametrize("content", ["", "\n", "token with space", 'token";\n', "tok}en"])
def test_a_token_gate_does_not_start_without_a_usable_token(tmp_path: Path, content: str) -> None:
    """An empty token makes "Bearer " pass; characters other than deploy's could reach the server block."""
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("needs a POSIX sh")
    token = tmp_path / "gate_token"
    token.write_text(content, encoding="utf-8")
    for path in (token, tmp_path / "none"):
        proc = subprocess.run(  # noqa: S603 - the repository's own script
            [sh, str(SHARED / "gate" / "run.sh")],
            env={"GATE_TOKEN_FILE": str(path), "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True, check=False, timeout=30,
        )
        assert proc.returncode == 1 and "no usable token" in proc.stderr, path.name


def _run_gate(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """run.sh up to its token check; every case here stops there, before the watch and nginx."""
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("needs a POSIX sh")
    return subprocess.run(  # noqa: S603 - the repository's own script
        [sh, str(SHARED / "gate" / "run.sh")], env={"PATH": "/usr/bin:/bin", **env},
        capture_output=True, text=True, check=False, timeout=30,
    )


def test_a_token_shorter_than_43_characters_does_not_start_a_gate(tmp_path: Path) -> None:
    """The fixed development tokens were 14 and 20 characters; deploy writes 64."""
    token = tmp_path / "gate_token"
    token.write_text("a" * 42, encoding="utf-8")
    proc = _run_gate({"GATE_TOKEN_FILE": str(token)})
    assert proc.returncode == 1 and "no usable token" in proc.stderr


def test_a_server_block_that_asks_for_the_token_needs_its_file(tmp_path: Path) -> None:
    """Without GATE_TOKEN the entrypoint leaves "${GATE_TOKEN}" in the block as it is, and that text passes.

    A GATE_TOKEN from the environment does not count: the token comes from its file only.
    """
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "default.conf.template").write_text(
        (SHARED / "gate" / "bearer.conf").read_text(encoding="utf-8"), encoding="utf-8",
    )
    proc = _run_gate({"NGINX_ENVSUBST_TEMPLATE_DIR": str(templates), "GATE_TOKEN": "b" * 64})
    assert proc.returncode == 1 and "no usable token" in proc.stderr and "not set" in proc.stderr


def test_the_name_without_braces_counts_too(tmp_path: Path) -> None:
    """The entrypoint's envsubst replaces $GATE_TOKEN too, also in a template one folder down."""
    below = tmp_path / "templates" / "more"
    below.mkdir(parents=True)
    (below / "check.conf.template").write_text('map $http_authorization $ok { "Bearer $GATE_TOKEN" 1; }\n')
    proc = _run_gate({"NGINX_ENVSUBST_TEMPLATE_DIR": str(tmp_path / "templates")})
    assert proc.returncode == 1 and "no usable token" in proc.stderr


def test_no_size_check_before_the_count() -> None:
    """The gate checks Content-Length as it finds the location, before any count, and logs each refusal."""
    sizes = r"^\s*client_max_body_size (\S+);"
    bearer = (SHARED / "gate" / "bearer.conf").read_text(encoding="utf-8")
    assert re.findall(sizes, bearer, re.MULTILINE) == ["0"]
    console = (SHARED / "gate" / "console.conf").read_text(encoding="utf-8")
    assert re.findall(sizes, console, re.MULTILINE) == ["0", "100m"], "the server, then Grafana's own"
    catch_all = console.split("location / {", 1)[1].split("\n    }", 1)[0]
    assert "client_max_body_size 100m;" in catch_all and "proxy_request_buffering off;" in catch_all
    assert "error_log" not in console, "a lower level would hide the session check's failures too"
    # An announced body past 100m gets 413 in the server's rewrite phase, before nginx finds the location.
    server = console.split("server {", 1)[1].split("\n    location", 1)[0]
    assert re.search(r"if \(\$faden_gate_too_big\) \{\s+return 413;", server)
    big = re.search(r"map \$http_content_length \$faden_gate_too_big \{\s+\"([^\"]+)\"\s+1;", console)
    assert big is not None
    pattern = re.compile(big.group(1).removeprefix("~"))
    for length, caught in (("104857601", True), ("100000000", True), ("000123456789", True),
                           ("99999999", False), ("0", False), ("", False)):
        assert bool(pattern.search(length)) is caught, length


def test_a_gate_is_healthy_once_nginx_listens() -> None:
    """Without a check, `up --wait` took a gate that stops for want of a token as started (live: 0, not 1)."""
    compose = yaml.safe_load((SHARED / "docker-compose.yaml").read_text(encoding="utf-8"))
    for gate in ("loki-gate", "prometheus-gate", "grafana-gate"):
        check = compose["services"][gate]["healthcheck"]
        assert check["test"] == ["CMD-SHELL", "nc -z 127.0.0.1 $$GATE_PORT"], gate
        assert compose["services"][gate]["environment"]["GATE_PORT"], gate


def test_compose_hands_each_gate_the_port_check(tmp_path: Path) -> None:
    """The anchor and the $$ as compose reads them: a shell variable, not one from .env. nc: tried live."""
    from faden_cli.core.env_gen import default_env_vars, write_env_file  # noqa: PLC0415

    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("needs the docker CLI (not its daemon)")
    env = tmp_path / ".env"
    write_env_file(env, default_env_vars())
    gates = ["loki-gate", "prometheus-gate", "grafana-gate"]
    result = subprocess.run(  # noqa: S603 - docker from PATH, the repository's own compose file
        [docker, "compose", "-f", str(SHARED / "docker-compose.yaml"), "--env-file", str(env),
         "--project-directory", str(tmp_path), "config", "--format", "json", *gates],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr[-400:]
    services = json.loads(result.stdout)["services"]
    for gate in gates:
        # Its output writes a $ that reaches the container as $$ again; one taken from .env would be gone.
        assert services[gate]["healthcheck"]["test"] == ["CMD-SHELL", "nc -z 127.0.0.1 $$GATE_PORT"], gate


def test_the_token_check_follows_linked_template_folders() -> None:
    """The entrypoint renders with find -follow; busybox grep -r skips a linked folder, -R does not."""
    script = (SHARED / "gate" / "run.sh").read_text(encoding="utf-8")
    assert "grep -Rqs 'GATE_TOKEN' \"$templates\"" in script
