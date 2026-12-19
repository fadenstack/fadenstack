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

Step E5e: a module whose sdist has no Cargo.lock (tiktoken; its record says ``cargo_lock.made_by``) gets one made here, with
``cargo generate-lockfile`` and then ``cargo update -p <name>@<resolved> --precise <version seen in the binary>`` for every
crate version of the runtime tree that the module's bytes name (and first for the direct dependencies that state a full
version and that the bytes do not name); the file is written to ``<out>/<module>/Cargo.lock`` with its
sha256 in the record. A later run finds that file next to ``--record``, checks its sha256, uses it with ``--locked`` and makes
no new lock (and needs no network). Such a module also gets ``tree-aarch64-apple-darwin-graph.txt`` (the same tree with
the default indentation) so that the crates that only a proc-macro crate needs can be told from those that are linked in. The
only cargo commands are cargo --version, fetch, tree, generate-lockfile and update; never build, check, run or install.

Step E5f, ``crate_proofs.py rust-std --manifests DIR --rust-std DIR --cargo-bins DIR --runtime TREE --out DIR --cargo-home DIR
--toolchain DIR``: for each Rust toolchain whose commit the tree's modules name (``/rustc/<commit>/library/``), from the gpg-verified
channel manifest of that version: the rust-src tarball (xz_hash checked) is unpacked below ``library/`` only (data filter; not
``library/vendor/`` and not the exact vendor ``library/.cargo/config.toml``, whose bytes are checked), the cargo of the same
toolchain (``pkg.cargo``, xz_hash checked, only its binary written below ``--cargo-bins``) runs ``cargo fetch --locked`` and ``cargo
tree --locked --offline -p std --target aarch64-apple-darwin -e normal --all-features`` in ``library/`` through the same guard and
clean runner, and the member names of the rust-std component (xz_hash checked, never extracted) say which candidates were built.
``RUSTC_BOOTSTRAP=1`` is set for these calls only (``library/Cargo.toml`` needs the nightly cargo feature ``profile-rustflags``;
Rust's own build of std sets it) and is recorded; crate mode never sets it. Output: ``rust-std.json`` and ``rust-std-<version>/``.
"""

from __future__ import annotations

import argparse
import hashlib
import io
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
TREES_FILES = [file for file, _, _ in TREES]
GRAPH_FILE = tp.GRAPH_FILE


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

    def __init__(self, cargo_home: Path, toolchain: Path, work: Path, offline: bool, bootstrap: bool = False) -> None:
        (work / "home").mkdir(parents=True, exist_ok=True)
        self.rustup_home = work / "no-rustup"
        self.rustup_home.mkdir(exist_ok=True)
        self.cargo = toolchain / "bin" / "cargo"
        rustc = str(toolchain / "bin" / "rustc")
        self.env = {"PATH": f"{toolchain / 'bin'}:/usr/bin:/bin", "HOME": str(work / "home"), "CARGO_HOME": str(cargo_home),
                    "RUSTUP_HOME": str(self.rustup_home), "RUSTC": rustc, "CARGO_BUILD_RUSTC": rustc,
                    "RUSTC_WRAPPER": "", "RUSTC_WORKSPACE_WRAPPER": "", "CARGO_BUILD_RUSTC_WRAPPER": "",
                    "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER": "", "CARGO_ENCODED_RUSTFLAGS": "", "CARGO_HTTP_USER_AGENT": "osv-triage"}
        if bootstrap:  # only the std mode on a rust-src library/ tree (see STD_BOOTSTRAP_WHY); crate mode never sets it
            self.env["RUSTC_BOOTSTRAP"] = "1"
        self.offline = offline

    def run(self, command: list[str], cwd: Path) -> subprocess.CompletedProcess:
        updating = (len(command) == 6 and command[:3] == ["cargo", "update", "-p"] and command[4] == "--precise"
                    and re.fullmatch(r"[A-Za-z0-9_-]+@[0-9][0-9A-Za-z.+-]*", command[3]) and re.fullmatch(r"[0-9][0-9A-Za-z.+-]*", command[5]))
        if (command[:2] not in (["cargo", "fetch"], ["cargo", "tree"]) and command not in (["cargo", "--version"], ["cargo", "generate-lockfile"])
                and not updating):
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


def direct_versions(manifest: Path, seen: set[str]) -> list[tuple[str, str]]:
    """The direct dependencies of the module's Cargo.toml that state a full version (``1.13.1``, not ``2``) and that the
    binary does not name: the lock takes that version, the one the module's author asked for, so that a newer release of
    the crate does not need newer versions of the crates the binary does name."""
    found = []
    for name, spec in sorted(tomllib.loads(manifest.read_text()).get("dependencies", {}).items()):
        requirement = spec if isinstance(spec, str) else spec.get("version", "") if isinstance(spec, dict) else ""
        if name not in seen and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", requirement):
            found.append((name, requirement))
    return found


def make_lock(runner: "Runner", root: Path, seen: list[tuple[str, str]]) -> list[str]:
    """``cargo generate-lockfile`` (network), then ``cargo update -p <name>@<resolved> --precise <version>`` for each crate
    version of *seen* (a list of pairs) that the lock does not have. A crate the lock has in several versions is not guessed at. Returns the
    update commands that were run, in order."""
    done = runner.run(["cargo", "generate-lockfile"], root)
    if done.returncode != 0:
        raise ProofError(f"cargo generate-lockfile: {done.stderr[-800:]}")
    ran: list[str] = []
    pending = list(seen)
    while pending:
        retry = []
        for name, version in pending:
            lock = tomllib.loads((root / "Cargo.lock").read_text())["package"]
            have = sorted({package["version"] for package in lock if package["name"] == name})
            if version in have:
                continue
            if len(have) != 1:
                raise ProofError(f"cargo update: the lock has {name} in {have}, the binary names {version}: not decided here")
            command = ["cargo", "update", "-p", f"{name}@{have[0]}", "--precise", version]
            result = runner.run(command, root)
            if result.returncode != 0:
                retry.append((name, version, result.stderr[-500:]))
            else:
                ran.append(" ".join(command))
        if len(retry) == len(pending):
            raise ProofError("cargo update --precise failed: " + "; ".join(f"{n} {v}: {e.strip()}" for n, v, e in retry))
        pending = [(n, v) for n, v, _ in retry]
    return ran


# -- step E5f: the Rust standard library per toolchain ------------------------------------------------------------------------

STD_TARGET = "aarch64-apple-darwin"
STD_RECORD = "rust-std.json"
STD_REASON = "all features of std, limited to the crates whose rlib ships in the rust-std component"
STD_TREE = ["cargo", "tree", "--locked", "--offline", "-p", "std", "--target", STD_TARGET, "-e", "normal", "--all-features", *TAIL]
STD_FETCH = ["cargo", "fetch", "--locked"]
STD_LIBRARY = "rust-src/lib/rustlib/src/rust/library"
RLIB = re.compile(rf"(?:^|/)lib/rustlib/{STD_TARGET}/lib/lib([A-Za-z0-9_]+)-([0-9a-f]{{16}})\.rlib$")
TREE_PACKAGE = re.compile(r"(\S+) v(\S+?)(?: \((.*)\))?")


STD_BOOTSTRAP_WHY = ("RUSTC_BOOTSTRAP=1: library/Cargo.toml needs the nightly cargo feature profile-rustflags; Rust's own build of std sets "
                     "it; it lets cargo read the manifest and does not change the resolution")
#: library/.cargo/config.toml of a rust-src tarball (1.97.1 and later): source replacement by the folder ``library/vendor``. Neither
#: is unpacked: cargo fetches with ``--locked`` from crates.io, and each crate is checked against the checksum of library/Cargo.lock.
#: Only these exact bytes are skipped; any other content stops the run.
STD_VENDOR_CONFIG = (b'[source.crates-io]\nreplace-with = "vendored-sources"\n\n[source.vendored-sources]\ndirectory = "vendor"\n')


def std_unpack_library(archive: Path, version: str, target: Path) -> tuple[Path, dict]:
    """Only ``library/`` of the rust-src tarball, with the tarfile data filter; the rest is read by name and left, except
    ``library/vendor/`` and the exact vendor config (``skipped``: the paths and the config's sha256). Returns the library folder
    and ``skipped``."""
    prefix = f"rust-src-{version}/{STD_LIBRARY}"
    skipped: dict = {"paths": [], "config_sha256": None}
    target.mkdir(parents=True)
    with tarfile.open(archive, "r:xz") as tar:
        for member in tar:
            parts = member.name.split("/")
            if member.name.startswith("/") or ".." in parts or parts[0] != f"rust-src-{version}":
                raise ProofError(f"{archive.name}: member {member.name!r} is not below rust-src-{version}/")
            if member.name == f"{prefix}/.cargo/config.toml" and member.isfile():
                data = tar.extractfile(member).read()
                if data != STD_VENDOR_CONFIG:
                    raise ProofError(f"{archive.name}: library/.cargo/config.toml is not the known vendor source replacement; stop")
                skipped["config_sha256"] = hashlib.sha256(data).hexdigest()
                skipped["paths"].append("library/.cargo/config.toml")
                continue
            if member.name == f"{prefix}/.cargo":
                continue
            if member.name == f"{prefix}/vendor" or member.name.startswith(f"{prefix}/vendor/"):
                if "library/vendor/" not in skipped["paths"]:
                    skipped["paths"].append("library/vendor/")
                continue
            if member.name == prefix or member.name.startswith(prefix + "/"):
                tar.extract(member, target, filter="data")
    if "library/.cargo/config.toml" not in skipped["paths"] and "library/vendor/" in skipped["paths"]:
        raise ProofError(f"{archive.name}: library/vendor/ without the known vendor config; stop")
    return (target / prefix).resolve(), skipped


def std_rlibs(archive: Path) -> list[str]:
    """The ``*.rlib`` members below ``lib/rustlib/<target>/lib/`` of a rust-std tarball: names only, nothing is extracted."""
    names = []
    with tarfile.open(archive, "r:xz") as tar:
        for member in tar:
            if member.name.startswith("/") or ".." in member.name.split("/"):
                raise ProofError(f"{archive.name}: member {member.name!r} is unsafe")
            if RLIB.search(member.name):
                names.append(member.name)
    return sorted(names)


def std_tree_packages(text: str, root: Path) -> list[dict]:
    """The packages of ``cargo tree --prefix none --format {p}``: name, version, origin (registry, path or git) and, for a
    path crate, its folder relative to *root* (the library folder)."""
    found: dict[tuple[str, str], dict] = {}
    for line in text.splitlines():
        line = line.strip()
        line = line[:-4] if line.endswith(" (*)") else line  # a package printed before
        match = TREE_PACKAGE.fullmatch(line)
        if match is None:
            raise ProofError(f"cargo tree line {line!r} is not a package")
        name, version, where = match.groups()
        if where is None:
            item = {"name": name, "version": version, "origin": "registry"}
        elif where.startswith("<library>"):
            item = {"name": name, "version": version, "origin": "path", "dir": where[len("<library>"):].lstrip("/") or "."}
        else:
            item = {"name": name, "version": version, "origin": "git", "ref": where}
        found[(name, version)] = item
    return [found[key] for key in sorted(found)]


def std_download(url: str, expected: str, target: Path) -> None:
    """The rust-std tarball of a signed manifest: read (static.rust-lang.org only), its sha256 checked, written to *target*."""
    if not url.startswith("https://static.rust-lang.org/dist/"):
        raise ProofError(f"{url}: not a static.rust-lang.org dist URL")
    if shutil.disk_usage(target.parent.parent if target.parent.parent.exists() else target.parent.parent.parent).free < 50 * 10**9:
        raise ProofError("free disk space is below 50 GB; no download")
    data = tp.http_fetch(url)
    if data is None:
        raise ProofError(f"{url}: not there")
    if hashlib.sha256(data).hexdigest() != expected:
        raise ProofError(f"{url}: sha256 {hashlib.sha256(data).hexdigest()} is not the xz_hash {expected} of the signed manifest")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


def std_cargo(runner: "Runner", document: dict, version: str, folder: Path) -> dict:
    """The cargo of the same toolchain as the commit: ``pkg.cargo`` of the signed manifest for the target, read from
    static.rust-lang.org (the xz_hash checked), only its ``cargo/bin/cargo`` member written to the new *folder*; the runner uses it."""
    info = document["pkg"]["cargo"]["target"][STD_TARGET]
    if not info.get("available") or not info["xz_url"].startswith("https://static.rust-lang.org/dist/"):
        raise ProofError(f"{version}: the manifest has no usable cargo for {STD_TARGET}")
    if folder.exists():
        raise ProofError(f"{folder} exists")
    data = tp.http_fetch(info["xz_url"])
    if data is None or hashlib.sha256(data).hexdigest() != info["xz_hash"]:
        raise ProofError(f"{info['xz_url']}: missing or its sha256 is not the xz_hash of the signed manifest")
    member = f"cargo-{version}-{STD_TARGET}/cargo/bin/cargo"
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:xz") as tar:
        found = [m for m in tar if m.name == member and m.isfile()]
        if len(found) != 1:
            raise ProofError(f"{info['xz_url']}: no single member {member}")
        binary = tar.extractfile(found[0]).read()
    folder.mkdir(parents=True)
    path = folder / "cargo"
    path.write_bytes(binary)
    path.chmod(0o755)
    runner.cargo = path.resolve()
    shown = runner.run(["cargo", "--version"], folder).stdout.strip()
    if not shown.startswith(f"cargo {version} ("):
        raise ProofError(f"{version}: {path} says {shown!r}")
    return {"url": info["xz_url"], "xz_hash": info["xz_hash"], "path": f"<cargo-bins>/{version}/cargo", "sha256": sha(path), "version": shown,
            "note": "only cargo/bin/cargo of the pkg.cargo tarball was written, to a folder outside core; it ran only cargo fetch and cargo tree"}


def run_std(argv: list[str]) -> int:
    """``rust-std``: per Rust toolchain of the runtime tree, the std crates that are built for aarch64-apple-darwin."""
    parser = argparse.ArgumentParser(prog="crate_proofs.py rust-std", description=run_std.__doc__)
    for name in ("manifests", "rust-std", "cargo-bins", "runtime", "out", "cargo-home", "toolchain"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--work", type=Path, default=None)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args(argv)
    if args.out.exists():
        raise ProofError(f"{args.out} exists")
    work = (args.work or args.out.with_name(args.out.name + "-work")).resolve()
    runner = Runner(args.cargo_home.resolve(), args.toolchain.resolve(), work, args.offline, bootstrap=True)
    import supply_chain
    commits = sorted({commit for _, commit in supply_chain.collect_rust_commits(args.runtime)})
    manifests: dict[str, tuple[str, dict, bytes]] = {}  # commit -> (version, parsed, raw)
    for path in sorted(args.manifests.glob("*/channel-rust-*.toml")):
        raw = path.read_bytes()
        document = tomllib.loads(raw.decode("utf-8"))
        version = path.name[len("channel-rust-"):-len(".toml")]
        manifests[document["pkg"]["rust-src"]["git_commit_hash"]] = (version, document, raw)
    rustc = args.toolchain.resolve() / "bin" / "rustc"
    probe = subprocess.run([str(rustc), "-vV"], env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, check=False)
    if probe.returncode != 0:
        raise ProofError(f"{rustc} -vV: {probe.stderr[-300:]}")
    result: dict = {"target": STD_TARGET, "reason": STD_REASON, "rustc_for_probes": {"path": str(rustc), "sha256": sha(rustc), "vV": probe.stdout.strip()},
                    "commands": {"fetch": " ".join(STD_FETCH), "tree": " ".join(STD_TREE)}, "versions": {}}
    for commit in commits:
        if commit not in manifests:
            raise ProofError(f"the runtime tree has the rustc commit {commit}; no signed channel manifest has it as rust-src git_commit_hash")
        version, document, raw = manifests[commit]
        if document["pkg"]["rust-src"]["version"].split(" ")[0] != version or not document["pkg"]["rust-src"]["version"].split("(")[1].startswith(commit[:9]):
            raise ProofError(f"{version}: the manifest's rust-src version {document['pkg']['rust-src']['version']!r} is not {version} at {commit[:9]}")
        folder = args.manifests / version
        src_info = document["pkg"]["rust-src"]["target"]["*"]
        std_info = document["pkg"]["rust-std"]["target"][STD_TARGET]
        if not std_info.get("available"):
            raise ProofError(f"{version}: the manifest has no rust-std for {STD_TARGET}")
        src_archive = folder / f"rust-src-{version}.tar.xz"
        if sha(src_archive) != src_info["xz_hash"] or src_info["xz_url"].rsplit("/", 1)[1] != src_archive.name:
            raise ProofError(f"{src_archive}: sha256 is not the xz_hash of the signed manifest")
        std_archive = args.rust_std / version / std_info["xz_url"].rsplit("/", 1)[1]
        if not std_archive.is_file():
            std_download(std_info["xz_url"], std_info["xz_hash"], std_archive)
        if sha(std_archive) != std_info["xz_hash"]:
            raise ProofError(f"{std_archive}: sha256 is not the xz_hash of the signed manifest")
        cargo_info = std_cargo(runner, document, version, args.cargo_bins / version)
        library, skipped_config = std_unpack_library(src_archive, version, work / "std-src" / version)
        top = work / "std-src" / version
        configs = cargo_configs(top, library)
        done = runner.run(STD_FETCH + (["--offline"] if args.offline else []), library)
        if done.returncode != 0:
            raise ProofError(f"{version}: cargo fetch --locked: {done.stderr[-800:]}")
        done = runner.run(STD_TREE, library)
        if done.returncode != 0:
            raise ProofError(f"{version}: {' '.join(STD_TREE)}: {done.stderr[-800:]}")
        tree = done.stdout.replace(str(library), "<library>")
        packages = std_tree_packages(tree, library)
        lock = tomllib.loads((library / "Cargo.lock").read_text())["package"]
        for package in packages:
            if package["origin"] == "registry":
                found = [p for p in lock if p["name"] == package["name"] and p["version"] == package["version"]
                         and str(p.get("source", "")).startswith("registry+")]
                if len(found) != 1 or not found[0].get("checksum"):
                    raise ProofError(f"{version}: the library Cargo.lock has no single registry entry with a checksum for {package['name']} {package['version']}")
                package["cksum"] = found[0]["checksum"]
            elif package["origin"] == "path":
                manifest = tomllib.loads((library / package["dir"] / "Cargo.toml").read_text())["package"]
                package["licence"] = manifest.get("license") if isinstance(manifest.get("license"), str) else None
        rlibs = std_rlibs(std_archive)
        built: dict[str, list[str]] = {}
        for member in rlibs:
            built.setdefault(RLIB.search(member)[1], []).append(member)
        kept = []
        for package in packages:
            names = built.get(package["name"].replace("-", "_"), [])
            if names:
                twin = [p for p in packages if p["name"] == package["name"]]
                if len(twin) != 1 or len(names) != 1:
                    raise ProofError(f"{version}: {package['name']} has {len(twin)} versions in the tree and {len(names)} rlibs: not decided here")
                kept.append({**package, "rlib": names[0]})
        out = args.out / f"rust-std-{version}"
        out.mkdir(parents=True)
        head = [f"# rust-std {version} ({commit}), {STD_TARGET}", f"# command: {' '.join(STD_TREE)}", f"# RUSTC_BOOTSTRAP=1 (see rust-std.json environment)"]
        (out / "tree.txt").write_text(tree)
        (out / "candidates.txt").write_text("\n".join(head[:2]) + f"\n# library/Cargo.lock sha256 {sha(library / 'Cargo.lock')}\n"
                                           + "".join(f"{p['name']} {p['version']} {p['origin']}\n" for p in packages))
        (out / "rlibs.txt").write_text(f"# rlib members of {std_info['xz_url']} (listed, nothing extracted)\n# sha256 {sha(std_archive)}\n"
                                       + "".join(f"{member}\n" for member in rlibs))
        (out / "kept.txt").write_text(f"# {STD_REASON}\n# candidates.txt limited to the crates whose rlib is in rlibs.txt\n"
                                      + "".join(f"{p['name']} {p['version']} {p['origin']} {p['rlib']}\n" for p in kept))
        result["versions"][version] = {
            "commit": commit, "channel_date": document["date"],
            "manifest": {"file": f"channel-rust-{version}.toml", "sha256": hashlib.sha256(raw).hexdigest(),
                         "asc_sha256": sha(folder / f"channel-rust-{version}.toml.asc"),
                         "url": f"https://static.rust-lang.org/dist/{document['date']}/channel-rust-{version}.toml"},
            "rust_src": {"url": src_info["xz_url"], "xz_hash": src_info["xz_hash"], "sha256": sha(src_archive), "size": src_archive.stat().st_size},
            "rust_std": {"url": std_info["xz_url"], "xz_hash": std_info["xz_hash"], "sha256": sha(std_archive), "size": std_archive.stat().st_size},
            "library_lock_sha256": sha(library / "Cargo.lock"), "cargo_config": config_record(top, configs),
            "cargo": cargo_info, "not_unpacked": skipped_config, "environment": {"RUSTC_BOOTSTRAP": "1", "why": STD_BOOTSTRAP_WHY},
            "files": sorted(path.name for path in out.iterdir()),
            "candidates": packages, "rlibs": rlibs, "kept": kept,
        }
        print(version, "ok", len(packages), "candidates", len(rlibs), "rlibs", len(kept), "kept")
    (args.out / STD_RECORD).write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
    return 0


def main() -> int:
    try:
        if sys.argv[1:2] == ["rust-std"]:
            return run_std(sys.argv[2:])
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
        manifest = spec["manifest_dir"]
        configs = cargo_configs(root, root / manifest)  # data of the sdist: checked before any cargo call
        made = spec["cargo_lock"].get("made_by")
        lock_extra: dict = {}
        if made:
            if manifest:
                raise ProofError(f"{key}: a Cargo.lock that is made here must be at the root of the sdist")
            lock_rel = "Cargo.lock"
            if (root / lock_rel).exists():
                raise ProofError(f"{key}: the record says the Cargo.lock is made here, and the sdist has one")
            seen = sorted((n, v) for (n, v), where in tree.items() if any(tp.module_of(f) == dist for f in where["files"]))
            kept = args.record.resolve().parent / key / "Cargo.lock"
            if kept.is_file():
                if sha(kept) != spec["cargo_lock"].get("sha256"):
                    raise ProofError(f"{kept}: its sha256 is not the one of the record")
                shutil.copyfile(kept, root / lock_rel)
            else:
                if args.offline:
                    raise ProofError(f"{key}: no Cargo.lock next to the record, and --offline cannot make one")
                direct = direct_versions(root / "Cargo.toml", {n for n, _ in seen})
                lock_extra = {"seen_in_binary": {n: v for n, v in seen}, "direct_full_versions": {n: v for n, v in direct},
                              "updates": make_lock(runner, root, direct + seen)}
        else:
            lock_rel = spec["cargo_lock"]["path_in_sdist"].split("/", 1)[1]
        lock_sdist = root / lock_rel
        lock_sha = sha(lock_sdist)
        if made:
            shutil.copyfile(lock_sdist, out / "Cargo.lock")
        pruned = None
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
        if spec.get("lists_all_crates"):
            command, done = tree_run(["--target", "aarch64-apple-darwin", "-e", "normal"] + features + ["--format", "{p}"])
            if done.returncode != 0:
                raise ProofError(f"{key}: {GRAPH_FILE}: {done.stderr[-800:]}")
            (out / GRAPH_FILE).write_text(clean(done.stdout))
            commands[GRAPH_FILE] = " ".join(command)
            proc_macro_only = tp.graph_reach((out / GRAPH_FILE).read_text())[1]
        text = {file: (out / file).read_text() for file in TREES_FILES}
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
        cargo_lock = {"path_in_sdist": spec["cargo_lock"]["path_in_sdist"], "sha256": lock_sha, "pruned": pruned,
                      "used_sha256": sha(here / lock_rel)} if not made else {
            **spec["cargo_lock"], **lock_extra, "file": "Cargo.lock", "sha256": lock_sha, "used_sha256": lock_sha, "pruned": None}
        if spec.get("lists_all_crates"):
            new["proc_macro_only"] = proc_macro_only
        new.update({"cargo_lock": cargo_lock,
                    "cargo_version": cargo_version, "cargo_config": config, "commands": commands, "why": whys,
                    "files": sorted(path.name for path in out.iterdir()),
                    "lock_versions": {n: sorted(vs) for n, vs in versions.items() if n in names}})
        result["modules"][key] = new
        print(key, "ok", sorted(whys))
    (args.out / "proofs.json").write_text(json.dumps(result, indent=1, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
