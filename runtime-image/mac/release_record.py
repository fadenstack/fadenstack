"""Release record of a Mac runtime image built on a workstation, and the checks of a prebuilt image.

The image is built on a Mac with ``build_mac_runtime.sh --release`` (built on a workstation, not on CI:
there is no build provenance). This tool writes what the build knows about itself and checks the exact
bytes again in the GitHub-hosted job before anything is scanned or pushed.

  release_record.py preflight  --repo DIR --out DIR --script FILE --mac-dir DIR
      release mode, before anything is built: the source is a git checkout with a clean tree, the output
      folder does not exist, the build host is recorded and passes (FileVault on, no pending system
      updates). Writes <out>/release-source.json and <out>/build-host.json.
  release_record.py file-list  RUNTIME_DIR LIST_FILE
      every file of the runtime tree with its SHA-256, sorted, one line each (RUNTIME-MANIFEST.json
      is left out: it carries the list's SHA-256). Prints the list's SHA-256.
  release_record.py record     OUT_DIR --runtime DIR [--inventory FILE] [--manual-check FILE]...
      writes <out>/release-record.json from the build's own output, including the result of
      engine_check_inputs.py (<out>/engine-check.json); no record when that check did not run or did not pass.
      The record lists as unscanned_native every inventory entry without OSV data (default: native-libraries.json
      next to this tool) and one line per Rust standard library copy of the runtime tree (a Mach-O file and a rustc
      commit found in it; OSV holds no records for the Rust standard library), holds the SHA-256 of the image's
      licenses/index.json as licences_index_sha256 (no record without that file), lists as crate_sources the source of
      the crate list of every Rust module file (the wheel's SBOM, the sdist's Cargo.lock, or the registry paths in the
      binary), and states in inventory_scope what the native inventory covers and that other compiled-in code may be missing.
      --manual-check FILE: a JSON object {"subject", "versions", "date", "by", "sources", "result"}, the hand check
      of what OSV cannot scan; the record stores it under manual_checks. A record needs a check of subject rust-std
      for the version of every rust-std line; no record without it.
  release_record.py check-manual [--inventory FILE] --manual-check FILE...
      the same rules, before the build: every file is a valid check and together they name every version of the
      inventory's rust_toolchains table (the build script runs it at the start of a release build).
  release_record.py check-prebuilt --tar FILE --sha256 HEX --record FILE --digests FILE --image REF --native-swaps FILE
      the tar's SHA-256 equals the typed one and the record's, native-swaps.json is the file the record names, the record holds the digests.json content,
      and the manifest digest recomputed from the OCI layout equals digests.json.
  release_record.py unpack     --tar FILE --record FILE --digests FILE --out DIR
      unpacks the layer without running anything and checks the file list and the manifest against
      the record.

Every check that fails prints one line on stderr and exits 1 (preflight: 2).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Callable

#: The files that pin every download of the build (by SHA-256), relative to ``runtime-image/mac``.
DEFAULT_INVENTORY = Path(__file__).resolve().parent / "native-libraries.json"
PIN_FILES = ("deps.json", "requirements-lock.txt", "native-libraries.json", "rust-crates.json")
#: The manifest carries the list's SHA-256, so it cannot be in the list; the record holds its own SHA-256.
MANIFEST_NAME = "RUNTIME-MANIFEST.json"
RECORD_VERSION = "1.0.0"
SHA256 = re.compile(r"^[0-9a-f]{64}$")

#: (argv) -> (exit code, stdout and stderr). The one place commands are started; tests pass a fake.
#: What each recorded value must look like; anything else (an error line with a path, say) stops the build
#: and nothing of it is written.
HOST_SHAPES = {
    "macos_version": re.compile(r"[0-9]+(\.[0-9]+)*"),
    "macos_build": re.compile(r"[0-9A-Za-z]+"),
    "command_line_tools": re.compile(r"Apple clang version [0-9]+(\.[0-9]+)* \([A-Za-z0-9.\-]+\)"),
}

Runner = Callable[[list[str]], tuple[int, str]]


def run_command(argv: list[str]) -> tuple[int, str]:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=600)
    except (OSError, subprocess.SubprocessError) as error:
        return 127, f"{argv[0]}: {error}"
    return done.returncode, done.stdout + done.stderr


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# -- build host ---------------------------------------------------------------------------------

def _field(text: str, name: str) -> str | None:
    match = re.search(rf"^{name}:\s*(\S.*?)\s*$", text, re.M)
    return match.group(1) if match else None


def collect_build_host(run: Runner = run_command) -> dict:
    """macOS version and build, command-line tools, FileVault and pending updates, from command output.
    No user name, host name or path. A value that cannot be read is ``unknown``."""
    _, versions = run(["sw_vers"])
    _, clang = run(["xcrun", "clang", "--version"])
    _, vault = run(["fdesetup", "status"])
    _, updates = run(["softwareupdate", "--list"])
    clang_line = next((line.strip() for line in clang.splitlines() if line.strip()), "unknown")
    vault_line = next((line.strip() for line in vault.splitlines() if line.strip()), "unknown")
    if "No new software available." in updates:
        update_line = "No new software available."
    else:
        update_line = next((line.strip() for line in updates.splitlines() if line.startswith("Software Update found")), "unknown")
    return {
        "macos_version": _field(versions, "ProductVersion") or "unknown",
        "macos_build": _field(versions, "BuildVersion") or "unknown",
        "command_line_tools": clang_line,
        "filevault": vault_line,
        "software_update": update_line,
    }


def host_problems(host: dict) -> list[str]:
    """What stops a release build: FileVault not on, a system update pending, or a state that cannot be read."""
    problems = []
    if host.get("filevault") != "FileVault is On.":
        problems.append(f"FileVault is not on ({host.get('filevault')!r}); a release build needs FileVault on")
    if host.get("software_update") != "No new software available.":
        problems.append(f"system updates are pending or unreadable ({host.get('software_update')!r}); install them first")
    for key, shape in HOST_SHAPES.items():
        value = host.get(key)
        if not isinstance(value, str) or not shape.fullmatch(value):
            problems.append(f"{key} could not be read or does not look as expected")
    return problems


# -- source and preflight -----------------------------------------------------------------------

def source_record(repo: Path, script: Path, mac_dir: Path, run: Runner = run_command) -> dict:
    """The commit, the clean flag, the build script's SHA-256 and the pin files' SHA-256; raises SystemExit
    for anything but a git checkout with an empty ``git status --porcelain``."""
    code, top = run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"])
    if code != 0:
        raise SystemExit(f"{repo} is not a git checkout; a release build needs one")
    code, status = run(["git", "-C", str(repo), "status", "--porcelain"])
    if code != 0:
        raise SystemExit(f"git status failed in {repo}")
    if status.strip():
        raise SystemExit("the source tree is not clean (git status --porcelain lists changes); commit or remove them")
    code, commit = run(["git", "-C", str(repo), "rev-parse", "HEAD"])
    commit = commit.strip()
    if code != 0 or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise SystemExit("cannot read the commit id of the source")
    return {
        "commit": commit,
        "clean": True,
        "build_script_sha256": sha256_file(script),
        "pin_files": {name: sha256_file(mac_dir / name) for name in PIN_FILES},
    }


def preflight(repo: Path, out: Path, script: Path, mac_dir: Path, run: Runner = run_command) -> None:
    source = source_record(repo, script, mac_dir, run)
    if out.exists() or out.is_symlink():
        raise SystemExit(f"the output folder {out.name} exists; a release build starts in a fresh folder")
    host = collect_build_host(run)
    problems = host_problems(host)
    if problems:
        raise SystemExit("; ".join(problems))
    out.mkdir(parents=True)
    (out / "release-source.json").write_text(json.dumps(source, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (out / "build-host.json").write_text(json.dumps(host, indent=2, sort_keys=True) + "\n", encoding="utf-8")


# -- file list ----------------------------------------------------------------------------------

def file_list(runtime: Path) -> str:
    """One line for each file below *runtime*, sorted by path: ``<sha256>  <path>``; a symbolic link is
    ``link  <path> -> <target>``. RUNTIME-MANIFEST.json at the top is left out."""
    lines: list[tuple[str, str]] = []
    for path in runtime.rglob("*"):
        relative = path.relative_to(runtime).as_posix()
        if relative == MANIFEST_NAME:
            continue
        if path.is_symlink():
            lines.append((relative, f"link  {relative} -> {path.readlink().as_posix()}"))
        elif path.is_file():
            lines.append((relative, f"{sha256_file(path)}  {relative}"))
    return "".join(line + "\n" for _, line in sorted(lines))


# -- the record ---------------------------------------------------------------------------------

def _supply_chain():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import supply_chain
    finally:
        sys.path.pop(0)
    return supply_chain


def unscanned_native(inventory: Path, runtime: Path) -> list[dict]:
    """Every native copy the OSV scan cannot cover, so that the record shows what was not scanned: each inventory
    entry that carries ``osv.none``, and each Rust standard library copy of the runtime tree (one line for each
    Mach-O file and rustc commit, the same copies as the SBOM's rust-std components; OSV holds no records for it).
    A rustc commit that the inventory's rust_toolchains table does not know fails. Sorted by name, version and file."""
    document = json.loads(inventory.read_text(encoding="utf-8"))
    entries = []
    for library in document["libraries"]:
        osv = library["osv"]
        if "none" not in osv:
            continue
        locations = [*(library.get("files") or []), *(library.get("static_in") or [])]
        if not locations:
            raise SystemExit(f"{library['name']} {library['version']}: lists no location; no record")
        entries.append({"name": library["name"], "version": library["version"], "file": locations[0], "reason": osv["none"]})
    supply_chain = _supply_chain()
    try:
        copies = supply_chain._rust_std(runtime, supply_chain._rust_toolchains(document))
    except ValueError as error:
        raise SystemExit(str(error)) from None
    for file, commit, version in copies:
        entries.append({
            "name": "rust-std", "version": version, "file": file, "version_source": f"rustc commit {commit}",
            "reason": f"rust-std {version}: OSV holds no records for the Rust standard library; "
                      "check the Rust security advisories by hand at the release build.",
        })
    return sorted(entries, key=lambda item: (item["name"], item["version"], item["file"]))


def crate_sources(runtime: Path, rust_crates: Path | None = None) -> list[dict]:
    """One entry per Rust module file of the runtime tree (every Mach-O of a dist that has a wheel SBOM with cargo
    components or a rust-crates.json entry, whether or not crates were found in its bytes): the file, its dist and
    version, and where its crate list comes from: the wheel's own SBOM (path and SHA-256), the Cargo.lock of the sdist
    (member, sdist and SHA-256), or, for a module without a lock file upstream, the registry paths in the binary (a lower
    bound), with the sdist's name and SHA-256. A module file without a source fails, and so does a registry-paths-only
    module whose bytes show no registry path (its lower bound would be empty)."""
    try:
        return _supply_chain().crate_sources(runtime, rust_crates)
    except ValueError as error:
        raise SystemExit(f"crate sources: {error}") from None


def inventory_scope() -> str:
    """What the native inventory covers, written from the label lists of the sweep (``native-cover``) so that the
    text follows the code: the record states a limit, not a complete list of the compiled-in code."""
    supply_chain = _supply_chain()
    labels = ", ".join(supply_chain.STATIC_VERSION_PATTERNS)
    symbols = ", ".join(supply_chain.STATIC_SYMBOL_PATTERNS)
    return (
        f"Native inventory: dynamic libraries, plus static copies found by the labels {labels}, "
        f"by defined symbols of {symbols}, and by vcpkg, CMake _deps and Bazel external build paths; "
        "Rust crates found by cargo registry paths in the bytes, by the wheels' own SBOMs and by the Cargo.lock files of the "
        "sdists (crate_sources names the source of each module; a module with registry paths only is a lower bound); "
        "the Rust standard library per toolchain, found by rustc paths in the bytes; "
        "other compiled-in code may be missing."
    )


def _manual_check(path: Path, today: datetime.date) -> dict:
    try:
        check = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise SystemExit(f"manual check: cannot read {path.name}: {error}") from None
    if not isinstance(check, dict):
        raise SystemExit(f"manual check: expected an object in {path.name}")
    text = lambda value: isinstance(value, str) and bool(value.strip())  # noqa: E731
    if not text(check.get("subject")):
        raise SystemExit("manual check: subject must be a text")
    versions = check.get("versions")
    if not isinstance(versions, list) or not versions or not all(text(item) for item in versions):
        raise SystemExit("manual check: versions must be a list of versions")
    date = check.get("date")
    if not text(date):
        raise SystemExit("manual check: date is missing")
    try:
        day = datetime.date.fromisoformat(date) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) else None
    except ValueError:
        day = None
    if day is None:
        raise SystemExit(f"manual check: date {date} is not YYYY-MM-DD")
    if day > today:
        raise SystemExit(f"manual check: date {date} is in the future")
    if not text(check.get("by")) or "@" in check["by"]:
        raise SystemExit("manual check: by must be a role (a team or a job), not a name or an e-mail address")
    sources = check.get("sources")
    if not isinstance(sources, list) or not sources or not all(isinstance(item, str) and item.startswith("https://") for item in sources):
        raise SystemExit("manual check: sources must be a non-empty list of URLs (https://)")
    if not text(check.get("result")):
        raise SystemExit("manual check: result must be a text")
    return check


def manual_checks(paths: list[Path], versions: set[str], today: datetime.date | None = None) -> list[dict]:
    """The manual checks as given, each one valid. Every rust-std version of *versions* must be named by a check of
    subject rust-std."""
    today = today or datetime.date.today()
    checks = [_manual_check(path, today) for path in paths]
    named = {version for check in checks if check["subject"] == "rust-std" for version in check["versions"]}
    missing = sorted(versions - named)
    if missing:
        raise SystemExit("; ".join(
            f"rust-std {version} has no manual check (a --manual-check of subject rust-std that names the version)"
            for version in missing
        ))
    return checks


def check_manual(inventory: Path, paths: list[Path]) -> list[dict]:
    """The early check of a release build: the same rules as ``record``, for every version of the rust_toolchains
    table (a runtime tree can only use versions of the table)."""
    try:
        table = _supply_chain()._rust_toolchains(json.loads(inventory.read_text(encoding="utf-8")))
    except ValueError as error:
        raise SystemExit(str(error)) from None
    return manual_checks(paths, set(table.values()))


def build_record(out: Path, runtime: Path, inventory: Path = DEFAULT_INVENTORY, *, checks: tuple[Path, ...] | list[Path] = (),
                 rust_crates: Path | None = None) -> dict:
    """The release record, from the files the build left in *out* and the native inventory."""
    source = json.loads((out / "release-source.json").read_text(encoding="utf-8"))
    host = json.loads((out / "build-host.json").read_text(encoding="utf-8"))
    digests = json.loads((out / "digests.json").read_text(encoding="utf-8"))
    if sha256_file(inventory) != source["pin_files"].get("native-libraries.json"):
        raise SystemExit("the native inventory is not the file that the source record hashed (pin_files); no record")
    if not (out / "native-swaps.json").is_file():
        raise SystemExit("no native-swaps.json (the record of what the build removed); no record")
    engine_file = out / "engine-check.json"
    if not engine_file.is_file():
        raise SystemExit("the engine input check did not run (no engine-check.json); no record")
    engine = json.loads(engine_file.read_text(encoding="utf-8"))
    if engine.get("ran") is not True or engine.get("ok") is not True or engine.get("problems"):
        raise SystemExit(f"the engine input check did not pass ({'; '.join(engine.get('problems') or ['it did not run'])}); no record")
    list_sha = sha256_file(out / "runtime-files.sha256")
    manifest = json.loads((out / MANIFEST_NAME).read_text(encoding="utf-8"))
    if manifest.get("file_list_sha256") != list_sha:
        raise SystemExit("RUNTIME-MANIFEST.json does not carry the SHA-256 of the file list; no record")
    if manifest.get("build_host") != host:
        raise SystemExit("RUNTIME-MANIFEST.json does not carry the build host record; no record")
    unscanned = unscanned_native(inventory, runtime)
    sources = crate_sources(runtime, rust_crates)
    given = manual_checks(list(checks), {item["version"] for item in unscanned if item["name"] == "rust-std"})
    licences_index = runtime / "licenses" / "index.json"
    if not licences_index.is_file():
        raise SystemExit("the runtime has no licenses/index.json (the licence folder of the image); no record")
    record = {
        "schema_version": RECORD_VERSION,
        "commit": source["commit"],
        "clean": source["clean"],
        "build_script_sha256": source["build_script_sha256"],
        "pin_files": source["pin_files"],
        "build_host": host,
        "tar_sha256": sha256_file(out / "mac-runtime.oci.tar"),
        "digests": digests,
        "file_list_sha256": list_sha,
        "engine_check": {k: engine[k] for k in ("ran", "ok", "started", "switches", "probes", "log_limits_line")},
        "runtime_manifest_sha256": sha256_file(out / MANIFEST_NAME),
        "native_swaps_sha256": sha256_file(out / "native-swaps.json"),
        "licences_index_sha256": sha256_file(licences_index),
        "unscanned_native": unscanned,
        "crate_sources": sources,
        "inventory_scope": inventory_scope(),
        "reproduced": "not done",
    }
    if given:
        record["manual_checks"] = given
    return record


# -- checks of a prebuilt image -----------------------------------------------------------------

def _read_member(archive: tarfile.TarFile, name: str) -> bytes:
    try:
        member = archive.getmember(name)
    except KeyError:
        raise SystemExit(f"the OCI layout has no {name}") from None
    if not member.isfile():
        raise SystemExit(f"{name} in the OCI layout is not a plain file")
    handle = archive.extractfile(member)
    assert handle is not None
    return handle.read()


def _blob(digest: str) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(digest)):
        raise SystemExit(f"{digest!r} is not a sha256 digest")
    return f"blobs/sha256/{digest[7:]}"


def release_record_problems(record: dict) -> list[str]:
    """A record of a release-mode build holds a clean source, a passed engine input check and a build host that
    passes the release checks. The typed SHA-256 proves the bytes, not that they came from a release build."""
    problems = []
    if record.get("clean") is not True:
        problems.append("clean is not true")
    engine = record.get("engine_check")
    if not isinstance(engine, dict) or engine.get("ran") is not True or engine.get("ok") is not True:
        problems.append("the engine input check did not run or did not pass")
    host = record.get("build_host")
    if not isinstance(host, dict) or not host:
        problems.append("there is no build_host")
    elif host_problems(host):
        problems.append("the build host does not pass the release checks")
    return problems


def check_prebuilt(tar: Path, typed: str, record: dict, digests: dict, image: str, native_swaps: Path) -> None:
    """The first failure ends the check, before anything is unpacked or scanned."""
    if not SHA256.fullmatch(typed):
        raise SystemExit("the typed SHA-256 is not 64 lowercase hex characters")
    actual = sha256_file(tar)
    if actual != typed:
        raise SystemExit(f"the tar's SHA-256 is {actual}, not the typed {typed}")
    problems = release_record_problems(record)
    if problems:
        raise SystemExit("the release record is not that of a release build: " + "; ".join(problems))
    if record.get("tar_sha256") != actual:
        raise SystemExit(f"the tar's SHA-256 is {actual}, but the release record says {record.get('tar_sha256')}")
    if not native_swaps.is_file() or sha256_file(native_swaps) != record.get("native_swaps_sha256"):
        raise SystemExit("native-swaps.json is not the file the release record names")
    if record.get("digests") != digests:
        raise SystemExit("digests.json is not the content the release record holds")
    if digests.get("image") != image:
        raise SystemExit(f"digests.json names {digests.get('image')!r}, not {image!r}")
    with tarfile.open(tar) as archive:
        index = json.loads(_read_member(archive, "index.json"))
        manifests = index.get("manifests", [])
        if len(manifests) != 1:
            raise SystemExit("the OCI index does not hold exactly one manifest")
        wanted = manifests[0].get("digest")
        recomputed = "sha256:" + hashlib.sha256(_read_member(archive, _blob(wanted))).hexdigest()
    if recomputed != wanted:
        raise SystemExit(f"the manifest blob hashes to {recomputed}, the index names {wanted}")
    if recomputed != digests.get("manifest_digest"):
        raise SystemExit(f"the manifest digest of the OCI layout is {recomputed}, digests.json says {digests.get('manifest_digest')}")


def unpack(tar: Path, record: dict, digests: dict, out: Path) -> None:
    """Unpack the one layer below *out* (no member is run; links and paths must stay inside), then check the
    runtime's file list and manifest against the record."""
    with tarfile.open(tar) as archive:
        manifest = json.loads(_read_member(archive, _blob(digests["manifest_digest"])))
        layers = manifest.get("layers", [])
        if len(layers) != 1 or layers[0].get("digest") != digests.get("compressed_layer_digest"):
            raise SystemExit("the manifest does not hold the one layer digests.json names")
        layer = _read_member(archive, _blob(layers[0]["digest"]))
    if "sha256:" + hashlib.sha256(layer).hexdigest() != layers[0]["digest"]:
        raise SystemExit("the layer does not hash to its digest")
    out.mkdir(parents=True)
    layer_file = out.parent / (out.name + ".layer.tar.gz")
    layer_file.write_bytes(layer)
    try:
        with tarfile.open(layer_file, "r:gz") as inner:
            inner.extractall(out, filter="data")
    finally:
        layer_file.unlink()
    runtime = out / "runtime"
    if not runtime.is_dir():
        raise SystemExit("the layer has no runtime/ folder")
    listing = file_list(runtime)
    got = hashlib.sha256(listing.encode("utf-8")).hexdigest()
    if got != record.get("file_list_sha256"):
        raise SystemExit(f"the unpacked files hash to a list of SHA-256 {got}, the release record says {record.get('file_list_sha256')}")
    manifest_file = runtime / MANIFEST_NAME
    if not manifest_file.is_file() or sha256_file(manifest_file) != record.get("runtime_manifest_sha256"):
        raise SystemExit("RUNTIME-MANIFEST.json is not the file the release record names")
    if json.loads(manifest_file.read_text(encoding="utf-8")).get("file_list_sha256") != got:
        raise SystemExit("RUNTIME-MANIFEST.json does not carry the file list's SHA-256")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    pre = sub.add_parser("preflight")
    pre.add_argument("--repo", type=Path, required=True)
    pre.add_argument("--out", type=Path, required=True)
    pre.add_argument("--script", type=Path, required=True)
    pre.add_argument("--mac-dir", type=Path, required=True)
    lst = sub.add_parser("file-list")
    lst.add_argument("runtime", type=Path)
    lst.add_argument("list_file", type=Path)
    rec = sub.add_parser("record")
    rec.add_argument("out", type=Path)
    rec.add_argument("--runtime", type=Path, required=True, help="the runtime tree: its Rust standard library copies are listed as unscanned")
    rec.add_argument("--inventory", type=Path, default=DEFAULT_INVENTORY)
    rec.add_argument("--rust-crates", type=Path, default=None, dest="rust_crates",
                     help="the crate lists of the dists without a wheel SBOM (default: rust-crates.json next to this tool)")
    rec.add_argument("--manual-check", type=Path, action="append", default=[], dest="checks", metavar="FILE",
                     help="a JSON file with one manual check (repeatable)")
    early = sub.add_parser("check-manual")
    early.add_argument("--inventory", type=Path, default=DEFAULT_INVENTORY)
    early.add_argument("--manual-check", type=Path, action="append", default=[], dest="checks", metavar="FILE")
    chk = sub.add_parser("check-prebuilt")
    chk.add_argument("--tar", type=Path, required=True)
    chk.add_argument("--sha256", required=True)
    chk.add_argument("--record", type=Path, required=True)
    chk.add_argument("--digests", type=Path, required=True)
    chk.add_argument("--image", required=True)
    chk.add_argument("--native-swaps", type=Path, required=True)
    unp = sub.add_parser("unpack")
    unp.add_argument("--tar", type=Path, required=True)
    unp.add_argument("--record", type=Path, required=True)
    unp.add_argument("--digests", type=Path, required=True)
    unp.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "preflight":
            preflight(args.repo, args.out, args.script, args.mac_dir)
        elif args.command == "file-list":
            listing = file_list(args.runtime)
            args.list_file.write_text(listing, encoding="utf-8")
            print(hashlib.sha256(listing.encode("utf-8")).hexdigest())
        elif args.command == "record":
            record = build_record(args.out, args.runtime, args.inventory, checks=args.checks, rust_crates=args.rust_crates)
            (args.out / "release-record.json").write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        elif args.command == "check-manual":
            check_manual(args.inventory, args.checks)
        elif args.command == "check-prebuilt":
            check_prebuilt(args.tar, args.sha256, json.loads(args.record.read_text(encoding="utf-8")),
                           json.loads(args.digests.read_text(encoding="utf-8")), args.image, args.native_swaps)
        else:
            unpack(args.tar, json.loads(args.record.read_text(encoding="utf-8")),
                   json.loads(args.digests.read_text(encoding="utf-8")), args.out)
    except SystemExit as error:
        print(f"release_record {args.command}: {error}", file=sys.stderr)
        return 2 if args.command == "preflight" else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
