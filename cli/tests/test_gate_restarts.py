"""A gate runs in its service's network namespace; a restart must not leave it behind (shared/gate/run.sh).

Tried on a compose stack. After `docker restart` of the service, the gate stayed in the old namespace and the
published port reached nothing. `docker compose restart` started gate and service together; the gate found the
service stopped and did not start again.
"""

from __future__ import annotations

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
