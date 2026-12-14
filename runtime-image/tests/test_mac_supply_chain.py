"""Fixture-based checks of the Mac runtime release commands."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
PURL = "pkg:pypi/example@1.2"
MAC_PRODUCT = "pkg:oci/mac-runtime-arm64?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"
OTHER_PRODUCT = "pkg:oci/frontend?repository_url=ghcr.io/fadenstack/frontend"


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


def _gate(tmp_path: Path, finding: dict, statement: dict | None = None) -> subprocess.CompletedProcess:
    vex = tmp_path / "vex"
    vex.mkdir()
    if statement is not None:
        _write_json(vex / "openvex.json", {
            "@context": "https://openvex.dev/ns/v0.2.0",
            "@id": "https://example.com/vex",
            "author": "Example",
            "timestamp": "2026-01-01T00:00:00Z",
            "version": 1,
            "statements": [statement],
        })
    report = _write_json(tmp_path / "scan.json", {"matches": [finding]})
    return _run("gate", report, vex)


def test_uncovered_high_fails(tmp_path: Path) -> None:
    result = _gate(tmp_path, _finding("High"))

    assert result.returncode == 1
    assert result.stdout.splitlines() == ["GHSA-xxxx-xxxx-xxxx High example 1.2 not covered"]


@pytest.mark.parametrize(
    ("product", "status", "subcomponent", "exit_code", "coverage"),
    [
        (MAC_PRODUCT, "not_affected", PURL, 0, "covered"),
        (MAC_PRODUCT, "fixed", None, 0, "covered"),
        (OTHER_PRODUCT, "not_affected", PURL, 1, "not covered"),
        (MAC_PRODUCT, "affected", PURL, 1, "not covered"),
        (MAC_PRODUCT, "under_investigation", PURL, 1, "not covered"),
        (MAC_PRODUCT, "not_affected", "pkg:pypi/other@1.2", 1, "not covered"),
    ],
)
def test_vex_covers_only_applicable_findings(
    tmp_path: Path, product: str, status: str, subcomponent: str | None, exit_code: int, coverage: str,
) -> None:
    target = {"@id": product}
    if subcomponent is not None:
        target["subcomponents"] = [{"@id": subcomponent}]
    statement = {
        "vulnerability": {"name": "GHSA-xxxx-xxxx-xxxx"},
        "products": [target],
        "status": status,
    }
    if status == "not_affected":
        statement["justification"] = "component_not_present"
    if status == "affected":
        statement["action_statement"] = "Update the affected package."

    result = _gate(tmp_path, _finding("High"), statement)

    assert result.returncode == exit_code
    assert result.stdout.splitlines() == [f"GHSA-xxxx-xxxx-xxxx High example 1.2 {coverage}"]
