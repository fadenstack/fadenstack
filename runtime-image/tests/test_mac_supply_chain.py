"""Fixture-based checks of the Mac runtime release commands."""

import json
import subprocess
import sys
from pathlib import Path

MAC = Path(__file__).resolve().parents[1] / "mac"
PURL = "pkg:pypi/example@1.2"


def _run(*args: object) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(MAC / "supply_chain.py"), *map(str, args)],
        capture_output=True,
        text=True,
        check=False,
    )


def _write_json(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _finding(severity: str) -> dict:
    return {
        "vulnerability": {"id": "GHSA-xxxx-xxxx-xxxx", "severity": severity},
        "relatedVulnerabilities": [],
        "artifact": {"name": "example", "version": "1.2", "purl": PURL},
    }


def _gate(tmp_path: Path, finding: dict) -> subprocess.CompletedProcess:
    vex = tmp_path / "vex"
    vex.mkdir(exist_ok=True)
    report = _write_json(tmp_path / "scan.json", {"matches": [finding]})
    return _run("gate", report, vex)


def test_uncovered_high_fails(tmp_path: Path) -> None:
    result = _gate(tmp_path, _finding("High"))

    assert result.returncode == 1
    assert result.stdout.splitlines() == ["GHSA-xxxx-xxxx-xxxx High example 1.2 not covered"]
