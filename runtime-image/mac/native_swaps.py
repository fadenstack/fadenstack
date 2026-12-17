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


def remove_unwanted(site: Path) -> list[dict]:
    """Remove the files of ``REMOVALS`` and their RECORD lines; return one record for each.

    Every path is checked to lie inside the site (links resolved) before anything is deleted,
    and a path that does not is refused. A path that is already absent is logged, not an error.
    """
    plan = []
    for entry in REMOVALS:
        targets = []
        for pattern in entry["paths"]:
            if pattern.startswith("/") or ".." in Path(pattern).parts:
                raise SystemExit(f"{entry['library']}: {pattern} is not a path inside the site")
            for target in sorted(site.glob(pattern)):
                if not _inside(site, target):
                    raise SystemExit(f"{entry['library']}: {target} resolves outside {site}; nothing was removed")
                targets.append(target)
            if not any(site.glob(pattern)):
                print(f"{pattern} is already absent")
        plan.append((entry, targets))
    results = []
    for entry, targets in plan:
        files = {}
        names = []
        for target in targets:
            files.update(_file_hashes(site, target))
            names.append(target.relative_to(site).as_posix())
        for target in targets:
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()
            print(f"removed {target.relative_to(site).as_posix()}")
        gone = tuple(names)
        records = []
        for record in sorted(site.glob("*.dist-info/RECORD")):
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


def remove_and_record(site: Path, report: Path) -> None:
    """The build step: ``remove_unwanted`` and append the records to the swap report."""
    results = remove_unwanted(site)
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
LIBJPEG_OPTIONS = (
    "-DCMAKE_BUILD_TYPE=Release", "-DENABLE_SHARED=1", "-DENABLE_STATIC=0", "-DWITH_TURBOJPEG=0",
    "-DWITH_JPEG7=0", "-DWITH_JPEG8=0", "-DWITH_SIMD=1", "-DREQUIRE_SIMD=1",
    "-DCMAKE_OSX_ARCHITECTURES=arm64", "-DCMAKE_OSX_DEPLOYMENT_TARGET=11.0",
    # Room to set the original install name afterwards.
    "-DCMAKE_SHARED_LINKER_FLAGS=-Wl,-headerpad_max_install_names",
)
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


def nm_symbols(path: Path, *flags: str) -> list[tuple[str, str]]:
    """``(type, name)`` of each symbol line that ``nm`` prints."""
    symbols = []
    for line in subprocess.check_output(["nm", *flags, str(path)], text=True).splitlines():
        parts = line.split()
        if len(parts) == 3 and len(parts[1]) == 1:
            symbols.append((parts[1], parts[2]))
    return symbols


def check_libjpeg(original: Path, built: Path, version: str) -> dict:
    """The libjpeg-only checks: linker versions, exports, Neon code and the version string of the new file."""
    before = dylib_linker_identity(original)
    after = dylib_linker_identity(built)
    for field, index in (("compatibility version", 3), ("current version", 5)):
        if before[index] != after[index]:
            raise SystemExit(f"{original.name}: {field} changed from {before[index]!r} to {after[index]!r}")
    exports_before = {name for _, name in nm_symbols(original, "-gU")}
    exports_after = {name for _, name in nm_symbols(built, "-gU")}
    if exports_before - exports_after:
        raise SystemExit(f"{original.name}: exports missing from the new file: {sorted(exports_before - exports_after)}")
    neon = sorted(
        name for kind, name in nm_symbols(built) if kind == "t" and re.fullmatch(r"_jsimd_\w+_neon", name)
    )
    if not neon:
        raise SystemExit(f"{original.name}: the new file has no local jsimd_*_neon symbol")
    found = re.search(rb"libjpeg-turbo version (\d+\.\d+\.\d+) \(build", built.read_bytes())
    if found is None or found[1].decode("ascii") != version:
        shown = found[1].decode("ascii") if found else "none"
        raise SystemExit(f"{original.name}: version string says libjpeg-turbo {shown}, expected {version}")
    return {
        "compatibility_version": after[3], "current_version": after[5],
        "version_string": f"libjpeg-turbo version {version}",
        "exports_added": sorted(exports_after - exports_before),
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


def build_libjpeg_turbo(source: Path, built: Path, originals: Path, cmake: Path, version: str, tool: dict) -> dict:
    licences = libjpeg_licence_files(source)
    env = {**os.environ, "MACOSX_DEPLOYMENT_TARGET": "11.0"}
    tree = built.parent / f"cmake-{built.name}"
    subprocess.run([str(cmake), "-S", str(source), "-B", str(tree), *LIBJPEG_OPTIONS], env=env, check=True)
    subprocess.run([str(cmake), "--build", str(tree), "--target", "jpeg", "--parallel", str(os.cpu_count() or 1)],
                   env=env, check=True)
    original = originals / LIBJPEG
    product = built / LIBJPEG
    shutil.copyfile(tree / LIBJPEG, product)
    subprocess.run(["install_name_tool", "-id", dylib_linker_identity(original)[1], str(product)], check=True)
    return {
        **check_libjpeg(original, product, version),
        "build_tool": {"name": "cmake", "version": tool["version"], "file": tool["file"], "sha256": tool["sha256"]},
        "configure_options": list(LIBJPEG_OPTIONS),
        "licence_files": licences,
    }


PILLOW_CHECK = r"""
import ctypes, io, json, os, sys
site, target = sys.argv[1], sys.argv[2]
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
photo = Image.linear_gradient("L").resize((64, 48)).convert("RGB")
for step, image, options in (
    ("(b) baseline JPEG", photo, {"progressive": False}),
    ("(b) progressive JPEG", photo, {"progressive": True}),
    ("(b) grayscale JPEG", photo.convert("L"), {}),
):
    try:
        data = io.BytesIO()
        image.save(data, "JPEG", quality=85, **options)
        again = Image.open(io.BytesIO(data.getvalue()))
        again.load()
    except Exception as exc:
        refuse(step, repr(exc))
    if again.size != image.size or again.mode != image.mode:
        refuse(step, f"came back as {again.mode} {again.size}, wrote {image.mode} {image.size}")
print(json.dumps({"pillow_reports_version": features.version("libjpeg_turbo")}))
"""


def check_pillow(site: Path, target: str) -> str:
    """Load Pillow from the site in a fresh interpreter; return the libjpeg-turbo version Pillow reports."""
    run = subprocess.run(
        [sys.executable, "-I", "-B", "-c", PILLOW_CHECK, str(site), target],
        capture_output=True, text=True, check=False,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    if run.returncode:
        raise SystemExit(f"Pillow check, step {(run.stderr or 'failed').strip().splitlines()[-1]}")
    try:
        return json.loads(run.stdout.strip().splitlines()[-1])["pillow_reports_version"]
    except (IndexError, ValueError, KeyError):
        raise SystemExit(f"Pillow check, step report: no version in the output {run.stdout!r}") from None


#: The report's name for a pin key, where they differ.
LIBRARY_NAMES = {"libjpeg_turbo": "libjpeg-turbo"}


def apply_swaps(site: Path, archives: Path, pins: dict, report: Path, tools: dict | None = None) -> None:
    libraries = ("brotli", "openssl", "libjpeg_turbo")
    checked = {library: checked_archive(archives, pins[library]) for library in libraries}
    if tools is None or "cmake" not in tools:
        raise SystemExit("libjpeg_turbo is built with the pinned cmake tool, and none is given")
    checked_archive(archives, tools["cmake"])
    for library in libraries:
        check_originals(site, pins[library]["targets"])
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
                    details = build_libjpeg_turbo(source, built, originals, cmake, pin["version"], tools["cmake"])
            result = install_swap(site, built, pin["targets"], name, pin, pin["undo_when"])
            if library == "libjpeg_turbo":
                details["pillow_reports_version"] = check_pillow(site, next(iter(pin["targets"])))
            results.append({**result, **details})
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


def check_tree(runtime: Path) -> None:
    if not runtime.is_dir():
        raise SystemExit(f"{runtime}: expected a runtime directory")
    for path in sorted(runtime.rglob("*")):
        if path.is_symlink() or not path.is_file() or not is_mach_o(path):
            continue
        for _, dependencies in dylib_loads(path):
            for dependency in dependencies:
                if not allowed_load(dependency, path, runtime):
                    raise SystemExit(f"{path}: disallowed Mach-O dependency {dependency}")


def allowed_load(dependency: str, path: Path, runtime: Path) -> bool:
    if not dependency.startswith(ALLOWED_LOAD_PREFIXES):
        return False
    if dependency.startswith("/"):
        return ".." not in Path(dependency).parts
    if dependency.startswith("@loader_path/"):
        relative = dependency.removeprefix("@loader_path/")
        target = Path(os.path.normpath(path.parent / relative))
        return target.is_relative_to(Path(os.path.normpath(runtime)))
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    unpack = commands.add_parser("unpack-python")
    unpack.add_argument("archives", type=Path)
    unpack.add_argument("dest", type=Path)
    remove = commands.add_parser("remove")
    remove.add_argument("site", type=Path)
    remove.add_argument("report", type=Path)
    tree = commands.add_parser("check-tree")
    tree.add_argument("runtime", type=Path)
    swap = commands.add_parser("apply")
    swap.add_argument("site", type=Path)
    swap.add_argument("archives", type=Path)
    swap.add_argument("report", type=Path)
    args = parser.parse_args()
    if args.command == "check-tree":
        check_tree(args.runtime)
        return
    if args.command == "remove":
        remove_and_record(args.site, args.report)
        return
    pins = json.loads(Path(__file__).with_name("deps.json").read_text(encoding="utf-8"))
    if args.command == "apply":
        apply_swaps(args.site, args.archives, pins["sources"], args.report, pins["tools"])
    else:
        print(unpack_python(args.archives, pins["python"], args.dest))


if __name__ == "__main__":
    main()
