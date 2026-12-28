"""A host whose GPU uses the host's memory (one DGX Spark running server and models): size the stack for what
the models leave, not for all of the memory."""

from __future__ import annotations

from pathlib import Path

import pytest

from faden_cli.core import detect, tune
from faden_cli.core.env_gen import read_env_file
from faden_cli.core.sysinfo import SystemInfo, calculate_tune_profile

GB10 = SystemInfo(physical_cores=20, logical_cores=20, total_ram_bytes=128 * 1024**3)


def test_the_models_share_comes_off_the_budget() -> None:
    whole = calculate_tune_profile("prod", system=GB10)
    shared = calculate_tune_profile("prod", system=GB10, model_reserve_pct=0.7)
    assert shared.model_reserve_mb == int(128 * 1024 * 0.7)
    assert whole.memory_budget_mb - shared.memory_budget_mb == shared.model_reserve_mb
    assert shared.memory_short_mb == 0  # the stack still fits in what the models leave
    assert shared.to_env_dict()["FADEN_TUNE_MODEL_RESERVE_PCT"] == "0.7"


def test_the_share_is_bounded() -> None:
    assert calculate_tune_profile("prod", system=GB10, model_reserve_pct=5).model_reserve_pct == 0.9
    assert calculate_tune_profile("prod", system=GB10, model_reserve_pct=-1).model_reserve_pct == 0.0


def test_a_small_host_with_most_memory_for_models_is_told_it_is_short() -> None:
    small = SystemInfo(physical_cores=4, logical_cores=8, total_ram_bytes=8 * 1024**3)
    assert calculate_tune_profile("prod", system=small, model_reserve_pct=0.9, modules={"pii"}).memory_short_mb > 0


def _env(tmp_path: Path, text: str = "FADEN_BACKEND_ENVIRONMENT=prod\n") -> Path:
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


def test_a_unified_memory_host_keeps_seventy_percent_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tune, "detect_system", lambda: GB10)
    monkeypatch.setattr(tune, "unified_memory_gpu", lambda: True)
    path = _env(tmp_path)
    assert tune.tune_env(path).model_reserve_pct == 0.7
    assert read_env_file(path)["FADEN_TUNE_MODEL_RESERVE_PCT"] == "0.7"


def test_other_hosts_keep_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tune, "detect_system", lambda: GB10)
    monkeypatch.setattr(tune, "unified_memory_gpu", lambda: False)
    assert tune.tune_env(_env(tmp_path)).model_reserve_pct == 0.0


def test_the_chosen_share_holds_through_the_next_deploy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``faden tune --model-reserve-pct 0.5`` holds; so does 0 on a unified-memory host."""
    monkeypatch.setattr(tune, "detect_system", lambda: GB10)
    monkeypatch.setattr(tune, "unified_memory_gpu", lambda: True)
    path = _env(tmp_path)
    tune.tune_env(path, model_reserve_pct=0.5)
    assert tune.tune_env(path).model_reserve_pct == 0.5
    tune.tune_env(path, model_reserve_pct=0.0)
    assert tune.tune_env(path).model_reserve_pct == 0.0


def test_a_broken_value_falls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tune, "detect_system", lambda: GB10)
    monkeypatch.setattr(tune, "unified_memory_gpu", lambda: True)
    assert tune.tune_env(_env(tmp_path, "FADEN_TUNE_MODEL_RESERVE_PCT=lots\n")).model_reserve_pct == 0.7
    assert tune.tune_env(_env(tmp_path, "FADEN_TUNE_MODEL_RESERVE_PCT=0.95\n")).model_reserve_pct == 0.7


@pytest.mark.parametrize(("memory", "unified"), [("[N/A]", True), ("24576", False)])
def test_the_nvidia_collector_marks_a_device_without_memory_of_its_own(
    monkeypatch: pytest.MonkeyPatch, memory: str, unified: bool,
) -> None:
    """nvidia-smi on a GB10: ``0, NVIDIA GB10, [N/A], 580.178.04``."""
    def fake_run(cmd: list[str], **_kw: object) -> object:
        out = f"0, NVIDIA GB10, {memory}, 580.178.04\n" if "--query-gpu" in " ".join(cmd) else "CUDA Version: 13.0"
        return type("P", (), {"returncode": 0, "stdout": out})()

    monkeypatch.setattr(detect.shutil, "which", lambda name: "nvidia-smi" if name == "nvidia-smi" else None)
    monkeypatch.setattr(detect, "_run", fake_run)
    (device,) = detect.detect_gpu().devices
    assert device.unified_memory is unified
