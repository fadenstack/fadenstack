#!/usr/bin/env python3
"""Check release artifacts for the Mac runtime."""

import argparse
import json
import re
from pathlib import Path

MAC_PRODUCT = "pkg:oci/mac-runtime-arm64?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _covers(statement: dict, finding_ids: set[str], purl: str | None) -> bool:
    if statement["status"] not in {"not_affected", "fixed"}:
        return False
    vulnerability = statement["vulnerability"]
    statement_ids = {vulnerability["name"], *vulnerability.get("aliases", [])}
    if statement_ids.isdisjoint(finding_ids):
        return False
    for product in statement["products"]:
        if product["@id"] != MAC_PRODUCT:
            continue
        if "subcomponents" not in product or any(
            subcomponent["@id"] == purl for subcomponent in product["subcomponents"]
        ):
            return True
    return False


def _gate(report: Path, vex_dir: Path) -> int:
    statements = [
        statement
        for path in sorted(vex_dir.glob("*.json"))
        for statement in _read_json(path)["statements"]
    ]
    blocked = False
    for match in _read_json(report)["matches"]:
        vulnerability = match["vulnerability"]
        artifact = match["artifact"]
        severity = vulnerability["severity"]
        finding_ids = {vulnerability["id"]}
        finding_ids.update(related["id"] for related in match.get("relatedVulnerabilities", []))
        covered = any(_covers(statement, finding_ids, artifact.get("purl")) for statement in statements)
        coverage = "covered" if covered else "not covered"
        print(f"{vulnerability['id']} {severity} {artifact['name']} {artifact['version']} {coverage}")
        if not covered and severity in {"High", "Critical"}:
            blocked = True
    return int(blocked)


def _package_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _check_sbom(sbom: Path, lock: Path) -> int:
    document = _read_json(sbom)
    if document.get("bomFormat") != "CycloneDX" or document.get("specVersion") != "1.6":
        print("Expected CycloneDX 1.6")
        return 1
    components = {(_package_name(item["name"]), item["version"]) for item in document.get("components", [])}
    required = {
        tuple(line.strip().split()[0].split("==", 1))
        for line in lock.read_text(encoding="utf-8").splitlines()
        if "==" in line and not line.lstrip().startswith("#")
    }
    missing = {(name, version) for name, version in required if (_package_name(name), version) not in components}
    for name, version in sorted(missing):
        print(f"Missing: {name}=={version}")
    return int(bool(missing))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    gate = commands.add_parser("gate", help="check the Grype findings against OpenVEX")
    gate.add_argument("report", type=Path)
    gate.add_argument("vex_dir", type=Path)
    check_sbom = commands.add_parser("check-sbom", help="check the SBOM against the runtime lock")
    check_sbom.add_argument("sbom", type=Path)
    check_sbom.add_argument("lock", type=Path)
    args = parser.parse_args()
    if args.command == "check-sbom":
        return _check_sbom(args.sbom, args.lock)
    return _gate(args.report, args.vex_dir)


if __name__ == "__main__":
    raise SystemExit(main())
