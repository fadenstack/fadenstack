#!/usr/bin/env python3
"""The proof runner of step E5c/E5d: ``cargo fetch`` and ``cargo tree`` in the unpacked sdist of each Rust extension
module, written as the proof folder that ``third_party.py collect --proofs`` reads (``third-party/proofs/``: proofs.json
and one folder per module). It never runs ``cargo build``, ``cargo check``, maturin or pip, and never a build script: the
sdists are unpacked with tarfile (data filter) and only cargo's own resolver runs.

usage:
  python3 -I crate_proofs.py --record third-party/proofs/proofs.json --sdists DIR --runtime TREE --out DIR
                             --cargo-home DIR --toolchain DIR [--work DIR] [--offline]

  --record      the proofs.json to start from: it names the crates, the modules (sdist file name and sha256, manifest
                dir, lock file, features and where they come from); the parts that cargo makes are made again
  --sdists      a folder with the sdist files named in the record (each sha256 is checked before it is unpacked)
  --runtime     the runtime tree whose crate list says which crate of which module needs a why-file
  --out         the new proof folder (must not exist): proofs.json and <module>/ with the trees and why-files
  --cargo-home  a CARGO_HOME (registry and git checkouts); with --offline it is only read
  --toolchain   the Rust toolchain folder (its bin/ holds cargo); rustup is not used
  --offline     add ``--offline`` to ``cargo fetch`` (the crates are already in --cargo-home); no network at all

The toolchain env is exactly: CARGO_HOME, RUSTUP_HOME (a folder that does not exist), PATH=<toolchain>/bin:/usr/bin:/bin,
CARGO_HTTP_USER_AGENT=osv-triage, HOME below the work folder. Paths of the unpack folders print as ``<sdist>``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import third_party as tp  # noqa: E402

TREES = (("tree-aarch64-apple-darwin.txt", ["--target", "aarch64-apple-darwin", "-e", "normal"], True),
         ("tree-all.txt", ["--target", "all", "-e", "normal"], True),
         ("tree-all-features.txt", ["--target", "all", "-e", "normal", "--all-features"], False))
TAIL = ["--prefix", "none", "--format", "{p}"]


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Runner:
    def __init__(self, cargo_home: Path, toolchain: Path, work: Path, offline: bool) -> None:
        (work / "home").mkdir(parents=True, exist_ok=True)
        self.env = {"CARGO_HOME": str(cargo_home), "RUSTUP_HOME": str(work / "no-rustup"),
                    "PATH": f"{toolchain / 'bin'}:/usr/bin:/bin", "CARGO_HTTP_USER_AGENT": "osv-triage",
                    "HOME": str(work / "home")}
        self.offline = offline

    def run(self, command: list[str], cwd: Path) -> subprocess.CompletedProcess:
        if command[:2] not in (["cargo", "fetch"], ["cargo", "tree"]) and command != ["cargo", "--version"]:
            raise SystemExit(f"refused: {' '.join(command)}")  # never cargo build
        return subprocess.run(command, cwd=cwd, env=self.env, capture_output=True, text=True, check=False)


def unpack(archive: Path, expected: str, key: str, target: Path) -> Path:
    if sha(archive) != expected:
        raise SystemExit(f"{archive.name}: sha256 is not the one of the record")
    target.mkdir(parents=True)
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            if member.name.split("/")[0] != key:
                raise SystemExit(f"{archive.name}: member {member.name} is not below {key}/")
        tar.extractall(target, filter="data")
    return (target / key).resolve()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("record", "sdists", "runtime", "out", "cargo-home", "toolchain"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--work", type=Path, default=None)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    if args.out.exists():
        raise SystemExit(f"{args.out} exists")
    work = (args.work or args.out.with_name(args.out.name + "-work")).resolve()
    runner = Runner(args.cargo_home.resolve(), args.toolchain.resolve(), work, args.offline)
    record = json.loads(args.record.read_text(encoding="utf-8"))
    crates = [tuple(pair) for pair in record["crates"]]
    tree = tp.tree_crates(args.runtime)
    listing: dict[str, set] = {}
    for (name, version), where in tree.items():
        if (name, version) in crates:
            for file in where["files"]:
                listing.setdefault(tp.module_of(file), set()).add((name, version))
    cargo_version = runner.run(["cargo", "--version"], work).stdout.strip()
    names = {name for name, _ in crates}
    result = {"crates": record["crates"], "modules": {}}
    for key, spec in sorted(record["modules"].items()):
        dist = spec["dist"]
        root = unpack(args.sdists / spec["sdist"]["filename"], spec["sdist"]["sha256"], key, work / "src" / key)
        roots = [root]
        out = args.out / key
        out.mkdir(parents=True)
        lock_rel = spec["cargo_lock"]["path_in_sdist"].split("/", 1)[1]
        manifest = spec["manifest_dir"]
        lock_sdist = root / lock_rel
        lock_sha = sha(lock_sdist)
        pruned = None
        here = root
        fetch = ["cargo", "fetch", "--locked"]
        if spec["cargo_lock"].get("pruned"):
            # the sdist's Cargo.lock lists packages that the members do not use: --locked refuses it. On a copy, plain
            # ``cargo fetch`` prunes it; nothing may be added or changed.
            here = (work / "pruned" / key).resolve()
            shutil.copytree(root, here)
            roots.append(here)
            fetched = runner.run(["cargo", "fetch"] + (["--offline"] if args.offline else []), here / manifest)
            if fetched.returncode != 0:
                raise SystemExit(f"{key}: cargo fetch: {fetched.stderr[-500:]}")
            old = {(p["name"], p["version"], p.get("source"), p.get("checksum")) for p in tomllib.loads(lock_sdist.read_text())["package"]}
            new = {(p["name"], p["version"], p.get("source"), p.get("checksum")) for p in tomllib.loads((here / lock_rel).read_text())["package"]}
            if new - old:
                raise SystemExit(f"{key}: pruning added or changed an entry")
            lines = ["# entries of the sdist's Cargo.lock that cargo removed from a copy (name version source checksum), sorted",
                     f"# sdist Cargo.lock sha256 {lock_sha}; pruned Cargo.lock sha256 {sha(here / lock_rel)}"]
            lines += [" ".join(str(x) if x is not None else "-" for x in e) for e in sorted(old - new, key=lambda e: tuple(str(x) for x in e))]
            lines += [f"# removed: {len(old - new)}; in the pruned lock but not in the sdist lock (name, version, source, checksum): {len(new - old)}",
                      f"# packages: sdist {len(old)}, pruned {len(new)}"]
            (out / "lock-pruned.txt").write_text("\n".join(lines) + "\n")
            pruned = {"sdist_lock_sha256": lock_sha, "removed": len(old - new), "added_or_changed": len(new - old), "file": "lock-pruned.txt"}
        manifest_dir = here / manifest
        features = ["--features", ",".join(spec["features"])] if spec["features"] else []
        done = runner.run(fetch + (["--offline"] if args.offline else []), manifest_dir)
        if done.returncode != 0:
            raise SystemExit(f"{key}: cargo fetch: {done.stderr[-800:]}")

        def clean(text: str) -> str:
            for place in roots:
                text = text.replace(str(place), "<sdist>")
            return text

        def tree_run(args_: list[str]):
            command = ["cargo", "tree", "--locked", "--offline", *args_]
            return command, runner.run(command, manifest_dir)

        commands = {}
        for file, extra, uses_features in TREES:
            command, done = tree_run(extra + (features if uses_features else []) + TAIL)
            if done.returncode != 0:
                raise SystemExit(f"{key}: {file}: {done.stderr[-800:]}")
            (out / file).write_text(clean(done.stdout))
            commands[file] = " ".join(command)
        text = {file: (out / file).read_text() for file in commands}
        lock = tomllib.loads((here / lock_rel).read_text())["package"]
        versions: dict[str, set] = {}
        for package in lock:
            versions.setdefault(package["name"], set()).add(package["version"])
        whys = {}
        for name, version in sorted(listing.get(dist, [])):
            if version not in versions.get(name, ()):
                raise SystemExit(f"{key}: the Cargo.lock has {sorted(versions.get(name, ()))} for {name}, not {version}")
            if not tp.tree_lists(text["tree-aarch64-apple-darwin.txt"], name, version):
                command, done = tree_run(["--workspace", "--all-features", "--target", "all", "-e", "all", "-i", f"{name}@{version}"])
                file = f"why-{name}-{version}.txt"
                (out / file).write_text(clean(done.stdout))
                whys[f"{name} {version}"] = {"file": file, "command": " ".join(command),
                                             "lists_crate": done.returncode == 0 and tp.tree_lists(done.stdout, name, version)}
        config = None
        for candidate in root.rglob("config*"):
            if candidate.parent.name == ".cargo":
                config = {"path": candidate.relative_to(root.parent).as_posix(), "sha256": sha(candidate)}
        new = dict(spec)
        new.update({"cargo_lock": {"path_in_sdist": spec["cargo_lock"]["path_in_sdist"], "sha256": lock_sha, "pruned": pruned,
                                   "used_sha256": sha(here / lock_rel)},
                    "cargo_version": cargo_version, "cargo_config": config, "commands": commands, "why": whys,
                    "files": sorted(path.name for path in out.iterdir()),
                    "lock_versions": {n: sorted(vs) for n, vs in versions.items() if n in names}})
        result["modules"][key] = new
        print(key, "ok", sorted(whys))
    (args.out / "proofs.json").write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
