"""One Mac running the server and the models.

The containers get Docker Desktop's VM, not the Mac, and the models get what that VM and a slack leave of the
Mac's memory.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from faden_cli.core import sysinfo, tune
from faden_cli.core.env_gen import read_env_file
from faden_cli.core.sysinfo import SystemInfo, calculate_tune_profile

GIB = 1024**3
KEY = "FADEN_BACKEND_MODEL_MEMORY_BYTES"
ROOT = Path(__file__).resolve().parents[2]


def _mac(
    ram_gib: int = 64, docker_gib: int | None = 12, cpus: int | None = 8, *, silicon: bool = True,
) -> SystemInfo:
    return SystemInfo(
        physical_cores=16, logical_cores=16, total_ram_bytes=ram_gib * GIB,
        docker_ram_bytes=docker_gib * GIB if docker_gib else None, docker_cpus=cpus, apple_silicon=silicon,
    )


def _docker(
    monkeypatch: pytest.MonkeyPatch, stdout: str = "", code: int = 0, raises: Exception | None = None,
) -> None:
    def fake_run(cmd: list[str], **kw: Any) -> Any:
        assert kw["timeout"] <= 10
        if raises:
            raise raises
        return subprocess.CompletedProcess(cmd, code, stdout, "")

    monkeypatch.setattr(sysinfo.shutil, "which", lambda _n: "/usr/local/bin/docker")
    monkeypatch.setattr(sysinfo.subprocess, "run", fake_run)


def _platform(monkeypatch: pytest.MonkeyPatch, system: str, machine: str = "arm64") -> None:
    monkeypatch.setattr(sysinfo.platform, "system", lambda: system)
    monkeypatch.setattr(sysinfo.platform, "machine", lambda: machine)


def test_on_a_mac_docker_says_what_the_containers_get(monkeypatch: pytest.MonkeyPatch) -> None:
    _platform(monkeypatch, "Darwin")
    _docker(monkeypatch, f"{12 * GIB} 8\n")
    found = sysinfo.detect_system()
    assert (found.docker_ram_bytes, found.docker_cpus, found.apple_silicon) == (12 * GIB, 8, True)


@pytest.mark.parametrize(
    "answer",
    [
        {"code": 1, "stdout": f"{GIB} 8"},
        {"stdout": "Cannot connect to the Docker daemon"},
        {"stdout": "0 0"},
        {"stdout": ""},
        {"raises": subprocess.TimeoutExpired("docker", 5)},
        {"raises": OSError("gone")},
    ],
)
def test_a_docker_that_does_not_answer_is_unknown(
    monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any],
) -> None:
    _platform(monkeypatch, "Darwin")
    _docker(monkeypatch, **answer)
    assert sysinfo.docker_desktop_resources() is None
    assert sysinfo.detect_system().docker_ram_bytes is None


def test_a_mac_without_docker_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    _platform(monkeypatch, "Darwin")
    monkeypatch.setattr(sysinfo.shutil, "which", lambda _n: None)
    assert sysinfo.docker_desktop_resources() is None


def test_linux_never_asks_docker_and_sizes_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    _platform(monkeypatch, "Linux", "aarch64")
    monkeypatch.setattr(sysinfo.subprocess, "run", lambda *_a, **_k: pytest.fail("docker asked on Linux"))
    found = sysinfo.detect_system()
    assert (found.docker_ram_bytes, found.docker_cpus, found.apple_silicon) == (None, None, False)
    assert KEY not in calculate_tune_profile("prod", system=found).to_env_dict()


def test_a_translated_shell_is_still_apple_silicon(monkeypatch: pytest.MonkeyPatch) -> None:
    _platform(monkeypatch, "Darwin", "x86_64")
    _docker(monkeypatch, "1\n")
    assert sysinfo.apple_silicon()
    _docker(monkeypatch, code=1)
    assert not sysinfo.apple_silicon()


def test_the_stack_is_sized_in_dockers_memory_and_cpus() -> None:
    tp = calculate_tune_profile("prod", system=_mac(), resource_pct=0.5)
    inside = calculate_tune_profile("prod", system=SystemInfo(8, 8, 12 * GIB), resource_pct=0.5)
    assert tp.memory_budget_mb == inside.memory_budget_mb
    assert tp.budget_cores == 4  # half of Docker's 8, not of the Mac's 16
    assert tp.system.total_ram_bytes == 64 * GIB  # still the Mac's own
    assert calculate_tune_profile("prod", system=_mac(cpus=64), resource_pct=0.5).budget_cores == 8


@pytest.mark.parametrize(("ram", "slack"), [(36, 3), (47, 3), (48, 4), (95, 4), (96, 6), (128, 6)])
def test_the_models_get_what_docker_and_the_slack_leave(ram: int, slack: int) -> None:
    env = calculate_tune_profile("prod", system=_mac(ram, docker_gib=12)).to_env_dict()
    assert env[KEY] == str(ram * GIB * 81 // 100 - 12 * GIB - slack * GIB)


def test_the_models_budget_is_never_negative() -> None:
    assert calculate_tune_profile("prod", system=_mac(16, docker_gib=14)).to_env_dict()[KEY] == "0"


@pytest.mark.parametrize("system", [_mac(silicon=False), _mac(docker_gib=None)])
def test_no_models_budget_without_apple_silicon_and_dockers_memory(system: SystemInfo) -> None:
    assert KEY not in calculate_tune_profile("prod", system=system).to_env_dict()


def test_the_slack_is_the_backends() -> None:
    """The CLI cannot import the backend: read its figures and its function from the file."""
    source = (ROOT / "backend/faden_backend/services/marketplace/fit.py").read_text(encoding="utf-8")
    wanted = [
        node for node in ast.parse(source).body
        if (isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "METAL_RESERVE_BYTES")
        or (isinstance(node, ast.FunctionDef) and node.name == "metal_reserve_bytes")
    ]
    assert len(wanted) == 2
    theirs: dict[str, Any] = {"GIB": GIB}
    exec(compile(ast.Module(body=wanted, type_ignores=[]), "fit.py", "exec"), theirs)  # noqa: S102
    assert sysinfo.METAL_RESERVE_BYTES == theirs["METAL_RESERVE_BYTES"]
    for gib in range(16, 257):
        assert sysinfo.metal_reserve_bytes(gib * GIB) == theirs["metal_reserve_bytes"](gib * GIB), gib


def _env(tmp_path: Path, text: str = "FADEN_BACKEND_ENVIRONMENT=prod\n") -> Path:
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


def _tune(monkeypatch: pytest.MonkeyPatch, system: SystemInfo) -> None:
    monkeypatch.setattr(tune, "detect_system", lambda: system)
    monkeypatch.setattr(tune, "unified_memory_gpu", lambda: False)
    monkeypatch.setattr(tune.console, "_width", 200)


def test_tune_says_the_limit_and_what_is_left_for_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _tune(monkeypatch, _mac())
    path = _env(tmp_path)
    tune.tune_env(path)
    out = " ".join(capsys.readouterr().out.split())
    assert "Docker Desktop's memory limit: 12.0 GB" in out
    assert "Left for models on this Mac: 35.8 GB" in out
    assert "Settings > Resources" not in out
    assert read_env_file(path)[KEY] == str(64 * GIB * 81 // 100 - 16 * GIB)


def test_a_stack_that_does_not_fit_is_told_where_to_raise_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _tune(monkeypatch, _mac(docker_gib=3))
    tune.tune_env(_env(tmp_path), dry_run=True)
    out = " ".join(capsys.readouterr().out.split())
    assert "Settings > Resources" in out
    assert "This host is" not in out


def test_a_docker_that_is_off_keeps_the_last_figure_and_another_host_drops_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _env(tmp_path, f"{KEY}=123\n")
    _tune(monkeypatch, _mac(docker_gib=None))
    tune.tune_env(path)
    assert read_env_file(path)[KEY] == "123"
    _tune(monkeypatch, SystemInfo(16, 16, 64 * GIB))  # restored on a Linux server
    tune.tune_env(path)
    assert KEY not in read_env_file(path)


@pytest.mark.parametrize("service", ["faden-backend", "faden-backend-worker"])
def test_both_settings_reach_the_backend(service: str) -> None:
    compose = yaml.safe_load((ROOT / "shared/docker-compose.yaml").read_text(encoding="utf-8"))
    spec = compose["services"][service]
    assert spec["environment"]["FADEN_BACKEND_THIS_HOST_ADDRESS"] == "host.docker.internal"
    assert spec["environment"][KEY] == "${FADEN_BACKEND_MODEL_MEMORY_BYTES:-}"
    assert "host.docker.internal:host-gateway" in spec["extra_hosts"]


def test_dockers_default_limit_does_not_hold_marks_and_a_local_pii_model() -> None:
    """Measured on a Mac: with Docker Desktop at 8 GB the PII service was killed over and over; at 12 GB it fits."""
    def short(docker_gib: int, *modules: str) -> int:
        return calculate_tune_profile(
            "prod", system=_mac(docker_gib=docker_gib), modules=frozenset(modules), pii_backend="gliner-onnx",
        ).memory_short_mb

    assert short(8, "provenance") == 0
    assert short(8, "provenance", "pii") > 0
    assert short(12, "provenance", "pii", "mcp", "skills") == 0
