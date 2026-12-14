#!/usr/bin/env python3
"""Check release artifacts for the Mac runtime."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

MAC_PRODUCT = "pkg:oci/mac-runtime-arm64?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"
SYFT_VERSION = ""
GRYPE_VERSION = ""
PACKAGE_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
PACKAGE_VERSION = r"[A-Za-z0-9][A-Za-z0-9.!+_-]*"
WHEEL_VERSION = r"[A-Za-z0-9][A-Za-z0-9.!+_]*"
WHEEL_TAG = r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*"
LOCK_PIN = re.compile(rf"({PACKAGE_NAME})==({PACKAGE_VERSION})")
# The mirror reference uses the lock format checked by fetch_deps.py.
LOCK_WHEEL_PIN = re.compile(
    rf"({PACKAGE_NAME}) @ file://@WHEELS@/"
    rf"([A-Za-z0-9](?:[A-Za-z0-9._]*[A-Za-z0-9])?)-({WHEEL_VERSION})"
    rf"(?:-[0-9][A-Za-z0-9_]*)?(?:-{WHEEL_TAG}){{3}}\.whl"
)
LOCK_HASH = re.compile(r"--hash=[A-Za-z0-9_]+:[A-Fa-f0-9]+")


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
        severity = str(vulnerability.get("severity", "Unknown"))
        finding_ids = {vulnerability["id"]}
        finding_ids.update(related["id"] for related in match.get("relatedVulnerabilities", []))
        covered = any(_covers(statement, finding_ids, artifact.get("purl")) for statement in statements)
        coverage = "covered" if covered else "not covered"
        print(f"{vulnerability['id']} {severity} {artifact['name']} {artifact['version']} {coverage}")
        if not covered and severity.casefold() not in {"negligible", "low", "medium"}:
            blocked = True
    return int(blocked)


def _package_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lock_pin(line: str) -> tuple[str, str] | None:
    pin = LOCK_PIN.fullmatch(line)
    if pin:
        return pin[1], pin[2]
    wheel = LOCK_WHEEL_PIN.fullmatch(line)
    if wheel:
        name, distribution, version = wheel.groups()
        if _package_name(name) == _package_name(distribution):
            return name, version
    return None


def _check_sbom(sbom: Path, lock: Path) -> int:
    document = _read_json(sbom)
    if document.get("bomFormat") != "CycloneDX" or document.get("specVersion") != "1.6":
        print("Expected CycloneDX 1.6")
        return 1
    components = {(_package_name(item["name"]), item["version"]) for item in document.get("components", [])}
    required = set()
    for line_number, raw_line in enumerate(lock.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removesuffix(" \\").rstrip()
        if LOCK_HASH.fullmatch(line):
            continue
        pin = _lock_pin(line)
        if pin is None:
            print(f"{lock.name}:{line_number}: expected a name==version pin, a matching mirrored wheel pin or a hash")
            return 1
        required.add(pin)
    if not required:
        print(f"{lock.name}:1: expected at least one package pin")
        return 1
    missing = {(name, version) for name, version in required if (_package_name(name), version) not in components}
    for name, version in sorted(missing):
        print(f"Missing: {name}=={version}")
    return int(bool(missing))


def _run_tool(name: str, executable: str, pin: str, arguments: list[str], output: Path) -> int:
    output.unlink(missing_ok=True)
    if not pin:
        print(f"{name.upper()}_VERSION is empty", file=sys.stderr)
        return 1
    version = subprocess.run([executable, "version", "-o", "json"], stdout=subprocess.PIPE, check=False)
    if version.returncode:
        return version.returncode
    reported = json.loads(version.stdout)["version"]
    if reported != pin:
        print(f"Expected {name} {pin}, found {reported}", file=sys.stderr)
        return 1
    result = subprocess.run([executable, *arguments], stdout=subprocess.PIPE, check=False)
    if result.returncode == 0:
        try:
            output.write_bytes(result.stdout)
        except OSError:
            output.unlink(missing_ok=True)
            raise
    return result.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    gate = commands.add_parser("gate", help="check the Grype findings against OpenVEX")
    gate.add_argument("report", type=Path)
    gate.add_argument("vex_dir", type=Path)
    check_sbom = commands.add_parser("check-sbom", help="check the SBOM against the runtime lock")
    check_sbom.add_argument("sbom", type=Path)
    check_sbom.add_argument("lock", type=Path)
    sbom = commands.add_parser("sbom", help="generate a CycloneDX 1.6 SBOM with Syft")
    sbom.add_argument("runtime_dir")
    sbom.add_argument("output", type=Path)
    sbom.add_argument("--syft", default="syft")
    scan = commands.add_parser("scan", help="scan the SBOM with Grype")
    scan.add_argument("sbom")
    scan.add_argument("output", type=Path)
    scan.add_argument("--grype", default="grype")
    args = parser.parse_args()
    if args.command == "check-sbom":
        return _check_sbom(args.sbom, args.lock)
    if args.command == "sbom":
        return _run_tool("syft", args.syft, SYFT_VERSION,
                         ["scan", f"dir:{args.runtime_dir}", "-o", "cyclonedx-json@1.6"], args.output)
    if args.command == "scan":
        return _run_tool("grype", args.grype, GRYPE_VERSION,
                         [f"sbom:{args.sbom}", "-o", "json"], args.output)
    return _gate(args.report, args.vex_dir)


if __name__ == "__main__":
    raise SystemExit(main())
