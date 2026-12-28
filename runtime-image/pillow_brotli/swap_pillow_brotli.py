#!/usr/bin/env python3
"""Replace the Brotli decoder in Pillow's wheel with Brotli 1.2.1, built here from its pinned upstream source.

Pillow's Linux wheels (12.x, 13.0.0) bundle Brotli 1.2.0 in ``pillow.libs``: libbrotlidec and libbrotlicommon,
loaded only by Pillow's FreeType, for WOFF2 fonts. Brotli fixed a decoder flaw in 1.2.1, and no Pillow wheel
carries that yet. So this script, run once after the image's last ``pip``/``uv`` install:

1. checks the source archive against PIN (the same pin as the Mac runtime, runtime-image/mac/deps.json);
2. finds Pillow's two files and refuses unless they are Brotli 1.2.0 (a new wheel needs a new look);
3. builds both libraries with the image's own compiler, under the same names, the same SONAME, NEEDED entries
   and RPATH as the files they replace, exporting at least the same symbols (readelf and nm check it). One extra
   NEEDED entry is accepted: the dynamic loader on AArch64, when the file imports the stack protector's guard
   (GUARD_LOADER);
4. swaps the files in place and updates their lines in Pillow's RECORD;
5. checks in a fresh interpreter that Pillow renders a WOFF2 font (faden-test.woff2, our own, see README.md)
   through the new decoder, and that the decoder says 1.2.1;
6. writes a record of what it replaced (old and new SHA-256, the highest GLIBC symbol version each file needs,
   the source pin, when to undo it), copies Brotli's licence text from the archive, and writes a CycloneDX file
   that names Brotli 1.2.1 as a component of its own (syft reads it with its sbom-cataloger).

Undo it when Pillow ships a wheel with Brotli 1.2.1 or later: step 2 then stops the build.

The same file is in shared/base/pillow_brotli (the base image, for backend, gateway and provenance) and in
runtime-image/pillow_brotli (the runtime images); cli/tests/test_pillow_brotli.py keeps the copies equal.
"""

from __future__ import annotations

import argparse
import base64
import csv
import ctypes
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from importlib import metadata
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
PIN = {
    "name": "brotli",
    "version": "1.2.1",
    "tag": "v1.2.1",
    "commit": "db24a98aed38a16de78cc05ca15cdd8dc2a0d92d",
    "url": "https://github.com/google/brotli/archive/refs/tags/v1.2.1.tar.gz",
    "sha256": "98d35d11a78dc453aebb7d10c3748f3f73ff78c8267c0dc697b8631f67bf7e8f",
}
ARCHIVE = f"brotli-{PIN['version']}.tar.gz"
#: BrotliDecoderVersion(): (major << 24) | (minor << 12) | patch.
REPLACED = 0x01002000
FIXED = 0x01002001
UNDO_WHEN = "Pillow ships a wheel with Brotli 1.2.1 or later"
#: A symbol version of the C library in readelf -V: GLIBC_2.14, GLIBC_2.2.5.
GLIBC = re.compile(r"\bGLIBC_(\d+(?:\.\d+)+)\b")
GLIBC_NOTE = (
    "A higher floor in a new file is accepted: it is built against the image's own C library"
    " and runs only there"
)
LIBRARY = re.compile(r"^pillow\.libs/libbrotli(?P<part>common|dec)-[0-9a-f]{8}\.so(\.[0-9]+)*$")
#: --no-as-needed keeps libm in NEEDED where the originals have it, though Brotli calls nothing in it.
#: So the new files link as the old ones did.
FLAGS = [
    "-O2", "-fPIC", "-shared", "-fvisibility=hidden", "-DNDEBUG", "-DBROTLI_SHARED_COMPILATION",
    "-Wl,--no-as-needed",
]
#: On AArch64 the C library keeps the stack protector's guard, __stack_chk_guard, in its dynamic loader. A file
#: built with the guard (Ubuntu's gcc adds -fstack-protector-strong by default) so names the loader in NEEDED, and
#: the original, built without it, does not. Every dynamically linked process has the loader mapped already. So
#: check_shape accepts that one entry, and only when the file imports the guard.
GUARD_LOADER = {"AArch64": "ld-linux-aarch64.so.1"}

#: Run in a fresh interpreter after the swap: Pillow renders the WOFF2 font through the swapped decoder.
CHECK = r"""
import ctypes, os, sys
from PIL import ImageFont, features
decoder, font = os.path.realpath(sys.argv[1]), sys.argv[2]
if not features.check("freetype2"):
    sys.exit("Pillow has no FreeType")
box = ImageFont.truetype(font, 48).getbbox("A")
if not (box and box[2] > box[0] and box[3] > box[1]):
    sys.exit(f"Pillow drew no glyph from the WOFF2 font: {box}")
with open("/proc/self/maps", encoding="utf-8") as maps:
    if decoder not in maps.read():
        sys.exit(f"FreeType did not load {decoder}")
library = ctypes.CDLL(decoder)
library.BrotliDecoderVersion.restype = ctypes.c_uint32
version = library.BrotliDecoderVersion()
if version != int(sys.argv[3]):
    sys.exit(f"{decoder} says {version:#x}")
print(f"Pillow rendered the WOFF2 font through {decoder} ({version:#x}), box {box}")
"""


def sha256(path: Path) -> str:
    """The SHA-256 of a file, as hex."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def run(*command: str) -> str:
    """Run a command; its output, or stop with what it printed."""
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        sys.exit(f"{' '.join(command)} failed:\n{result.stdout}{result.stderr}")
    return result.stdout


def decoder_version(path: Path) -> int:
    """What a libbrotlidec file says its version is. Its common library must load from the same folder."""
    library = ctypes.CDLL(str(path))
    library.BrotliDecoderVersion.restype = ctypes.c_uint32
    return int(library.BrotliDecoderVersion())


def glibc_floor(path: Path) -> str:
    """The highest GLIBC symbol version a file needs: the oldest C library it loads with. Empty for none."""
    found = GLIBC.findall(run("readelf", "-V", "-W", str(path)))
    versions = {tuple(int(part) for part in version.split(".")) for version in found}
    return ".".join(str(part) for part in max(versions)) if versions else ""


def shape(path: Path) -> dict:
    """What the dynamic linker sees of a library.

    SONAME, NEEDED, RPATH and RUNPATH, machine, exported and imported symbols, and the GLIBC floor (recorded,
    not compared).
    """
    dynamic = run("readelf", "-d", "-W", str(path))
    header = run("readelf", "-h", "-W", str(path))
    entries: dict[str, list[str]] = {"SONAME": [], "NEEDED": [], "RPATH": [], "RUNPATH": []}
    for line in dynamic.splitlines():
        match = re.search(r"\((SONAME|NEEDED|RPATH|RUNPATH)\)\s+.*\[(.*)\]", line)
        if match:
            entries[match[1]].append(match[2])
    machine = re.search(r"Machine:\s+(.*)", header)
    symbols = sorted(
        line.split()[-1]
        for line in run("nm", "-D", "--defined-only", str(path)).splitlines()
        if line.split() and line.split()[-2] in {"T", "D", "R", "B"}
    )
    imports = sorted({
        line.split()[-1].split("@")[0]
        for line in run("nm", "-D", "--undefined-only", str(path)).splitlines()
        if line.split()
    })
    return {
        **entries, "machine": machine[1].strip() if machine else "", "symbols": symbols, "imports": imports,
        "glibc": glibc_floor(path),
    }


def pillow_libraries() -> tuple[metadata.Distribution, dict[str, Path]]:
    """Pillow's distribution and its bundled ``common`` and ``dec`` files; exactly one of each."""
    dist = metadata.distribution("pillow")
    found: dict[str, list[Path]] = {"common": [], "dec": []}
    for entry in dist.files or []:
        match = LIBRARY.match(entry.as_posix())
        if match:
            found[match["part"]].append(Path(str(dist.locate_file(entry))))
    if not found["common"] and not found["dec"]:
        sys.exit(f"Pillow {dist.version} bundles no Brotli in pillow.libs: remove this swap ({UNDO_WHEN})")
    if len(found["common"]) != 1 or len(found["dec"]) != 1:
        sys.exit(f"Pillow {dist.version}: expected one libbrotlicommon and one libbrotlidec, found {found}")
    return dist, {part: paths[0] for part, paths in found.items()}


def build(source: Path, out: Path, originals: dict[str, Path], before: dict[str, dict]) -> dict[str, Path]:
    """Build libbrotlicommon and libbrotlidec as the originals are linked: same names, SONAME and RPATH."""
    common_name, decoder_name = originals["common"].name, originals["dec"].name
    include = f"-I{source / 'c' / 'include'}"
    common = out / common_name
    run(
        "gcc", *FLAGS, "-DBROTLICOMMON_SHARED_COMPILATION", include, f"-Wl,-soname,{common_name}",
        "-o", str(common), *sorted(str(path) for path in (source / "c" / "common").glob("*.c")), "-lm",
    )
    rpath = [f"-Wl,--disable-new-dtags,-rpath,{value}" for value in before["dec"]["RPATH"]]
    rpath += [f"-Wl,--enable-new-dtags,-rpath,{value}" for value in before["dec"]["RUNPATH"]]
    decoder = out / decoder_name
    run(
        "gcc", *FLAGS, "-DBROTLIDEC_SHARED_COMPILATION", include, f"-Wl,-soname,{decoder_name}", *rpath,
        "-o", str(decoder),
        *sorted(str(path) for path in (source / "c" / "dec").glob("*.c")),
        str(common), "-lm",
    )
    return {"common": common, "dec": decoder}


def check_shape(before: dict, after: dict, name: str) -> None:
    """The new file links as the old one did and exports at least its symbols."""
    for key in ("SONAME", "RPATH", "RUNPATH", "machine"):
        if before[key] != after[key]:
            sys.exit(f"{name}: {key} is {after[key]}, the original has {before[key]}")
    needed = list(after["NEEDED"])
    loader = GUARD_LOADER.get(after["machine"])
    if loader in needed and loader not in before["NEEDED"] and "__stack_chk_guard" in after.get("imports", []):
        needed.remove(loader)
    if sorted(before["NEEDED"]) != sorted(needed):
        sys.exit(f"{name}: NEEDED is {after['NEEDED']}, the original has {before['NEEDED']}")
    missing = sorted(set(before["symbols"]) - set(after["symbols"]))
    if missing:
        sys.exit(f"{name}: does not export {missing}")


def update_record(dist: metadata.Distribution, replacements: dict[str, tuple[str, int]]) -> str:
    """Rewrite the RECORD lines of the replaced files with their new hash and size; the RECORD's path."""
    record = next((entry for entry in dist.files or [] if entry.name == "RECORD"), None)
    if record is None:
        sys.exit("Pillow has no RECORD")
    path = Path(str(dist.locate_file(record)))
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8"))))
    seen = set()
    for row in rows:
        if row and row[0] in replacements:
            digest, size = replacements[row[0]]
            encoded = base64.urlsafe_b64encode(bytes.fromhex(digest)).decode().rstrip("=")
            row[1:] = [f"sha256={encoded}", str(size)]
            seen.add(row[0])
    if seen != set(replacements):
        sys.exit(f"RECORD lacks {sorted(set(replacements) - seen)}")
    text = io.StringIO(newline="")
    csv.writer(text, lineterminator="\n").writerows(rows)
    path.write_text(text.getvalue(), encoding="utf-8")
    return record.as_posix()


def sbom(report: dict, site: Path) -> dict:
    """CycloneDX 1.6 for the swapped library: Pillow's metadata names only Pillow, this names Brotli 1.2.1."""
    source = report["source"]
    vcs = f"git+https://github.com/google/brotli@{source['commit']}"
    qualifiers = {
        "checksum": f"sha256:{source['sha256']}", "download_url": source["url"], "vcs_url": vcs,
    }
    purl = f"pkg:generic/brotli@{source['version']}?" + "&".join(
        f"{key}={quote(value, safe=':')}" for key, value in sorted(qualifiers.items())
    )
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "version": 1,
        "components": [{
            "type": "library",
            "bom-ref": purl,
            "name": "brotli",
            "version": source["version"],
            "description": f"Built from source; replaces the Brotli 1.2.0 in Pillow {report['pillow']}",
            "licenses": [{"license": {"id": report["licence"]["spdx"]}}],
            "purl": purl,
            "externalReferences": [
                {"type": "distribution", "url": source["url"],
                 "hashes": [{"alg": "SHA-256", "content": source["sha256"]}]},
                {"type": "vcs", "url": "https://github.com/google/brotli"},
            ],
            "evidence": {"occurrences": [{"location": (site / name).as_posix()} for name in report["files"]]},
            "properties": [{"name": "faden:undo-when", "value": report["undo_when"]}],
        }],
    }


def main() -> None:
    """Swap Pillow's Brotli for the pinned 1.2.1 and record it."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--archive", type=Path, default=HERE / ARCHIVE)
    parser.add_argument("--font", type=Path, default=HERE / "faden-test.woff2")
    parser.add_argument("--record", type=Path, default=Path("/usr/share/faden/swaps/pillow-brotli.json"))
    parser.add_argument("--licences", type=Path, default=Path("/usr/share/licenses/brotli"))
    parser.add_argument("--sbom", type=Path, default=Path("/usr/share/faden/swaps/pillow-brotli.cdx.json"))
    args = parser.parse_args()
    for tool in ("gcc", "readelf", "nm"):
        if not shutil.which(tool):
            sys.exit(f"{tool} is needed to build and check Brotli; install it before this step")
    if not Path("/usr/include/stdlib.h").is_file():
        sys.exit("libc6-dev (the C library's headers) is needed to build Brotli; install it before this step")
    if sha256(args.archive) != PIN["sha256"]:
        sys.exit(f"{args.archive}: sha256 {sha256(args.archive)}, pinned {PIN['sha256']}; refusing it")

    dist, originals = pillow_libraries()
    found = decoder_version(originals["dec"])
    if found >= FIXED:
        sys.exit(f"Pillow {dist.version} already bundles Brotli {found:#x}: remove this swap ({UNDO_WHEN})")
    if found != REPLACED:
        sys.exit(
            f"Pillow {dist.version} bundles Brotli {found:#x}, not 1.2.0: look at this wheel before swapping"
        )
    before = {part: shape(path) for part, path in originals.items()}
    old = {part: (sha256(path), path.stat().st_size) for part, path in originals.items()}

    with tempfile.TemporaryDirectory() as work:
        with tarfile.open(args.archive) as archive:
            archive.extractall(work, filter="data")
        source = Path(work) / f"brotli-{PIN['version']}"
        (Path(work) / "out").mkdir()
        built = build(source, Path(work) / "out", originals, before)
        after = {part: shape(path) for part, path in built.items()}
        for part, path in built.items():
            check_shape(before[part], after[part], path.name)
        if decoder_version(built["dec"]) != FIXED:
            sys.exit(f"the built decoder says {decoder_version(built['dec']):#x}, not 1.2.1")
        licence = source / "LICENSE"
        args.licences.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(licence, args.licences / "LICENSE")
        licence_sha256 = sha256(licence)
        for part, path in built.items():
            target = originals[part]
            staged = target.with_name(target.name + ".new")
            shutil.copyfile(path, staged)
            os.chmod(staged, target.stat().st_mode & 0o7777)
            os.replace(staged, target)

    site = Path(str(dist.locate_file("")))
    new = {part: (sha256(path), path.stat().st_size) for part, path in originals.items()}
    changed = {path.relative_to(site).as_posix(): new[part] for part, path in originals.items()}
    record = update_record(dist, changed)
    check = subprocess.run(
        [sys.executable, "-I", "-c", CHECK, str(originals["dec"]), str(args.font), str(FIXED)],
        capture_output=True, text=True, check=False,
    )
    if check.returncode:
        sys.exit(f"after the swap: {check.stdout}{check.stderr}")
    print(check.stdout.strip())

    report = {
        "what": "Brotli in Pillow's wheel, replaced by Brotli 1.2.1 built from its pinned source",
        "why": "Brotli 1.2.1 fixes a decoder flaw; no Pillow wheel bundles it yet",
        "pillow": dist.version,
        "source": PIN,
        "licence": {"file": str(args.licences / "LICENSE"), "sha256": licence_sha256, "spdx": "MIT"},
        "compiler": run("gcc", "--version").splitlines()[0],
        "flags": FLAGS,
        "files": {
            path.relative_to(site).as_posix(): {
                "old_sha256": old[part][0], "old_size": old[part][1],
                "new_sha256": new[part][0], "new_size": new[part][1],
                "soname": before[part]["SONAME"], "needed": before[part]["NEEDED"],
                "new_needed": after[part]["NEEDED"],
                "old_glibc_floor": before[part]["glibc"], "new_glibc_floor": after[part]["glibc"],
            }
            for part, path in originals.items()
        },
        "glibc_floor_note": GLIBC_NOTE,
        "record_updated": record,
        "undo_when": UNDO_WHEN,
    }
    args.record.parent.mkdir(parents=True, exist_ok=True)
    args.record.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    args.sbom.parent.mkdir(parents=True, exist_ok=True)
    args.sbom.write_text(json.dumps(sbom(report, site), indent=2) + "\n", encoding="utf-8")
    print(f"swapped Brotli in Pillow {dist.version}; record in {args.record}")


if __name__ == "__main__":
    main()
