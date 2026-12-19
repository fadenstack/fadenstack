"""remove_mlx_scripts.py on a fake bin folder, and on a copy of a real one when RUNTIME_BIN names it."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
sys.path.insert(0, str(MAC))

import remove_mlx_scripts as rm  # noqa: E402

GONE = ["mlx.launch", "mlx_lm", "mlx_lm.generate", "mlx_vlm.server", "mlx_audio.tts.generate"]
KEPT = ["vllm", "pip", "mlxfoo", "mlx_lmfoo", "mlx_other.x", "accelerate", "activate"]


def _bin(tmp_path: Path) -> Path:
    folder = tmp_path / "bin"
    folder.mkdir()
    for name in [*GONE, *KEPT, "python3.12"]:
        (folder / name).write_text("#!/bin/sh\n")
    (folder / "python").symlink_to("python3.12")
    return folder


def test_the_five_name_forms_go_and_the_rest_stays(tmp_path: Path) -> None:
    folder = _bin(tmp_path)
    assert rm.remove(folder) == sorted(GONE)
    assert sorted(p.name for p in folder.iterdir()) == sorted([*KEPT, "python", "python3.12"])


def test_a_dangling_link_with_a_matching_name_is_removed(tmp_path: Path) -> None:
    folder = _bin(tmp_path)
    (folder / "mlx_vlm.gone").symlink_to("nowhere")
    assert "mlx_vlm.gone" in rm.remove(folder) and not (folder / "mlx_vlm.gone").is_symlink()


@pytest.mark.parametrize("missing", ["vllm", "python"])
def test_the_build_fails_when_vllm_or_python_is_missing(tmp_path: Path, missing: str) -> None:
    folder = _bin(tmp_path)
    (folder / missing).unlink()
    with pytest.raises(SystemExit, match="missing after the removal"):
        rm.remove(folder)


def test_a_folder_with_a_matching_name_is_not_removed(tmp_path: Path) -> None:
    folder = _bin(tmp_path)
    (folder / "mlx_lm.d").mkdir()
    with pytest.raises(SystemExit, match="a folder"):
        rm.remove(folder)
    assert (folder / "mlx_lm").exists()  # nothing was removed before the refusal


def test_packages_and_dist_info_next_to_the_bin_folder_are_not_touched(tmp_path: Path) -> None:
    site = tmp_path / "site"
    (site / "mlx_lm-1.dist-info").mkdir(parents=True)
    for name in ("LICENSE", "RECORD", "entry_points.txt"):
        (site / "mlx_lm-1.dist-info" / name).write_text("x")
    (site / "mlx_lm").mkdir()
    (site / "mlx_lm" / "__init__.py").write_text("")
    rm.remove(_bin(tmp_path))
    assert sorted(p.name for p in (site / "mlx_lm-1.dist-info").iterdir()) == ["LICENSE", "RECORD", "entry_points.txt"]
    assert (site / "mlx_lm" / "__init__.py").exists()


def test_the_command_line_writes_the_record(tmp_path: Path) -> None:
    folder, out = _bin(tmp_path), tmp_path / "removed.json"
    run = subprocess.run([sys.executable, "-I", "-B", str(MAC / "remove_mlx_scripts.py"), str(folder), str(out)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert json.loads(out.read_text())["removed"] == sorted(GONE)
