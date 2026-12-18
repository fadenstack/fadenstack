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

Cargo configs in an sdist are data. Before any cargo call every ``.cargo/config`` and ``.cargo/config.toml`` under the
unpacked sdist, in each parent folder of the manifest folder and in each folder above the unpack folder is read with
tomllib; a symlinked ``.cargo`` folder or config file, or any key other than ``build.rustflags`` and
``target.<spec>.rustflags`` (a list of strings that, joined with spaces, has no ``--cfg``, ``target-feature``,
``target-cpu`` or ``--target``), stops the run with the file and the key. The path and sha256 of each config that passes
is recorded as ``cargo_config``. The rustflags of an sdist are checked and then not used (CARGO_ENCODED_RUSTFLAGS is
empty and outranks them), because ``cargo tree`` only needs the target cfg, and the refused flags are the ones that
would change it.

Cargo runs by its absolute path with a clean env, nothing inherited: PATH=<toolchain>/bin:/usr/bin:/bin, HOME below the
work folder, CARGO_HOME, RUSTUP_HOME (an empty folder, checked before each call), RUSTC and CARGO_BUILD_RUSTC (the
toolchain's rustc), RUSTC_WRAPPER, RUSTC_WORKSPACE_WRAPPER, CARGO_BUILD_RUSTC_WRAPPER and
CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER and CARGO_ENCODED_RUSTFLAGS empty, CARGO_HTTP_USER_AGENT=osv-triage; no RUSTFLAGS. A ``rust-toolchain`` file of an
sdist is ignored: there is no rustup proxy and RUSTUP_HOME is empty. Paths of the unpack folders print as ``<sdist>``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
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


class ProofError(Exception):
    """The run stops: a config or an archive that is not accepted, or a cargo call that failed."""


CONFIG_NAMES = ("config", "config.toml")


REFUSED_FLAGS = ("--cfg", "target-feature", "target-cpu", "--target")


def _rustflags(value: object, where: str) -> None:
    """A list of strings, judged as a whole (joined with spaces: ``["-C", "target-feature=+x"]`` counts like
    ``-C target-feature=+x``); it may not change the target cfg that ``cargo tree`` reads."""
    if not isinstance(value, list) or not all(isinstance(flag, str) for flag in value):
        raise ProofError(f"{where}: rustflags must be a list of strings")
    joined = " ".join(value)
    for refused in REFUSED_FLAGS:
        if refused in joined:
            raise ProofError(f"{where}: rustflags has {refused!r} ({joined!r}); the tree would not match the wheel")


def check_config(path: Path) -> None:
    """Refuse a cargo config that has any key but ``build.rustflags`` and ``target.<spec>.rustflags``."""
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ProofError(f"{path}: cannot be read as TOML: {error}") from error
    for key, value in document.items():
        if key == "build" and isinstance(value, dict):
            for inner, flags in value.items():
                if inner != "rustflags":
                    raise ProofError(f"{path}: key build.{inner} is not allowed (only build.rustflags)")
                _rustflags(flags, f"{path}: build.rustflags")
        elif key == "target" and isinstance(value, dict):
            for spec, table in value.items():
                if not isinstance(table, dict):
                    raise ProofError(f"{path}: key target.{spec} is not a table")
                for inner, flags in table.items():
                    if inner != "rustflags":
                        raise ProofError(f"{path}: key target.{spec}.{inner} is not allowed (only target.<spec>.rustflags)")
                    _rustflags(flags, f"{path}: target.{spec}.rustflags")
        else:
            raise ProofError(f"{path}: key {key} is not allowed (only build.rustflags and target.<spec>.rustflags)")


def cargo_configs(root: Path, manifest_dir: Path) -> list[Path]:
    """Every cargo config that cargo could read for *manifest_dir* of the unpacked sdist at *root*: all of them below
    *root*, one per parent of the manifest folder up to *root*, and any above *root*. Each is checked; a symlinked
    ``.cargo`` folder or config file is refused. Returns the configs found below *root*, sorted."""
    root = root.resolve()
    folders = set()
    for path, names, files in os.walk(root):
        folders |= {Path(path) / name for name in (*names, *files) if name == ".cargo"}
    folders |= {parent / ".cargo" for parent in [manifest_dir.resolve(), *manifest_dir.resolve().parents]}
    found: list[Path] = []
    for folder in sorted(folders):
        if folder.is_symlink():
            raise ProofError(f"{folder}: a symlinked .cargo folder is not allowed")
        for name in CONFIG_NAMES:
            config = folder / name
            if config.is_symlink():
                raise ProofError(f"{config}: a symlinked cargo config is not allowed")
            if config.exists():
                if not config.is_file():
                    raise ProofError(f"{config}: not a regular file")
                if folder.parent != root and root not in folder.parents:
                    raise ProofError(f"{config}: above the unpack folder; no cargo config may be there")
                check_config(config)
                found.append(config)
    return sorted(found)


def config_record(root: Path, found: list[Path]) -> "dict | list | None":
    records = [{"path": path.relative_to(root.parent).as_posix(), "sha256": sha(path)} for path in found]
    return None if not records else records[0] if len(records) == 1 else records


class Runner:
    """cargo by its absolute path with a clean env: nothing is inherited."""

    def __init__(self, cargo_home: Path, toolchain: Path, work: Path, offline: bool) -> None:
        (work / "home").mkdir(parents=True, exist_ok=True)
        self.rustup_home = work / "no-rustup"
        self.rustup_home.mkdir(exist_ok=True)
        self.cargo = toolchain / "bin" / "cargo"
        rustc = str(toolchain / "bin" / "rustc")
        self.env = {"PATH": f"{toolchain / 'bin'}:/usr/bin:/bin", "HOME": str(work / "home"), "CARGO_HOME": str(cargo_home),
                    "RUSTUP_HOME": str(self.rustup_home), "RUSTC": rustc, "CARGO_BUILD_RUSTC": rustc,
                    "RUSTC_WRAPPER": "", "RUSTC_WORKSPACE_WRAPPER": "", "CARGO_BUILD_RUSTC_WRAPPER": "",
                    "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER": "", "CARGO_ENCODED_RUSTFLAGS": "", "CARGO_HTTP_USER_AGENT": "osv-triage"}
        self.offline = offline

    def run(self, command: list[str], cwd: Path) -> subprocess.CompletedProcess:
        if command[:2] not in (["cargo", "fetch"], ["cargo", "tree"]) and command != ["cargo", "--version"]:
            raise ProofError(f"refused: {' '.join(command)}")  # no other cargo command
        if any(self.rustup_home.iterdir()):
            raise ProofError(f"{self.rustup_home}: RUSTUP_HOME must be empty")
        return subprocess.run([str(self.cargo), *command[1:]], cwd=cwd, env=self.env, capture_output=True, text=True, check=False)


def unpack(archive: Path, expected: str, key: str, target: Path) -> Path:
    if sha(archive) != expected:
        raise ProofError(f"{archive.name}: sha256 is not the one of the record")
    target.mkdir(parents=True)
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            if member.name.split("/")[0] != key:
                raise ProofError(f"{archive.name}: member {member.name} is not below {key}/")
        tar.extractall(target, filter="data")
    return (target / key).resolve()


def main() -> int:
    try:
        return run_all()
    except ProofError as error:
        print(f"crate_proofs.py: {error}", file=sys.stderr)
        return 1


def run_all() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("record", "sdists", "runtime", "out", "cargo-home", "toolchain"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--work", type=Path, default=None)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    if args.out.exists():
        raise ProofError(f"{args.out} exists")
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
        configs = cargo_configs(root, root / manifest)  # data of the sdist: checked before any cargo call
        here = root
        fetch = ["cargo", "fetch", "--locked"]
        if spec["cargo_lock"].get("pruned"):
            # the sdist's Cargo.lock lists packages that the members do not use: --locked refuses it. On a copy, plain
            # ``cargo fetch`` prunes it; nothing may be added or changed.
            here = (work / "pruned" / key).resolve()
            shutil.copytree(root, here)
            roots.append(here)
            cargo_configs(here, here / manifest)
            fetched = runner.run(["cargo", "fetch"] + (["--offline"] if args.offline else []), here / manifest)
            if fetched.returncode != 0:
                raise ProofError(f"{key}: cargo fetch: {fetched.stderr[-500:]}")
            old = {(p["name"], p["version"], p.get("source"), p.get("checksum")) for p in tomllib.loads(lock_sdist.read_text())["package"]}
            new = {(p["name"], p["version"], p.get("source"), p.get("checksum")) for p in tomllib.loads((here / lock_rel).read_text())["package"]}
            if new - old:
                raise ProofError(f"{key}: pruning added or changed an entry")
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
            raise ProofError(f"{key}: cargo fetch: {done.stderr[-800:]}")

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
                raise ProofError(f"{key}: {file}: {done.stderr[-800:]}")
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
                raise ProofError(f"{key}: the Cargo.lock has {sorted(versions.get(name, ()))} for {name}, not {version}")
            if not tp.tree_lists(text["tree-aarch64-apple-darwin.txt"], name, version):
                command, done = tree_run(["--workspace", "--all-features", "--target", "all", "-e", "all", "-i", f"{name}@{version}"])
                file = f"why-{name}-{version}.txt"
                (out / file).write_text(clean(done.stdout))
                whys[f"{name} {version}"] = {"file": file, "command": " ".join(command),
                                             "lists_crate": done.returncode == 0 and tp.tree_lists(done.stdout, name, version)}
        config = config_record(root, configs)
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
