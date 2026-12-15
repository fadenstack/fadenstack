"""Install the pinned Python archive and prepare the native Mac runtime."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import tarfile
import tempfile
from pathlib import Path


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checked_archive(archives: Path, pin: dict) -> Path:
    archive = archives / pin["file"]
    actual = sha256(archive)
    if actual != pin["sha256"]:
        raise SystemExit(f"{archive.name}: sha256 {actual}, pinned {pin['sha256']}; refusing it")
    return archive


def extract_archive(archive: Path, dest: Path) -> None:
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(dest, filter="data")


def unpack_python(archives: Path, pin: dict, dest: Path) -> Path:
    archive = checked_archive(archives, pin)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as work:
        extract_archive(archive, Path(work))
        python = Path(work) / "python"
        if not (python / "bin" / "python3.12").is_file():
            raise SystemExit(f"{archive.name}: expected python/bin/python3.12")
        python.rename(dest)
    return (dest / "bin" / "python3.12").resolve(strict=True)


def check_originals(site: Path, expected: dict[str, str]) -> dict[str, str]:
    actual = {}
    for name, want in expected.items():
        path = site / name
        got = sha256(path) if path.is_file() else "missing"
        if got != want:
            raise SystemExit(
                f"{name}: the wheel changed (sha256 {got}, expected {want}); "
                "check whether it already ships the fixed version, then drop or renew this swap"
            )
        actual[name] = got
    return actual


def remove_vllm_rs(site: Path) -> None:
    relative = "vllm/vllm-rs"
    try:
        (site / relative).unlink()
        print(f"removed {relative}")
    except FileNotFoundError:
        print(f"{relative} is already absent")
    for record in sorted(site.glob("*.dist-info/RECORD")):
        lines = record.read_bytes().splitlines(keepends=True)
        rows = csv.reader(line.decode("utf-8") for line in lines)
        kept = []
        start = 0
        for row in rows:
            if not row or row[0] != relative:
                kept.extend(lines[start:rows.line_num])
            start = rows.line_num
        if kept != lines:
            record.write_bytes(b"".join(kept))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    unpack = commands.add_parser("unpack-python")
    unpack.add_argument("archives", type=Path)
    unpack.add_argument("dest", type=Path)
    remove = commands.add_parser("remove-vllm-rs")
    remove.add_argument("site", type=Path)
    args = parser.parse_args()
    if args.command == "remove-vllm-rs":
        remove_vllm_rs(args.site)
        return
    pins = json.loads(Path(__file__).with_name("deps.json").read_text(encoding="utf-8"))
    print(unpack_python(args.archives, pins["python"], args.dest))


if __name__ == "__main__":
    main()
