"""Step E5h: twelve packages are left out of the Mac runtime (left-out-packages.json). The lock names none of them
and the smoke check fails when one is in the built tree."""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

MAC = Path(__file__).resolve().parents[1] / "mac"
LISTING = MAC / "left-out-packages.json"

NAMES = {
    "pyarrow": "26.0.1", "datasets": "5.2.0", "pandas": "3.1.2", "fastar": "0.12.0", "fastapi-cloud-cli": "0.29.2",
    "rignore": "0.8.1", "agent-detector": "2.0.0", "detect-installer": "0.2.1", "sentry-sdk": "3.1.0",
    "multiprocess": "0.70.19", "python-dateutil": "4.0.0", "xxhash": "4.1.0",
}


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_left_out_e5h", MAC / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


smoke = _load("smoke_inputs")


def _packages() -> list[dict]:
    return json.loads(LISTING.read_text(encoding="utf-8"))["packages"]


def _site(tmp_path: Path) -> Path:
    site = tmp_path / "venv/lib/python3.12/site-packages"
    site.mkdir(parents=True)
    (tmp_path / "venv/bin").mkdir()
    (site / "tzdata-2026.6.dist-info").mkdir()
    (site / "tzdata").mkdir()
    return site


def test_the_list_is_exactly_the_twelve_with_their_versions_and_reasons() -> None:
    packages = _packages()
    assert {p["name"]: p["version"] for p in packages} == NAMES
    assert len(packages) == 12
    for package in packages:
        assert package["reason"] and package["top_level"], package["name"]
        assert "tzdata" not in package["name"]


def test_the_lock_names_none_of_them() -> None:
    names = set()
    for line in (MAC / "requirements-lock.txt").read_text(encoding="utf-8").splitlines():
        found = re.match(r"^([A-Za-z0-9_.-]+)==", line)
        if found:
            names.add(re.sub(r"[-_.]+", "-", found.group(1)).lower())
    assert not names & set(NAMES)
    assert "tzdata" in names


def test_the_smoke_check_passes_on_a_tree_without_them(tmp_path) -> None:
    assert smoke.left_out_packages(_site(tmp_path)) == []


def test_the_smoke_check_catches_a_planted_dist_info(tmp_path) -> None:
    site = _site(tmp_path)
    (site / "python_dateutil-4.0.0.dist-info").mkdir()
    problems = smoke.left_out_packages(site)
    assert problems == ["python_dateutil-4.0.0.dist-info is in the tree; python-dateutil must not be installed"]


def test_the_smoke_check_catches_a_planted_top_level_folder_and_module(tmp_path) -> None:
    site = _site(tmp_path)
    (site / "pyarrow").mkdir()
    (site / "xxhash.py").write_text("")
    (site / "_multiprocess").mkdir()
    problems = smoke.left_out_packages(site)
    assert any(line.startswith("pyarrow is in site-packages") and "pyarrow, which" in line for line in problems)
    assert any(line.startswith("xxhash.py") for line in problems)
    assert any(line.startswith("_multiprocess") for line in problems)
    assert len(problems) == 3


def test_the_smoke_check_catches_a_planted_script_and_one_the_record_names(tmp_path) -> None:
    site = _site(tmp_path)
    (site.parents[2] / "bin" / "datasets-cli").write_text("")
    assert smoke.left_out_packages(site) == ["bin/datasets-cli is in the venv; it belongs to datasets, which must not be installed"]
    info = site / "fastar-0.12.0.dist-info"
    info.mkdir()
    (info / "RECORD").write_text("fastar/__init__.py,sha256=x,1\n../../../bin/fastar-tool,,\nfastar-0.12.0.dist-info/RECORD,,\n")
    (site / "fastar").mkdir()
    (site.parents[2] / "bin" / "fastar-tool").write_text("")
    problems = smoke.left_out_packages(site)
    assert any("fastar-0.12.0.dist-info is in the tree" in line for line in problems)
    assert any(line.startswith("fastar is in site-packages") for line in problems)
    assert any(line.startswith("bin/fastar-tool") for line in problems)


def test_the_check_is_one_of_the_smoke_checks() -> None:
    assert any("left-out-packages.json" in label for label, _ in smoke.CHECKS)
