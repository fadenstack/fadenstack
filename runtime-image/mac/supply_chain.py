#!/usr/bin/env python3
"""Check release artifacts for the Mac runtime."""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

MAC_PRODUCT = "pkg:oci/mac-runtime-arm64?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"
SYFT_VERSION = "1.57.2"
OSV_SCANNER_VERSION = "2.7.1"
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


def _covers(statement: dict, finding_ids: set[str], purls: set[str]) -> bool:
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
            subcomponent["@id"] in purls for subcomponent in product["subcomponents"]
        ):
            return True
    return False


def _severity(group: dict, records: list[dict]) -> str:
    labels = [
        str(record["database_specific"]["severity"])
        for record in records
        if "severity" in (record.get("database_specific") or {})
    ]
    limits = {"negligible": 0.0, "low": 0.1, "medium": 4.0, "high": 7.0, "critical": 9.0}
    try:
        score = float(group["max_severity"])
    except (KeyError, TypeError, ValueError):
        score = None
    if score is not None and 0 <= score <= 10:
        labels.append(next(label.title() for label in reversed(limits) if score >= limits[label]))
    return max(labels, key=lambda label: limits.get(label.casefold(), 11), default="Unknown")


def _gate(reports: list[Path], vex: Path) -> int:
    paths = sorted(vex.glob("*.json")) if vex.is_dir() else [vex]
    statements = [statement for path in paths for statement in _read_json(path)["statements"]]
    blocked = False
    for report in reports:
        for result in _read_json(report)["results"]:
            for entry in result["packages"]:
                package = entry["package"]
                purls = {package.get("purl", ""), *package.get("sbom_purls", [])} - {""}
                records = {record["id"]: record for record in entry.get("vulnerabilities") or []}
                groups = entry.get("groups") or []
                grouped_ids = {vid for group in groups for vid in group["ids"]}
                for group in [*groups, *({"ids": [vid]} for vid in records if vid not in grouped_ids)]:
                    ids = group["ids"]
                    members = [records[vid] for vid in ids if vid in records]
                    finding_ids = set(ids) | set(group.get("aliases") or [])
                    finding_ids.update(alias for record in members for alias in record.get("aliases") or [])
                    severity = _severity(group, members)
                    covered = any(_covers(statement, finding_ids, purls) for statement in statements)
                    coverage = "covered" if covered else "not covered"
                    print(f"{ids[0]} {severity} {package['name']} {package['version']} {coverage}")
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


def _check_version(name: str, executable: str, pin: str) -> int:
    if not pin:
        constant = name.upper().replace("-", "_") + "_VERSION"
        print(f"{constant} is empty", file=sys.stderr)
        return 1
    version_args = ["version", "-o", "json"] if name == "syft" else ["--version"]
    version = subprocess.run([executable, *version_args], capture_output=True, text=True, check=False)
    if version.returncode:
        print(version.stderr, end="", file=sys.stderr)
        return version.returncode
    if name == "syft":
        reported = json.loads(version.stdout)["version"]
    else:
        match = re.search(r"^osv-scanner version: v?(\S+)\s*$", version.stdout, re.MULTILINE)
        reported = match[1] if match else "unrecognised version"
    if reported != pin:
        print(f"Expected {name} {pin}, found {reported}", file=sys.stderr)
        return 1
    return 0


def _sbom(executable: str, runtime_dir: str, output: Path) -> int:
    output.unlink(missing_ok=True)
    status = _check_version("syft", executable, SYFT_VERSION)
    if status:
        return status
    arguments = ["scan", f"dir:{runtime_dir}", "-o", "cyclonedx-json@1.6"]
    result = subprocess.run([executable, *arguments], stdout=subprocess.PIPE, check=False)
    if result.returncode == 0:
        try:
            output.write_bytes(result.stdout)
        except OSError:
            output.unlink(missing_ok=True)
            raise
    return result.returncode


def _osv_scan(executable: str, sbom: str, output: Path) -> int:
    output.unlink(missing_ok=True)
    status = _check_version("osv-scanner", executable, OSV_SCANNER_VERSION)
    if status:
        return status
    result = subprocess.run(
        [executable, "scan", "source", "-L", sbom, "--format", "json", "--output-file", str(output)],
        check=False,
    )
    # osv-scanner exits 1 when it reports findings. finish checks the marker results.
    if result.returncode not in {0, 1} or not output.is_file():
        output.unlink(missing_ok=True)
        return result.returncode or 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    gate = commands.add_parser("gate", help="check the OSV findings against OpenVEX")
    gate.add_argument("reports", type=Path, nargs="+")
    gate.add_argument("--vex", type=Path, required=True)
    check_sbom = commands.add_parser("check-sbom", help="check the SBOM against the runtime lock")
    check_sbom.add_argument("sbom", type=Path)
    check_sbom.add_argument("lock", type=Path)
    sbom = commands.add_parser("sbom", help="generate a CycloneDX 1.6 SBOM with Syft")
    sbom.add_argument("runtime_dir")
    sbom.add_argument("output", type=Path)
    sbom.add_argument("--syft", default="syft")
    scan = commands.add_parser("osv-scan", help="scan the prepared SBOM with osv-scanner")
    scan.add_argument("sbom")
    scan.add_argument("output", type=Path)
    scan.add_argument("--osv-scanner", default="osv-scanner")
    args = parser.parse_args()
    if args.command == "check-sbom":
        return _check_sbom(args.sbom, args.lock)
    if args.command == "sbom":
        return _sbom(args.syft, args.runtime_dir, args.output)
    if args.command == "osv-scan":
        return _osv_scan(args.osv_scanner, args.sbom, args.output)
    return _gate(args.reports, args.vex)


if __name__ == "__main__":
    raise SystemExit(main())
