"""Install the pinned Python archive and prepare the native Mac runtime."""
from __future__ import annotations

import argparse
import base64
import contextlib
import csv
import ctypes
import hashlib
import io
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath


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
    def filter_member(member: tarfile.TarInfo, directory: str) -> tarfile.TarInfo | None:
        if member.name.startswith("/"):
            raise tarfile.AbsolutePathError(member)
        return tarfile.data_filter(member, directory)

    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(dest, filter=filter_member)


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


def otool(flag: str, path: Path) -> str:
    return subprocess.check_output(["otool", "-arch", "all", flag, str(path)], text=True)


def otool_sections(output: str) -> list[list[str]]:
    sections: list[list[str]] = []
    for line in output.splitlines():
        if line.endswith(":") and not line[0].isspace():
            sections.append([])
        elif line.strip():
            sections[-1].append(line.strip())
    return sections


def dylib_loads(path: Path) -> list[tuple[str | None, list[str]]]:
    libraries = otool_sections(otool("-L", path))
    identities = otool_sections(otool("-D", path))
    if not libraries or len(libraries) != len(identities):
        raise SystemExit(f"{path}: could not read Mach-O dependency and install name sections")
    loads = []
    for names, ids in zip(libraries, identities, strict=True):
        dependencies = [line.rsplit(" (compatibility version ", 1)[0] for line in names]
        identity = ids[0] if ids else None
        if identity is not None:
            if len(ids) != 1 or not dependencies or dependencies[0] != identity:
                raise SystemExit(f"{path}: could not identify LC_ID_DYLIB in the library listing")
            dependencies.pop(0)
        loads.append((identity, sorted(dependencies)))
    return loads


def dylib_shape(path: Path) -> dict:
    loads = dylib_loads(path)
    headers = re.findall(r"^\s*MH_MAGIC(?:_64)?\s+(\S+)\s+(\S+)", otool("-hv", path), re.MULTILINE)
    minimums = re.findall(r"^\s*minos\s+([0-9.]+)\s*$", otool("-l", path), re.MULTILINE)
    if len(loads) != 1 or loads[0][0] is None:
        raise SystemExit(f"{path}: could not read one dylib install_name")
    if len(headers) != 1:
        raise SystemExit(f"{path}: could not read one dylib arch")
    if len(minimums) != 1:
        raise SystemExit(f"{path}: could not read one dylib minos")
    cpu, subtype = headers[0]
    arch = "arm64e" if cpu == "ARM64" and subtype == "E" else cpu.lower()
    install_name, dependencies = loads[0]
    return {"install_name": install_name, "arch": arch, "minos": minimums[0], "dependencies": dependencies}


def compare_shape(before: Path, after: Path) -> tuple[dict, dict]:
    original = dylib_shape(before)
    replacement = dylib_shape(after)
    for field in original:
        if original[field] != replacement[field]:
            raise SystemExit(f"{before.name}: {field} changed from {original[field]!r} to {replacement[field]!r}")
    return original, replacement



def update_records(
    site: Path, replacements: dict[str, tuple[str, int]], drop: Callable[[str], bool] = lambda name: name == "vllm/vllm-rs"
) -> list[str]:
    changed = []
    for record in sorted(site.glob("*.dist-info/RECORD")):
        lines = record.read_bytes().splitlines(keepends=True)
        rows = csv.reader(line.decode("utf-8") for line in lines)
        updated = []
        start = 0
        for row in rows:
            name = row[0] if row else None
            if name in replacements:
                digest, size = replacements[name]
                encoded = base64.urlsafe_b64encode(bytes.fromhex(digest)).decode("ascii").rstrip("=")
                ending = re.search(rb"\r\n$|[\r\n]$", lines[rows.line_num - 1])
                ending = ending[0].decode("ascii") if ending else ""
                line = io.StringIO(newline="")
                csv.writer(line).writerow([name, f"sha256={encoded}", size])
                updated.append((line.getvalue().removesuffix("\r\n") + ending).encode("utf-8"))
            elif not (name is not None and drop(name)):
                updated.extend(lines[start:rows.line_num])
            start = rows.line_num
        original = b"".join(lines)
        result = b"".join(updated)
        if result != original:
            record.write_bytes(result)
            changed.append(record.relative_to(site).as_posix())
    return changed


def remove_vllm_rs(site: Path) -> None:
    relative = "vllm/vllm-rs"
    try:
        (site / relative).unlink()
        print(f"removed {relative}")
    except FileNotFoundError:
        print(f"{relative} is already absent")
    update_records(site, {})


#: What the build takes out of the installed tree, in this order. Each entry names the
#: files (a path or a ``*``-pattern, relative to the site), why they go and when to undo it.
REMOVALS = (
    {
        "library": "vllm-rs",
        "paths": ("vllm/vllm-rs",),
        "reason": "the Rust front-end binary is not used by the Mac runtime",
        "undo_when": "the Mac runtime serves through the vllm-rs front end",
    },
    {
        "library": "torchcodec",
        "paths": ("torchcodec", "torchcodec-*.dist-info"),
        "reason": "the engine accepts text and images only; the audio and video decoders are not installed",
        "undo_when": "a release serves audio or video and takes the upstream fixes first",
    },
    {
        "library": "orjson",
        "paths": ("orjson", "orjson-*.dist-info"),
        "reason": "the four vLLM files that imported it use the standard json module (patch set vllm_text_and_images_only)",
        "undo_when": "the vLLM patch no longer replaces orjson",
    },
    {
        "library": "pillow-jpeg2000",
        "paths": ("PIL/Jpeg2KImagePlugin.py", "PIL/__pycache__/Jpeg2KImagePlugin.*.pyc"),
        "reason": "the engine accepts text and images only; JPEG 2000 images are not decoded",
        "undo_when": "a release accepts JPEG 2000 and takes the upstream fixes first",
    },
    {
        "library": "cpython-_uuid",
        "root": "python",
        "paths": ("lib/python3.12/lib-dynload/_uuid.cpython-312-darwin.so",),
        "reason": ("statically links randutils.c of libuuid 1.0.3 (GNU Lesser General Public License); "
                   "uuid.py falls back to pure Python without it (uuid.py lines 580-588 in CPython 3.12.16)"),
        "undo_when": "the licence text of randutils.c is in the licence folder and the image may carry it",
    },
)


def _inside(site: Path, path: Path) -> bool:
    return Path(os.path.realpath(path)).is_relative_to(Path(os.path.realpath(site)))


def _file_hashes(site: Path, target: Path) -> dict[str, str]:
    """sha256 of every file under ``target``; a symbolic link counts as the bytes of its link text."""
    members = [target] if target.is_symlink() or not target.is_dir() else sorted(target.rglob("*"))
    hashes = {}
    for member in members:
        if member.is_symlink():
            digest = hashlib.sha256(os.readlink(member).encode("utf-8")).hexdigest()
        elif member.is_file():
            digest = sha256(member)
        else:
            continue
        hashes[member.relative_to(site).as_posix()] = digest
    return hashes


def remove_unwanted(site: Path, python_root: Path | None = None) -> list[dict]:
    """Remove the files of ``REMOVALS`` and their RECORD lines; return one record for each.

    Every path is checked to lie inside its root (links resolved) before anything is deleted,
    and a path that does not is refused. A path that is already absent is logged, not an error.
    The root is the site, or, for an entry with ``"root": "python"``, the interpreter's folder
    (``python_root``; such an entry is skipped when none is given).
    """
    plan = []
    for entry in REMOVALS:
        root = python_root if entry.get("root") == "python" else site
        if root is None:
            print(f"{entry['library']}: no interpreter folder given, skipped")
            continue
        targets = []
        for pattern in entry["paths"]:
            if pattern.startswith("/") or ".." in Path(pattern).parts:
                raise SystemExit(f"{entry['library']}: {pattern} is not a path inside {root}")
            for target in sorted(root.glob(pattern)):
                if not _inside(root, target):
                    raise SystemExit(f"{entry['library']}: {target} resolves outside {root}; nothing was removed")
                targets.append(target)
            if not any(root.glob(pattern)):
                print(f"{pattern} is already absent")
        plan.append((entry, root, targets))
    results = []
    for entry, root, targets in plan:
        files = {}
        names = []
        for target in targets:
            files.update(_file_hashes(root, target))
            names.append(target.relative_to(root).as_posix())
        for target in targets:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()
            print(f"removed {target.relative_to(root).as_posix()}")
        gone = tuple(names)
        records = []
        for record in sorted(site.glob("*.dist-info/RECORD")) if root == site else []:
            records.extend(update_records_of(site, record, gone))
        results.append(
            {
                "library": entry["library"],
                "action": "removed",
                "files": files,
                "records_updated": sorted(set(records)),
                "reason": entry["reason"],
                "undo_when": entry["undo_when"],
            }
        )
    return results


def update_records_of(site: Path, record: Path, gone: tuple[str, ...]) -> list[str]:
    """Drop the RECORD lines of removed paths (and of what lay under them) from one RECORD file."""
    if not gone or not record.exists():
        return []
    rows_gone = lambda name: any(name == path or name.startswith(path + "/") for path in gone)  # noqa: E731
    before = record.read_bytes()
    lines = before.splitlines(keepends=True)
    kept = []
    start = 0
    rows = csv.reader(line.decode("utf-8") for line in lines)
    for row in rows:
        name = row[0] if row else None
        if not (name is not None and rows_gone(name)):
            kept.extend(lines[start:rows.line_num])
        start = rows.line_num
    after = b"".join(kept)
    if after == before:
        return []
    record.write_bytes(after)
    return [record.relative_to(site).as_posix()]


def remove_and_record(site: Path, report: Path, python_root: Path | None = None) -> None:
    """The build step: ``remove_unwanted`` and append the records to the swap report."""
    results = remove_unwanted(site, python_root)
    existing = json.loads(report.read_text(encoding="utf-8")) if report.exists() else []
    report.write_text(json.dumps(existing + results, indent=2) + "\n", encoding="utf-8")


def verify_signature(path: Path) -> None:
    verify = ["codesign", "--verify", str(path)]
    if subprocess.run(verify, capture_output=True, check=False).returncode:
        subprocess.run(["codesign", "--force", "--sign", "-", str(path)], check=True)
        subprocess.run(verify, check=True)


def install_swap(site: Path, built: Path, expected: dict[str, str], library: str,
                 pin: dict, undo_when: str) -> dict:
    originals = check_originals(site, expected)
    comparisons = {
        name: compare_shape(site / name, built / Path(name).name)
        for name in originals
    }
    files = {}
    replacements = {}
    for name, old_sha256 in originals.items():
        target = site / name
        before, after = comparisons[name]
        shutil.copyfile(built / target.name, target)
        verify_signature(target)
        new_sha256 = sha256(target)
        replacements[name] = (new_sha256, target.stat().st_size)
        files[name] = {
            "old_sha256": old_sha256, "new_sha256": new_sha256,
            "install_name": after["install_name"], "arch": after["arch"], "minos": after["minos"],
            "dependencies_before": before["dependencies"], "dependencies_after": after["dependencies"],
        }
    return {
        "library": library, "version": pin["version"], "tag": pin["tag"], "commit": pin["commit"],
        "archive": {"url": pin["url"], "sha256": pin["sha256"]},
        "files": files, "records": update_records(site, replacements), "undo_when": undo_when,
        "release_signature": "none",
    }


BROTLI_COMMON = "libbrotlicommon.1.2.0.dylib"
BROTLI_DECODER = "libbrotlidec.1.2.0.dylib"
OPENSSL_CRYPTO = "libcrypto.4.dylib"
OPENSSL_SSL = "libssl.4.dylib"


def dylib_linker_identity(path: Path) -> list[str]:
    sections = otool_sections(otool("-L", path))
    identity = re.fullmatch(r"(.+) \(compatibility version ([0-9.]+), current version ([0-9.]+)\)", sections[0][0])
    if not identity:
        raise SystemExit(f"{path}: could not read dylib linker identity")
    name, compatibility, current = identity.groups()
    return ["-install_name", name, "-compatibility_version", compatibility, "-current_version", current]


def build_brotli(source: Path, built: Path, originals: Path) -> None:
    env = {**os.environ, "MACOSX_DEPLOYMENT_TARGET": "11.0"}
    clang = ["clang", "-arch", "arm64", "-O2", "-fPIC", "-dynamiclib", "-I", str(source / "c/include")]
    common = built / BROTLI_COMMON
    # Link the decoder against the common library's loader-relative install name,
    # then restore the common library's own ID to the name used in the Pillow wheel.
    common_identity = dylib_linker_identity(originals / BROTLI_COMMON)
    decoder_identity = dylib_linker_identity(originals / BROTLI_DECODER)
    common_sources = sorted(str(path) for path in (source / "c/common").glob("*.c"))
    decoder_sources = sorted(str(path) for path in (source / "c/dec").glob("*.c"))
    subprocess.run([
        *clang, "-install_name", f"@loader_path/{BROTLI_COMMON}", *common_identity[2:],
        "-Wl,-headerpad_max_install_names", "-o", str(common), *common_sources,
    ], env=env, check=True)
    subprocess.run([
        *clang, *decoder_identity, "-o", str(built / BROTLI_DECODER), *decoder_sources, str(common),
    ], env=env, check=True)
    subprocess.run(["install_name_tool", "-id", common_identity[1], str(common)], check=True)


def build_openssl(source: Path, built: Path, originals: Path, version: str) -> dict[str, str]:
    if not re.fullmatch(r"4\.1\.\d+", version):
        raise SystemExit(f"OpenSSL {version}: the swap requires the 4.1 line")
    env = {**os.environ, "MACOSX_DEPLOYMENT_TARGET": "15.0", "CC": "clang"}
    subprocess.run([
        "./Configure", "darwin64-arm64-cc", "shared", "no-tests", "no-docs", "no-ssl3",
        "no-ssl3-method", "no-zlib", "--prefix=/var/empty", "--openssldir=/var/empty",
        "-Wl,-headerpad_max_install_names",
    ], cwd=source, env=env, check=True)
    subprocess.run(["make", f"-j{os.cpu_count() or 1}", "build_libs"], cwd=source, env=env, check=True)
    crypto = source / OPENSSL_CRYPTO
    get_version = ctypes.CDLL(str(crypto)).OpenSSL_version
    get_version.restype = ctypes.c_char_p
    reported = get_version(0).decode("ascii")
    if reported.split()[:2] != ["OpenSSL", version]:
        raise SystemExit(f"{crypto.name}: expected OpenSSL {version} in the 4.1 line; got {reported}")

    directories = {}
    # OpenSSL_version selectors OPENSSL_DIR and OPENSSL_MODULES_DIR.
    for selector, field in ((4, "OPENSSLDIR"), (8, "MODULESDIR")):
        reported = get_version(selector).decode("ascii")
        match = re.fullmatch(rf'{field}: "([^"]+)"', reported)
        directory = Path(match[1]) if match else None
        if directory is None or not directory.is_relative_to("/var/empty") or ".." in directory.parts:
            raise SystemExit(f"{crypto.name}: {field} must be under /var/empty; got {reported}")
        directories[field] = match[1]

    # Leave the dylib loaded by ctypes untouched while editing the staged copies.
    shutil.copyfile(crypto, built / OPENSSL_CRYPTO)
    shutil.copyfile(source / OPENSSL_SSL, built / OPENSSL_SSL)
    crypto = built / OPENSSL_CRYPTO
    ssl = built / OPENSSL_SSL
    crypto_id = dylib_linker_identity(originals / OPENSSL_CRYPTO)[1]
    ssl_id = dylib_linker_identity(originals / OPENSSL_SSL)[1]
    [(ssl_build_id, deps)] = dylib_loads(ssl)
    crypto_deps = [dependency for dependency in deps if Path(dependency).name == OPENSSL_CRYPTO]
    if ssl_build_id is None or len(crypto_deps) != 1:
        raise SystemExit(f"{ssl.name}: expected one dependency on {OPENSSL_CRYPTO}")
    new_reference = f"@loader_path/{OPENSSL_CRYPTO}"
    change = ["-change", crypto_deps[0], new_reference] if crypto_deps[0] != new_reference else []
    subprocess.run(["install_name_tool", "-id", crypto_id, str(crypto)], check=True)
    subprocess.run(["install_name_tool", "-id", ssl_id, *change, str(ssl)], check=True)
    return directories


LIBJPEG = "libjpeg.62.4.0.dylib"
#: The install name and linker versions of the Pillow wheel's file (checked against the wheel in the build).
LIBJPEG_IDENTITY = ("/DLC/PIL/.dylibs/libjpeg.62.4.0.dylib", "62.0.0", "62.4.0")
LIBJPEG_OPTIONS = (
    "-DCMAKE_BUILD_TYPE=Release", "-DENABLE_SHARED=1", "-DENABLE_STATIC=0", "-DWITH_TURBOJPEG=0",
    "-DWITH_JPEG7=0", "-DWITH_JPEG8=0", "-DWITH_SIMD=1", "-DREQUIRE_SIMD=1",
    "-DCMAKE_OSX_ARCHITECTURES=arm64", "-DCMAKE_OSX_DEPLOYMENT_TARGET=11.0",
    # Room to set the original install name afterwards.
    "-DCMAKE_SHARED_LINKER_FLAGS=-Wl,-headerpad_max_install_names",
)
MINIMAL_PATH = "/usr/bin:/bin"
#: Largest mean absolute pixel difference (0-255) between a source image and its decoded JPEG that the Pillow
#: check accepts. The real trial measured 0.288 to 0.854 (quality 85, the draft() at half size being the largest);
#: a decoder that returns flat grey measures about 64.
PILLOW_MAX_MEAN_DIFFERENCE = 2.0
PILLOW_TIMEOUT_SECONDS = 120
CMAKE_PREFIX = "cmake/data/"


def unpack_cmake(archives: Path, pin: dict, dest: Path) -> Path:
    """Unpack the pinned CMake wheel (sha256 checked first) into ``dest``, restoring the execute bits."""
    wheel = checked_archive(archives, pin)
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(wheel) as archive:
        for info in archive.infolist():
            name = PurePosixPath(info.filename)
            if name.is_absolute() or ".." in name.parts:
                raise SystemExit(f"{wheel.name}: member {info.filename} lies outside the extraction folder")
            if not info.filename.startswith(CMAKE_PREFIX):
                continue
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise SystemExit(f"{wheel.name}: member {info.filename} is a symbolic link")
            target = dest / info.filename
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("wb") as out:
                shutil.copyfileobj(source, out)
            target.chmod(mode & 0o755 | 0o600)
    cmake = dest / pin["binary"]
    if not cmake.is_file() or not os.access(cmake, os.X_OK):
        raise SystemExit(f"{wheel.name}: {pin['binary']} is not an executable file")
    return cmake


@contextlib.contextmanager
def cmake_tool(archives: Path, pin: dict, site: Path, parent: Path) -> Iterator[Path]:
    """The pinned CMake in a temporary folder outside the runtime; the folder is deleted afterwards."""
    with tempfile.TemporaryDirectory(prefix="cmake-tool-", dir=parent) as folder:
        if _inside(site, Path(folder)):
            raise SystemExit(f"{folder}: the CMake folder must lie outside the runtime")
        yield unpack_cmake(archives, pin, Path(folder))


def cmake_wheel_members(archives: Path, pin: dict) -> list[str]:
    """The file names the CMake wheel puts under ``cmake/data/`` (the wheel's sha256 is checked first)."""
    with zipfile.ZipFile(checked_archive(archives, pin)) as archive:
        return sorted(info.filename for info in archive.infolist()
                      if info.filename.startswith(CMAKE_PREFIX) and not info.is_dir())


def nm_symbols(path: Path, *flags: str) -> list[tuple[str, str]]:
    """``(type, name)`` of each symbol line that ``nm`` prints."""
    symbols = []
    for line in subprocess.check_output(["nm", *flags, str(path)], text=True).splitlines():
        parts = line.split()
        if len(parts) == 3 and len(parts[1]) == 1:
            symbols.append((parts[1], parts[2]))
    return symbols


def dylib_rpaths(path: Path) -> list[str]:
    return re.findall(r"cmd LC_RPATH\n\s+cmdsize \d+\n\s+path (.+?) \(offset \d+\)", otool("-l", path))


LIBJPEG_VERSION = re.compile(rb"libjpeg-turbo version (\d+\.\d+\.\d+) \(build (\d+)\)")


def libjpeg_version(path: Path) -> tuple[str, str] | None:
    found = LIBJPEG_VERSION.search(path.read_bytes())
    return (found[1].decode("ascii"), found[2].decode("ascii")) if found else None


def check_libjpeg(original: Path | None, built: Path, pin: dict) -> dict:
    """The libjpeg-only checks: linker versions, exports, Neon code and the version string of the new file.

    Without an original (the standalone build) the install name and versions are compared with ``LIBJPEG_IDENTITY``
    and the exports are not compared."""
    after = dylib_linker_identity(built)
    if original is not None:
        before = dylib_linker_identity(original)
    else:
        before = ["-install_name", LIBJPEG_IDENTITY[0], "-compatibility_version", LIBJPEG_IDENTITY[1],
                  "-current_version", LIBJPEG_IDENTITY[2]]
    for field, index in (("compatibility version", 3), ("current version", 5)):
        if before[index] != after[index]:
            raise SystemExit(f"{LIBJPEG}: {field} changed from {before[index]!r} to {after[index]!r}")
    exports_after = set(nm_symbols(built, "-gU"))
    added = []
    if original is not None:
        exports_before = set(nm_symbols(original, "-gU"))
        if exports_before - exports_after:
            lost = sorted(f"{name} ({kind})" for kind, name in exports_before - exports_after)
            raise SystemExit(f"{LIBJPEG}: exports missing or changed in the new file: {lost}")
        added = sorted(name for _, name in exports_after - exports_before)
    neon = sorted(
        name for kind, name in nm_symbols(built) if kind == "t" and re.fullmatch(r"_jsimd_\w+_neon", name)
    )
    if not neon:
        raise SystemExit(f"{LIBJPEG}: the new file has no local jsimd_*_neon symbol")
    found = libjpeg_version(built)
    if found is None or found[0] != pin["version"]:
        shown = found[0] if found else "none"
        raise SystemExit(f"{LIBJPEG}: version string says libjpeg-turbo {shown}, expected {pin['version']}")
    if found[1] != pin["build"]:
        raise SystemExit(f"{LIBJPEG}: build string says {found[1]}, expected {pin['build']}")
    return {
        "compatibility_version": after[3], "current_version": after[5],
        "version_string": f"libjpeg-turbo version {pin['version']} (build {pin['build']})",
        "exports_added": added,
        "neon_symbols": len(neon),
    }


LIBJPEG_LICENCE_FILES = ("LICENSE.md", "README.ijg")


def libjpeg_licence_files(source: Path) -> dict:
    """Path inside the archive and sha256 of each licence file; refused if one is missing."""
    found = {}
    for name in LIBJPEG_LICENCE_FILES:
        path = source / name
        if not path.is_file():
            raise SystemExit(f"{source.name}: the archive has no {name}")
        found[name] = {"path": f"{source.name}/{name}", "sha256": sha256(path)}
    return found


def copy_licences(licences: dict, source: Path, dest: Path, runtime: Path) -> None:
    """Copy the licence files byte for byte into ``dest`` (never under the runtime) and name the copies."""
    if _inside(runtime, dest):
        raise SystemExit(f"{dest}: the licence copies must lie outside the runtime")
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for name, record in licences.items():
        shutil.copyfile(source / name, dest / name)
        if sha256(dest / name) != record["sha256"]:
            raise SystemExit(f"{dest / name}: the copy differs from the archive's {name}")
        record["copy"] = f"licences/{dest.name}/{name}"
        record["copy_sha256"] = record["sha256"]


def sdk_version(env: dict) -> tuple[str, str]:
    """The SDK version from ``xcrun --show-sdk-version``; where that fails, from the SDKSettings.json of
    ``xcrun --show-sdk-path`` (some hosts cannot answer the first). Returns the version and what it came from."""
    try:
        return subprocess.check_output(["xcrun", "--show-sdk-version"], text=True, env=env,
                                       stderr=subprocess.DEVNULL).strip(), "xcrun --show-sdk-version"
    except subprocess.CalledProcessError:
        path = subprocess.check_output(["xcrun", "--show-sdk-path"], text=True, env=env).strip()
        settings = json.loads((Path(path) / "SDKSettings.json").read_text(encoding="utf-8"))
        return settings["Version"], "SDKSettings.json of xcrun --show-sdk-path"


def build_libjpeg_turbo(source: Path, built: Path, original: Path | None, cmake: Path, pin: dict, tool: dict) -> dict:
    """Build the library with the unpacked CMake in a minimal environment.

    The environment is PATH (the CMake folder, then /usr/bin:/bin) and HOME (the temporary folder); nothing else is
    inherited. The deployment target and architecture go in as -D options."""
    licences = libjpeg_licence_files(source)
    env = {"PATH": f"{cmake.parent}:{MINIMAL_PATH}", "HOME": str(built.parent)}
    options = [*LIBJPEG_OPTIONS, f"-DBUILD={pin['build']}"]
    tree = built.parent / f"cmake-{built.name}"
    subprocess.run([str(cmake), "-S", str(source), "-B", str(tree), *options], env=env, check=True)
    subprocess.run([str(cmake), "--build", str(tree), "--target", "jpeg", "--parallel", str(os.cpu_count() or 1)],
                   env=env, check=True)
    compiler = subprocess.check_output(["cc", "--version"], text=True, env=env).splitlines()[0]
    sdk, sdk_source = sdk_version(env)
    product = built / LIBJPEG
    shutil.copyfile(tree / LIBJPEG, product)
    install_name = dylib_linker_identity(original)[1] if original is not None else LIBJPEG_IDENTITY[0]
    subprocess.run(["install_name_tool", "-id", install_name, str(product)], env=env, check=True)
    return {
        **check_libjpeg(original, product, pin),
        "build_tool": {"name": "cmake", "version": tool["version"], "file": tool["file"], "sha256": tool["sha256"]},
        "configure_options": options,
        "build_environment": sorted(env),
        "compiler": compiler,
        "sdk_version": sdk,
        "sdk_version_source": sdk_source,
        "rpaths_before": dylib_rpaths(original) if original is not None else None,
        "rpaths_after": dylib_rpaths(product),
        "licence_files": licences,
    }


def build_libjpeg_standalone(archive: Path, wheel: Path, out: Path, pins: dict) -> str:
    """Build the pinned libjpeg-turbo outside any runtime with the same function the build uses; return its sha256."""
    pin, tool = pins["sources"]["libjpeg_turbo"], pins["tools"]["cmake"]
    checked_archive(archive.parent, {**pin, "file": archive.name})
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as work:
        extract_archive(archive, Path(work))
        built = Path(work) / "built"
        built.mkdir()
        with cmake_tool(wheel.parent, {**tool, "file": wheel.name}, out, Path(work)) as cmake:
            build_libjpeg_turbo(Path(work) / f"libjpeg-turbo-{pin['version']}", built, None, cmake, pin, tool)
        shutil.copyfile(built / LIBJPEG, out / LIBJPEG)
    return sha256(out / LIBJPEG)


PILLOW_CHECK = r"""
import ctypes, hashlib, io, json, os, sys
site, target, want_sha, limit = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
sys.path.insert(0, site)
def refuse(step, message):
    print(f"{step}: {message}", file=sys.stderr)
    sys.exit(1)
try:
    from PIL import Image, features
    import PIL
except Exception as exc:
    refuse("load Pillow", repr(exc))
if not os.path.realpath(PIL.__file__).startswith(os.path.realpath(site) + os.sep):
    refuse("load Pillow", f"Pillow was loaded from {PIL.__file__}, not from the site")
libc = ctypes.CDLL(None)
libc._dyld_get_image_name.restype = ctypes.c_char_p
images = [libc._dyld_get_image_name(i).decode() for i in range(libc._dyld_image_count())]
jpeg = [os.path.realpath(name) for name in images if os.path.basename(name).startswith("libjpeg")]
want = os.path.realpath(os.path.join(site, target))
if jpeg != [want]:
    refuse("(a) loaded libjpeg image", f"expected only {want}, loaded {jpeg}")
with open(want, "rb") as stream:
    got = hashlib.sha256(stream.read()).hexdigest()
if got != want_sha:
    refuse("(a) loaded libjpeg image", f"sha256 {got} is not the swapped file's {want_sha}")

W, H = 128, 96
source = Image.frombytes("RGB", (W, H), bytes(v for y in range(H) for x in range(W) for v in (x * 2, y * 2, x + y)))

def mean_difference(a, b):
    left, right = a.tobytes(), b.tobytes()
    if len(left) != len(right):
        raise ValueError("the pixel data differ in length")
    return sum(abs(p - q) for p, q in zip(left, right)) / len(left)

def encoded(image, **options):
    data = io.BytesIO()
    image.save(data, "JPEG", quality=85, **options)
    return data.getvalue()

differences = {}
for step, image, options in (
    ("(b) baseline 4:2:0 JPEG", source, {"subsampling": 2, "progressive": False}),
    ("(b) baseline 4:4:4 JPEG", source, {"subsampling": 0, "progressive": False}),
    ("(b) progressive 4:2:0 JPEG", source, {"subsampling": 2, "progressive": True}),
    ("(b) progressive 4:4:4 JPEG", source, {"subsampling": 0, "progressive": True}),
    ("(b) grayscale JPEG", source.convert("L"), {"progressive": False}),
):
    try:
        again = Image.open(io.BytesIO(encoded(image, **options)))
        again.load()
        if again.size != image.size or again.mode != image.mode:
            refuse(step, f"came back as {again.mode} {again.size}, wrote {image.mode} {image.size}")
        differences[step] = mean_difference(image, again)
    except Exception as exc:
        refuse(step, repr(exc))
    if differences[step] > limit:
        refuse(step, f"mean absolute pixel difference {differences[step]:.3f} is above {limit}")
step = "(b) draft() at half size"
try:
    half = Image.open(io.BytesIO(encoded(source, subsampling=2, progressive=False)))
    half.draft("RGB", (W // 2, H // 2))
    half.load()
    if half.size != (W // 2, H // 2) or half.mode != "RGB":
        refuse(step, f"came back as {half.mode} {half.size}")
    differences[step] = mean_difference(source.resize(half.size, Image.BOX), half)
except Exception as exc:
    refuse(step, repr(exc))
if differences[step] > limit:
    refuse(step, f"mean absolute pixel difference {differences[step]:.3f} is above {limit}")
print(json.dumps({"pillow_reports_version": features.version("libjpeg_turbo"),
                  "mean_differences": {k: round(v, 3) for k, v in differences.items()}}))
"""


def check_pillow(site: Path, target: str, new_sha256: str) -> dict:
    """Load Pillow from the site in a fresh interpreter, prove it uses the swapped file and decodes with it."""
    with tempfile.TemporaryDirectory() as home:
        env = {"PATH": MINIMAL_PATH, "HOME": home, "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            run = subprocess.run(
                [sys.executable, "-I", "-B", "-c", PILLOW_CHECK, str(site), target, new_sha256,
                 str(PILLOW_MAX_MEAN_DIFFERENCE)],
                capture_output=True, text=True, check=False, env=env, timeout=PILLOW_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            raise SystemExit(f"Pillow check, step timeout: no answer within {PILLOW_TIMEOUT_SECONDS} s") from None
    if run.returncode:
        raise SystemExit(f"Pillow check, step {(run.stderr or 'failed').strip().splitlines()[-1]}")
    try:
        return json.loads(run.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        raise SystemExit(f"Pillow check, step report: no result in the output {run.stdout!r}") from None


def check_installed_libjpeg(installed: Path, new_sha256: str, pin: dict) -> None:
    """The file in the site, not the one in the build folder, has the pinned version and the recorded bytes."""
    found = libjpeg_version(installed)
    if found is None or found[0] != pin["version"]:
        shown = found[0] if found else "none"
        raise SystemExit(f"{installed.name}: the installed file says libjpeg-turbo {shown}, expected {pin['version']}")
    if sha256(installed) != new_sha256:
        raise SystemExit(f"{installed.name}: the installed file's sha256 is not the swapped file's {new_sha256}")


def _runtime_root(site: Path) -> Path:
    for parent in site.parents:
        if parent.name == "venv":
            return parent.parent
    return site


def cmake_paths(runtime: Path) -> set[str]:
    """Every path under the runtime with ``cmake`` in one of its components."""
    return {
        path.relative_to(runtime).as_posix() for path in runtime.rglob("*")
        if "cmake" in "/".join(path.relative_to(runtime).parts).lower()
    }


def check_no_cmake(runtime: Path, site: Path, before: set[str], members: list[str]) -> None:
    """Refuse if a member of the CMake wheel, or a new path with cmake in its name, lies under the runtime."""
    for root in {runtime, site}:
        for member in members:
            if os.path.lexists(root / member):
                raise SystemExit(f"{root / member}: a file of the CMake wheel lies under the runtime")
    new = sorted(cmake_paths(runtime) - before)
    if new:
        raise SystemExit(f"{runtime / new[0]}: a new path with cmake in its name lies under the runtime")


#: The report's name for a pin key, where they differ.
LIBRARY_NAMES = {"libjpeg_turbo": "libjpeg-turbo"}


def apply_swaps(site: Path, archives: Path, pins: dict, report: Path, tools: dict | None = None) -> None:
    """Replace the libraries. A refusal after the first swap leaves the site half swapped and the build stops."""
    libraries = ("brotli", "openssl", "libjpeg_turbo")
    checked = {library: checked_archive(archives, pins[library]) for library in libraries}
    if tools is None or "cmake" not in tools:
        raise SystemExit("libjpeg_turbo is built with the pinned cmake tool, and none is given")
    checked_archive(archives, tools["cmake"])
    for library in libraries:
        check_originals(site, pins[library]["targets"])
    runtime = _runtime_root(site)
    cmake_before = cmake_paths(runtime)
    results = []
    with tempfile.TemporaryDirectory(dir=report.resolve().parent) as work:
        for library in libraries:
            pin = pins[library]
            name = LIBRARY_NAMES.get(library, library)
            extract_archive(checked[library], Path(work))
            source = Path(work) / f"{name}-{pin['version']}"
            built = Path(work) / f"built-{library}"
            built.mkdir()
            originals = (site / next(iter(pin["targets"]))).parent
            details = {}
            if library == "brotli":
                build_brotli(source, built, originals)
            elif library == "openssl":
                details = build_openssl(source, built, originals, pin["version"])
                details["ca_store_note"] = (
                    "no default CA store; nothing in the agent or the Mac driver uses OpenCV or FFmpeg for network "
                    "access (vLLM fetches media with its own client)"
                )
            else:
                with cmake_tool(archives, tools["cmake"], site, Path(work)) as cmake:
                    details = build_libjpeg_turbo(source, built, originals / LIBJPEG, cmake, pin, tools["cmake"])
                copy_licences(details["licence_files"], source,
                              report.resolve().parent / "licences" / f"{name}-{pin['version']}", runtime)
            result = install_swap(site, built, pin["targets"], name, pin, pin["undo_when"])
            if library == "libjpeg_turbo":
                target = next(iter(pin["targets"]))
                new_sha256 = result["files"][target]["new_sha256"]
                check_installed_libjpeg(site / target, new_sha256, pin)
                checked_pillow = check_pillow(site, target, new_sha256)
                details["pillow_reports_version"] = checked_pillow["pillow_reports_version"]
                details["pillow_mean_differences"] = checked_pillow["mean_differences"]
            results.append({**result, **details})
    check_no_cmake(runtime, site, cmake_before, cmake_wheel_members(archives, tools["cmake"]))
    report.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


MACH_O_MAGIC = {b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe"}
FAT_MAGIC = {
    b"\xca\xfe\xba\xbe": ">I", b"\xca\xfe\xba\xbf": ">Q",
    b"\xbe\xba\xfe\xca": "<I", b"\xbf\xba\xfe\xca": "<Q",
}
ALLOWED_LOAD_PREFIXES = ("/usr/lib/", "/System/Library/", "@loader_path/", "@rpath/", "@executable_path/")


def is_mach_o(path: Path) -> bool:
    with path.open("rb") as stream:
        magic = stream.read(4)
        if magic in MACH_O_MAGIC:
            return True
        if magic not in FAT_MAGIC:
            return False
        # A Java class shares the 32-bit fat magic. Check the first slice's magic.
        offset_format = FAT_MAGIC[magic]
        stream.seek(16)
        raw_offset = stream.read(struct.calcsize(offset_format))
        if len(raw_offset) != struct.calcsize(offset_format):
            return False
        offset, = struct.unpack(offset_format, raw_offset)
        if offset < 28 or offset > path.stat().st_size - 4:
            return False
        stream.seek(offset)
        return stream.read(4) in MACH_O_MAGIC


ALLOWED_RPATH_PREFIXES = ("/usr/lib", "/System", "@loader_path", "@executable_path")


def allowed_rpath(rpath: str) -> bool:
    """A search path that stays: the system folders and the two paths relative to the file or the program."""
    if ".." in Path(rpath).parts and rpath.startswith("/"):
        return False
    for prefix in ALLOWED_RPATH_PREFIXES:
        if rpath == prefix or rpath.startswith(prefix + "/"):
            return True
    return False


def outside_rpaths(path: Path) -> list[str]:
    """The LC_RPATH entries of the file (one per slice and entry) that are not allowed."""
    return [rpath for rpath in dylib_rpaths(path) if not allowed_rpath(rpath)]


def runtime_mach_o_files(runtime: Path) -> Iterator[Path]:
    for path in sorted(runtime.rglob("*")):
        if not path.is_symlink() and path.is_file() and is_mach_o(path):
            yield path


def strip_file_rpaths(path: Path) -> list[str]:
    """Delete every library search path of the file that is not allowed; sign it again; return what was deleted.

    ``install_name_tool -delete_rpath`` is run once for each remaining entry (a universal file can list the same
    path in each slice), until none is left; a run that removes nothing stops the build."""
    deleted = []
    mode = path.stat().st_mode
    if not mode & stat.S_IWUSR:
        path.chmod(mode | stat.S_IWUSR)
    try:
        remaining = outside_rpaths(path)
        while remaining:
            subprocess.run(["install_name_tool", "-delete_rpath", remaining[0], str(path)],
                           check=True, capture_output=True)
            after = outside_rpaths(path)
            if len(after) >= len(remaining):
                raise SystemExit(f"{path}: the search path {remaining[0]} is still there after deleting it")
            deleted.extend(remaining[:len(remaining) - len(after)])
            remaining = after
        if deleted:
            subprocess.run(["codesign", "--force", "--sign", "-", str(path)], check=True, capture_output=True)
            subprocess.run(["codesign", "--verify", str(path)], check=True, capture_output=True)
    finally:
        path.chmod(mode)
    return deleted


def strip_rpaths(runtime: Path, report: Path, site: Path | None = None) -> list[dict]:
    """Delete the library search paths outside the bundle and the system from every Mach-O file of the runtime.

    A file that lies in the site has its dist-info RECORD line updated, as the swaps do. The result is appended
    to the report (the same JSON list the swaps write)."""
    if not runtime.is_dir():
        raise SystemExit(f"{runtime}: expected a runtime directory")
    if site is None:
        found = sorted(runtime.glob("venv/lib/python*/site-packages"))
        site = found[0] if found else None
    files = {}
    replacements = {}
    for path in runtime_mach_o_files(runtime):
        before = dylib_rpaths(path)
        if not any(not allowed_rpath(rpath) for rpath in before):
            continue
        old_sha256 = sha256(path)
        deleted = strip_file_rpaths(path)
        new_sha256 = sha256(path)
        name = path.relative_to(runtime).as_posix()
        files[name] = {
            "rpaths_before": before, "rpaths_after": dylib_rpaths(path), "deleted": deleted,
            "old_sha256": old_sha256, "new_sha256": new_sha256,
        }
        print(f"removed {len(deleted)} search path(s) from {name}")
        if site is not None and _inside(site, path):
            replacements[path.relative_to(site).as_posix()] = (new_sha256, path.stat().st_size)
    records = update_records(site, replacements, drop=lambda name: False) if site is not None and replacements else []
    results = []
    if files:
        results.append({
            "library": "library search paths", "action": "deleted", "files": files, "records_updated": records,
            "reason": "an absolute LC_RPATH outside the bundle and the system names a folder of the build machine",
            "undo_when": "the wheels no longer carry such paths",
        })
    existing = json.loads(report.read_text(encoding="utf-8")) if report.exists() else []
    report.write_text(json.dumps(existing + results, indent=2) + "\n", encoding="utf-8")
    return results


def is_executable(path: Path) -> bool:
    """Whether every slice of the file is a program (MH_EXECUTE), not a library or a bundle."""
    kinds = []
    lines = otool("-hv", path).splitlines()
    for line in lines:
        fields = line.split()
        if fields and fields[0].startswith("MH_") and len(fields) > 4:
            kinds.append(fields[4])
    return bool(kinds) and all(kind == "EXECUTE" for kind in kinds)


RELATIVE_PREFIXES = ("@loader_path", "@executable_path")


def relative_target_stays(name: str, path: Path, runtime: Path) -> bool:
    """A name made from ``@loader_path`` or ``@executable_path`` leads to a place inside the runtime.

    The rest of the name is joined to the real folder of the file itself and the result is resolved (links
    followed, ``..`` applied); it is compared with the real runtime root. A folder that is a link can lead out
    without any ``..``. A name that does not start with one of the two is not judged here.
    """
    for prefix in RELATIVE_PREFIXES:
        if name == prefix or name.startswith(prefix + "/"):
            rest = name.removeprefix(prefix).lstrip("/")
            target = Path(os.path.realpath(os.path.join(os.path.realpath(path.parent), rest)))
            return target.is_relative_to(Path(os.path.realpath(runtime)))
    return True



def symlink_problems(runtime: Path) -> Iterator[str]:
    """Links in the runtime with an absolute target, or whose target (joined to the link's folder) is outside it."""
    root = Path(os.path.realpath(runtime))
    for folder, names, files in os.walk(runtime, followlinks=False):
        for name in [*names, *files]:
            link = Path(folder) / name
            if not link.is_symlink():
                continue
            target = os.readlink(link)
            if os.path.isabs(target):
                yield f"{link}: the link has an absolute target {target}"
                continue
            joined = os.path.realpath(os.path.join(os.path.realpath(link.parent), target))
            if not Path(joined).is_relative_to(root):
                yield f"{link}: the link leads out of the runtime ({target})"


def check_tree(runtime: Path) -> None:
    if not runtime.is_dir():
        raise SystemExit(f"{runtime}: expected a runtime directory")
    for problem in symlink_problems(runtime):
        raise SystemExit(problem)
    for path in sorted(runtime.rglob("*")):
        if path.is_symlink() or not path.is_file() or not is_mach_o(path):
            continue
        for rpath in outside_rpaths(path):
            raise SystemExit(f"{path}: disallowed Mach-O library search path {rpath}")
        executable = None
        for rpath in dylib_rpaths(path):
            if rpath.startswith("@executable_path"):
                executable = is_executable(path) if executable is None else executable
                if not executable:
                    raise SystemExit(f"{path}: disallowed Mach-O library search path {rpath} (the file is not a program)")
            if not relative_target_stays(rpath, path, runtime):
                raise SystemExit(f"{path}: disallowed Mach-O library search path {rpath} (it leads out of the runtime)")
        for _, dependencies in dylib_loads(path):
            for dependency in dependencies:
                if not allowed_load(dependency, path, runtime):
                    raise SystemExit(f"{path}: disallowed Mach-O dependency {dependency}")


def allowed_load(dependency: str, path: Path, runtime: Path) -> bool:
    if not dependency.startswith(ALLOWED_LOAD_PREFIXES):
        return False
    if dependency.startswith("/"):
        return ".." not in Path(dependency).parts
    if dependency.startswith("@rpath/"):
        return ".." not in Path(dependency).parts  # without "..", it is found in the search paths, which are checked
    if dependency.startswith("@executable_path/") and not is_executable(path):
        return False  # only a program has a folder of its own to start from
    return relative_target_stays(dependency, path, runtime)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    unpack = commands.add_parser("unpack-python")
    unpack.add_argument("archives", type=Path)
    unpack.add_argument("dest", type=Path)
    remove = commands.add_parser("remove")
    remove.add_argument("site", type=Path)
    remove.add_argument("report", type=Path)
    remove.add_argument("python_root", type=Path, nargs="?", default=None)
    tree = commands.add_parser("check-tree")
    tree.add_argument("runtime", type=Path)
    strip = commands.add_parser("strip-rpaths")
    strip.add_argument("runtime", type=Path)
    strip.add_argument("report", type=Path)
    strip.add_argument("site", type=Path, nargs="?", default=None)
    swap = commands.add_parser("apply")
    swap.add_argument("site", type=Path)
    swap.add_argument("archives", type=Path)
    swap.add_argument("report", type=Path)
    standalone = commands.add_parser("build-libjpeg")
    standalone.add_argument("archive", type=Path)
    standalone.add_argument("cmake_wheel", type=Path)
    standalone.add_argument("out_dir", type=Path)
    args = parser.parse_args()
    if args.command == "check-tree":
        check_tree(args.runtime)
        return
    if args.command == "strip-rpaths":
        strip_rpaths(args.runtime, args.report, args.site)
        return
    if args.command == "remove":
        remove_and_record(args.site, args.report, args.python_root)
        return
    pins = json.loads(Path(__file__).with_name("deps.json").read_text(encoding="utf-8"))
    if args.command == "build-libjpeg":
        print(build_libjpeg_standalone(args.archive, args.cmake_wheel, args.out_dir, pins))
    elif args.command == "apply":
        apply_swaps(args.site, args.archives, pins["sources"], args.report, pins["tools"])
    else:
        print(unpack_python(args.archives, pins["python"], args.dest))


if __name__ == "__main__":
    main()
