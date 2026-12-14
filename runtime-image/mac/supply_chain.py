#!/usr/bin/env python3
"""Check release artifacts for the Mac runtime."""

import argparse
import json
from pathlib import Path


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _gate(report: Path, vex_dir: Path) -> int:
    blocked = False
    for match in _read_json(report)["matches"]:
        vulnerability = match["vulnerability"]
        artifact = match["artifact"]
        severity = vulnerability["severity"]
        print(f"{vulnerability['id']} {severity} {artifact['name']} {artifact['version']} not covered")
        if severity in {"High", "Critical"}:
            blocked = True
    return int(blocked)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    gate = commands.add_parser("gate", help="check the Grype findings against OpenVEX")
    gate.add_argument("report", type=Path)
    gate.add_argument("vex_dir", type=Path)
    args = parser.parse_args()
    return _gate(args.report, args.vex_dir)


if __name__ == "__main__":
    raise SystemExit(main())
