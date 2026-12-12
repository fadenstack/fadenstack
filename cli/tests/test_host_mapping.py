"""A model server on the server itself: the gateway finds it under the name the console tested."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

COMPOSE = Path(__file__).resolve().parents[2] / "shared" / "docker-compose.yaml"

if not COMPOSE.exists():  # the CLI's own sdist has no compose file
    pytest.skip("not a checkout of the whole repository", allow_module_level=True)


@pytest.mark.parametrize("service", ["faden-backend", "faden-gateway"])
def test_the_service_finds_the_machine_it_runs_on(service: str) -> None:
    """Docker on Linux gives a container this name only when the compose file does."""
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"].values()
    by_container = {s.get("container_name"): s for s in services}
    assert "host.docker.internal:host-gateway" in by_container[service].get("extra_hosts", [])
