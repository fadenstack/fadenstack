"""The backend sends Prometheus's token: Prometheus's gate asks every request for it (shared/gate/bearer.conf).

Prometheus asks for no sign-in, and its lifecycle API reloads it (ASVS 5.0 V13.2.1). The backend queries it and
reloads it after every change to the scrape targets; both carry FADEN_PROMETHEUS_TOKEN.
"""

from __future__ import annotations

import io
import json
import urllib.request
from pathlib import Path
from typing import Any, Self

import pytest

from faden_backend.services.llm import monitoring
from faden_backend.services.llm.monitoring import MonitoringProvisioner

TOKEN = "prometheus-gate-token-for-the-test"  # noqa: S105 - not a secret


class _Answer(io.BytesIO):
    status = 200

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _provisioner(tmp_path: Path, token: str) -> MonitoringProvisioner:
    return MonitoringProvisioner(
        prom_url="http://prometheus:9090/",
        prom_token=token,
        targets_file=str(tmp_path / "targets.json"),
        dashboard_dir=str(tmp_path / "dashboards"),
        template_path=str(tmp_path / "template.json"),
    )


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[urllib.request.Request]:
    asked: list[urllib.request.Request] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> _Answer:
        asked.append(request)
        body: dict[str, Any] = {"status": "success", "data": {"result": [{"value": [0, "3"]}]}}
        return _Answer(json.dumps(body).encode())

    monkeypatch.setattr(monitoring.urllib.request, "urlopen", urlopen)
    return asked


def test_a_query_and_a_reload_carry_the_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _capture(monkeypatch)
    provisioner = _provisioner(tmp_path, f" {TOKEN} ")

    assert provisioner._prom_query_sync("up") == 3.0
    assert provisioner._prom_reload() is True

    assert [request.get_full_url() for request in asked] == [
        "http://prometheus:9090/api/v1/query?query=up",
        "http://prometheus:9090/-/reload",
    ]
    assert all(request.get_header("Authorization") == f"Bearer {TOKEN}" for request in asked)
    assert asked[1].get_method() == "POST"


def test_without_a_token_nothing_is_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bare Prometheus without the gate (development) takes requests without the header."""
    asked = _capture(monkeypatch)
    provisioner = _provisioner(tmp_path, "")

    provisioner._prom_query_sync("up")
    provisioner._prom_reload()

    assert [request.get_header("Authorization") for request in asked] == [None, None]
