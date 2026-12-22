"""Langfuse's worker starts once Langfuse's web container is healthy, and the CLI waits long enough for that.

Langfuse's web container applies its database migrations when it starts; the worker uses the same tables. Started
together on a first deploy, a migration deadlocked with the worker (PostgreSQL 40P01), and Langfuse then refused to
start until the failed migration was resolved by hand (P3009; release test bed, 22 December 2026). A first start
applies over 400 migrations, so a whole stack may take minutes to become healthy on a slow host.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import yaml

from faden_cli.commands import deploy, restore, up, upgrade
from faden_cli.core.compose import HEALTHY_WITHIN

COMPOSE = Path(__file__).resolve().parents[2] / "shared" / "docker-compose.yaml"


def _services() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


def _waiting_ups(module: object) -> list[ast.Call]:
    """The module's ``compose_up(..., wait=True, ...)`` calls."""
    calls = []
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) in {"compose_up", "compose_up_svc"}:
            keywords = {k.arg: k.value for k in node.keywords}
            if isinstance(keywords.get("wait"), ast.Constant) and keywords["wait"].value is True:
                calls.append(node)
    return calls


def _keyword(call: ast.Call, name: str) -> str:
    """The source of the call's keyword argument *name*; empty when the call has none."""
    return next((ast.unparse(k.value) for k in call.keywords if k.arg == name), "")


def test_langfuse_web_answers_its_health_check_on_the_address_it_listens_on() -> None:
    check = " ".join(_services()["langfuse-web"]["healthcheck"]["test"])
    assert "/api/public/health" in check
    # Next.js listens on the container's hostname (HOSTNAME, set by Docker), not on 127.0.0.1.
    assert "$$(hostname):3000" in check
    assert "localhost" not in check and "127.0.0.1" not in check


def test_the_worker_starts_after_langfuse_web_is_healthy() -> None:
    assert _services()["langfuse-worker"]["depends_on"]["langfuse-web"] == {"condition": "service_healthy"}


def test_the_first_migrations_have_as_long_as_the_cli_waits() -> None:
    assert _services()["langfuse-web"]["healthcheck"]["start_period"] == f"{HEALTHY_WITHIN}s"
    assert HEALTHY_WITHIN >= 600


def test_deploy_and_upgrade_wait_as_long_for_the_whole_stack() -> None:
    for module in (deploy, upgrade):
        whole = [call for call in _waiting_ups(module) if _keyword(call, "pull") == "'missing'"]
        assert whole, f"{module.__name__} starts the stack"
        assert {_keyword(call, "timeout") for call in whole} == {"HEALTHY_WITHIN"}, module.__name__


def test_restore_and_up_wait_as_long() -> None:
    assert restore._HEALTHY_WITHIN == HEALTHY_WITHIN
    assert up.WAIT_SECONDS == HEALTHY_WITHIN


def test_deploys_restart_of_langfuse_web_waits_for_its_health_check() -> None:
    """Before the health check, a running container was enough; now it must answer, after its own start."""
    restart = [
        call for call in _waiting_ups(deploy)
        if any(k.arg == "services" and ast.unparse(k.value) == "['langfuse-web']" for k in call.keywords)
    ]
    assert len(restart) == 1
    assert int(_keyword(restart[0], "timeout")) >= 180
