"""Public release commands with recorded inventory facts and fixture OSV responses."""

import importlib.util
import io
import json
import os
import re
import struct
import subprocess
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
SPEC = importlib.util.spec_from_file_location("mac_supply_chain", MAC / "supply_chain.py")
assert SPEC is not None and SPEC.loader is not None
supply_chain = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(supply_chain)

REPO = "https://github.com/openssl/openssl"
TAG_COMMIT = "0123456789abcdef0123456789abcdef01234567"
LIBRARY = {
    "name": "OpenSSL",
    "version": "4.1.1",
    "version_source": "assumed from the fixture wheel",
    "shipped_by": "opencv-python",
    "files": ["venv/lib/python3.12/site-packages/cv2/.dylibs/libssl.4.dylib"],
    "osv": {
        "ecosystem": "GIT", "repo": REPO, "tag": "openssl-4.1.1",
        "tag_commit": TAG_COMMIT,
        "marker_tag": "openssl-3.0.1", "marker_id": "CVE-2022-0778",
    },
}


def _inventory(path: Path, *entries: dict) -> Path:
    path.write_text(json.dumps({"libraries": entries}), encoding="utf-8")
    return path


class FixtureOSV:
    def __init__(self, responses: list[tuple[str, dict | None, dict]]) -> None:
        self.responses = iter(responses)

    def __call__(self, request: Request, *, timeout: float) -> io.BytesIO:
        url, payload, response = next(self.responses)
        assert request.full_url == f"https://api.osv.dev/v1/{url}"
        assert 0 < timeout <= 30
        assert request.get_method() == ("POST" if payload is not None else "GET")
        assert (json.loads(request.data) if request.data is not None else None) == payload
        if payload is not None:
            assert request.get_header("Content-type") == "application/json"
        return io.BytesIO(json.dumps(response).encode())

    def assert_complete(self) -> None:
        assert next(self.responses, None) is None


def _queries(shipped: dict, marker: dict, *, commit: dict | None = None) -> list[tuple[str, dict | None, dict]]:
    package = {"name": REPO, "ecosystem": "GIT"}
    responses = [
        ("query", {"package": package, "version": "openssl-4.1.1"}, shipped),
        ("query", {"package": package, "version": "openssl-3.0.1"}, marker),
    ]
    if commit is not None:
        responses.append(("query", {"commit": TAG_COMMIT}, commit))
    return responses


@pytest.mark.parametrize("marker_ids", [["CVE-2022-0778"], [], ["CVE-2022-0000"]])
def test_native_scan_requires_the_known_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], marker_ids: list[str],
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    output = tmp_path / "results.json"
    output.write_text('{"results": []}', encoding="utf-8")
    marker = {"vulns": [{"id": vid} for vid in marker_ids]} if marker_ids else {}
    opener = FixtureOSV(_queries({}, marker, commit={} if marker_ids == ["CVE-2022-0778"] else None))

    result = supply_chain.main(["native-scan", str(inventory), str(output)], opener=opener)

    opener.assert_complete()
    captured = capsys.readouterr()
    if marker_ids == ["CVE-2022-0778"]:
        assert result == 0, captured.err
        report = json.loads(output.read_text(encoding="utf-8"))
        assert report["results"] == []
        assert report["assumed_versions"] == [{
            "name": "OpenSSL", "version": "4.1.1", "shipped_by": "opencv-python",
            "version_source": "assumed from the fixture wheel",
        }]
    else:
        assert result == 1
        assert not output.exists()
        assert "OpenSSL" in captured.err
        assert "CVE-2022-0778" in captured.err


def test_native_scan_requires_marker_id_in_the_marker_response(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    output = tmp_path / "results.json"
    opener = FixtureOSV(_queries({"vulns": [{"id": "CVE-2022-0778"}]}, {}))

    assert supply_chain.main(["native-scan", str(inventory), str(output)], opener=opener) == 1
    opener.assert_complete()
    assert "OpenSSL 4.1.1 (opencv-python): OSV marker openssl-3.0.1 did not return CVE-2022-0778" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize(
    ("vector", "score", "severity"),
    [
        # NVD CVSS vectors for CVE-2021-44228, CVE-2022-0778 and CVE-2020-11023.
        ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H", 10.0, "Critical"),
        ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:H", 7.5, "High"),
        ("CVSS:3.1/AV:N/AC:L/PR:N/UI:R/S:C/C:L/I:L/A:N", 6.1, "Medium"),
        # NVD CVE-2017-5638 and the FIRST CVSS 3.1 calculator.
        # Append each vector after # to https://www.first.org/cvss/calculator/3.1
        ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H", 9.8, "Critical"),
        ("CVSS:3.1/AV:A/AC:L/PR:L/UI:N/S:C/C:L/I:N/A:N", 4.1, "Medium"),
        ("CVSS:3.1/AV:L/AC:H/PR:H/UI:N/S:C/C:N/I:L/A:N", 2.5, "Low"),
        ("CVSS:3.1/AV:P/AC:H/PR:H/UI:R/S:U/C:N/I:N/A:L", 1.6, "Low"),
        ("CVSS:3.1/AV:P/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H", 6.8, "Medium"),
        ("CVSS:3.1/AV:N/AC:L/PR:L/UI:R/S:U/C:N/I:L/A:L", 4.6, "Medium"),
        ("CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:N/VI:N/VA:H/SC:N/SI:N/SA:N", None, "Unknown"),
    ],
)
def test_native_scan_scores_shipped_findings_and_gate_reads_them(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], vector: str, score: float | None, severity: str,
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    output = tmp_path / "results.json"
    detail = {
        "id": "OSV-EXAMPLE-1",
        "aliases": ["CVE-2026-1000"],
        "database_specific": {"severity": "LOW"},
        "severity": [{"type": "CVSS_V4" if vector.startswith("CVSS:4.0/") else "CVSS_V3", "score": vector}],
    }
    opener = FixtureOSV([
        *_queries({"vulns": [{"id": "OSV-EXAMPLE-1"}]}, {"vulns": [{"id": "CVE-2022-0778"}]}, commit={}),
        ("vulns/OSV-EXAMPLE-1", None, detail),
    ])

    assert supply_chain.main(["native-scan", str(inventory), str(output)], opener=opener) == 0
    opener.assert_complete()
    entry, = json.loads(output.read_text(encoding="utf-8"))["results"][0]["packages"]
    assert entry["package"]["purl"] == (
        "pkg:generic/OpenSSL@4.1.1?file_name=venv%2Flib%2Fpython3.12%2Fsite-packages%2Fcv2%2F.dylibs%2Flibssl.4.dylib"
        "&vcs_url=https%3A%2F%2Fgithub.com%2Fopenssl%2Fopenssl"
    )
    assert entry["groups"] == [{"ids": ["OSV-EXAMPLE-1"], "max_severity": score}]
    assert [record["id"] for record in entry["vulnerabilities"]] == ["OSV-EXAMPLE-1"]

    vex = tmp_path / "vex.json"
    vex.write_text('{"statements": []}', encoding="utf-8")
    capsys.readouterr()
    digests = tmp_path / "digests.json"
    digests.write_text(json.dumps({"manifest_digest": "sha256:" + "ab" * 32}), encoding="utf-8")
    gate = ["gate", str(output), "--vex", str(vex), "--digests", str(digests)]
    assert supply_chain.main(gate) == (0 if severity in {"Low", "Medium"} else 1)
    assert capsys.readouterr().out.splitlines() == [f"OSV-EXAMPLE-1 {severity} OpenSSL 4.1.1 not covered (native-scan)"]


@pytest.mark.parametrize("high_first", [False, True])
def test_native_scan_uses_the_highest_cvss3_score(tmp_path: Path, high_first: bool) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    output = tmp_path / "results.json"
    vectors = [
        "CVSS:3.1/AV:N/AC:L/PR:N/UI:R/S:C/C:L/I:L/A:N",  # 6.1 (CVE-2020-11023)
        "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:H",  # 7.5 (CVE-2022-0778)
    ]
    if high_first:
        vectors.reverse()
    detail = {
        "id": "OSV-EXAMPLE-1",
        "severity": [{"type": "CVSS_V3", "score": vector} for vector in vectors],
    }
    opener = FixtureOSV([
        *_queries({"vulns": [{"id": "OSV-EXAMPLE-1"}]}, {"vulns": [{"id": "CVE-2022-0778"}]}, commit={}),
        ("vulns/OSV-EXAMPLE-1", None, detail),
    ])

    assert supply_chain.main(["native-scan", str(inventory), str(output)], opener=opener) == 0
    opener.assert_complete()
    entry, = json.loads(output.read_text(encoding="utf-8"))["results"][0]["packages"]
    assert entry["groups"] == [{"ids": ["OSV-EXAMPLE-1"], "max_severity": 7.5}]


def test_native_cover_checks_only_native_candidates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    globbed = {**LIBRARY, "files": [LIBRARY["files"][0].replace(".4.", ".*.")]}
    inventory = _inventory(tmp_path / "list.json", globbed)
    runtime = tmp_path / "runtime"
    site = "venv/lib/python3.12/site-packages"

    def write(relative_path: str, magic: bytes, mode: int = 0o644) -> None:
        path = runtime / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(magic)
        path.chmod(mode)

    write(LIBRARY["files"][0], b"\xcf\xfa\xed\xfe")
    write(f"{site}/cv2/extension.so", b"\xcf\xfa\xed\xfe", 0o755)
    write(f"{site}/cv2/.dylibs/metadata", b"text")
    write("venv/bin/python", b"\xcf\xfa\xed\xfe", 0o755)
    write("python/cpython-3.12.16-macos-aarch64-none/bin/python3.12", b"\xcf\xfa\xed\xfe", 0o755)
    args = ["native-cover", str(inventory), str(runtime)]

    assert supply_chain.main(args) == 0
    assert capsys.readouterr().err == ""

    write(f"{site}/cv2/other/.dylibs/libssl.4.dylib", b"\xcf\xfa\xed\xfe")
    write(f"{site}/other/.dylibs/private.so", b"\xca\xfe\xba\xbe")
    write(f"{site}/other/libextra.dylib", b"\xfe\xed\xfa\xcf")
    write(f"{site}/tool/bin/tool", b"\xcf\xfa\xed\xfe", 0o755)

    assert supply_chain.main(args) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"Unlisted Mach-O: {site}/cv2/other/.dylibs/libssl.4.dylib",
        f"Unlisted Mach-O: {site}/other/.dylibs/private.so",
        f"Unlisted Mach-O: {site}/other/libextra.dylib",
        f"Unlisted Mach-O: {site}/tool/bin/tool",
    ]


def test_native_cover_uses_each_pattern_in_an_entry(tmp_path: Path) -> None:
    relative = LIBRARY["files"][0]
    first = "venv/bin/python"
    library = {**LIBRARY, "files": [first, relative]}
    inventory = _inventory(tmp_path / "list.json", library)
    runtime = tmp_path / "runtime"
    native = runtime / relative
    native.parent.mkdir(parents=True)
    native.write_bytes(b"\xcf\xfa\xed\xfe")
    python = runtime / first
    python.parent.mkdir(parents=True)
    python.write_bytes(b"\xcf\xfa\xed\xfe")
    python.chmod(0o755)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 0


@pytest.mark.parametrize("directory_exists", [False, True])
def test_native_cover_rejects_patterns_without_a_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], directory_exists: bool,
) -> None:
    relative = LIBRARY["files"][0]
    stale = "old/path/lib*.dylib"
    library = {**LIBRARY, "files": [relative, stale]}
    inventory = _inventory(tmp_path / "list.json", library)
    runtime = tmp_path / "runtime"
    native = runtime / relative
    native.parent.mkdir(parents=True)
    native.write_bytes(b"\xcf\xfa\xed\xfe")
    if directory_exists:
        (runtime / "old/path/libunused.dylib").mkdir(parents=True)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"OpenSSL 4.1.1 (opencv-python): no runtime file matches {stale}",
    ]


ZLIB_NG = {
    "name": "zlib-ng", "version": "2.3.3", "version_source": "string in the extension", "shipped_by": "numpy",
    "static_in": ["venv/lib/python3.12/site-packages/numpy/_core/_umath.*.so"],
    "version_check": {
        "file": "venv/lib/python3.12/site-packages/numpy/_core/_umath.cpython-312-darwin.so",
        "pattern": r"zlib-ng (\d+\.\d+\.\d+)",
    },
    "osv": {"none": "no upstream tag in OSV"},
}
UMATH = "venv/lib/python3.12/site-packages/numpy/_core/_umath.cpython-312-darwin.so"
MACHO = b"\xcf\xfa\xed\xfe"
LARGE = 5 * 1024 * 1024


# A complete thin 64-bit header without load commands: the file has no symbol table.
THIN_HEADER = struct.pack("<IiiIIIII", 0xFEEDFACF, 0x0100000C, 0, 6, 0, 0, 0, 0)


def _write_native(runtime: Path, relative: str, content: bytes = b"", *, size: int = 0, magic: bytes = MACHO) -> None:
    path = runtime / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    head = THIN_HEADER if magic == MACHO else magic
    with path.open("wb") as handle:
        handle.write(head + content)
        handle.truncate(max(size, len(head) + len(content)))


def test_native_cover_checks_the_version_of_a_static_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inventory = _inventory(tmp_path / "list.json", ZLIB_NG)
    runtime = tmp_path / "runtime"
    _write_native(runtime, UMATH, b"\x00zlib-ng 2.3.3\x00")

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 0
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"zlib-ng 2.3.2", f"zlib-ng 2.3.3 (numpy): version_check found 2.3.2 in {UMATH}, expected 2.3.3"),
        (b"no version here", f"zlib-ng 2.3.3 (numpy): version_check pattern not found in {UMATH}"),
        (None, f"zlib-ng 2.3.3 (numpy): version_check file {UMATH} does not exist"),
    ],
)
def test_native_cover_fails_a_static_copy_with_another_or_no_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: bytes | None, message: str,
) -> None:
    inventory = _inventory(tmp_path / "list.json", {**ZLIB_NG, "static_in": []})
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    if content is not None:
        _write_native(runtime, UMATH, content)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [message]


def test_native_cover_fails_a_static_in_pattern_without_a_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    entry = {**ZLIB_NG, "static_in": ["venv/old/*.so"]}
    entry["version"] = "not determined"
    del entry["version_check"]
    inventory = _inventory(tmp_path / "list.json", entry)
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == ["zlib-ng not determined (numpy): no runtime file matches venv/old/*.so"]


@pytest.mark.parametrize("path", ["/etc/hosts", "../outside"])
def test_native_cover_rejects_static_paths_outside_the_runtime(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], path: str,
) -> None:
    entry = {**ZLIB_NG, "static_in": [path]}
    entry["version"] = "not determined"
    del entry["version_check"]
    inventory = _inventory(tmp_path / "list.json", entry)
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"zlib-ng not determined (numpy): {path} must be relative to the runtime",
    ]


def test_native_cover_fails_a_large_file_with_an_unreviewed_static_copy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    extension = "venv/lib/python3.12/site-packages/PIL/_imaging.so"
    _write_native(runtime, extension, b"\x00libpng version 1.6.43\x00", size=LARGE + 1)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"Static copy not covered by any static_in: {extension} (libpng)",
    ]


@pytest.mark.parametrize("clearing", ["static_in", "none"])
def test_native_cover_accepts_a_reviewed_static_copy(tmp_path: Path, clearing: str) -> None:
    extension = "venv/lib/python3.12/site-packages/PIL/_imaging.so"
    reviewed = {
        "name": "libpng", "version": "1.6.43", "version_source": "string in the extension", "shipped_by": "pillow",
        "static_in": ["venv/lib/python3.12/site-packages/PIL/*.so"],
        "version_check": {"file": extension, "pattern": r"libpng version (\d+\.\d+\.\d+)"},
        "osv": {"none": "reviewed: not scanned"} if clearing == "none" else LIBRARY["osv"],
    }
    inventory = _inventory(tmp_path / "list.json", LIBRARY, reviewed)
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    _write_native(runtime, extension, b"libpng version 1.6.43", size=LARGE + 1)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 0


@pytest.mark.parametrize(
    ("size", "magic", "fails"),
    [(0, MACHO, True), (LARGE, MACHO, True), (LARGE + 1, MACHO, True), (LARGE + 1, b"text", False), (LARGE + 1, b"\xca\xfe\xba\xbe", True)],
)
def test_native_cover_sweeps_every_mach_o_file_whatever_its_size(
    tmp_path: Path, size: int, magic: bytes, fails: bool,
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    _write_native(runtime, "share/data.bin", b"libpng version 1.6.43", size=size, magic=magic)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == int(fails)


@pytest.mark.parametrize(
    ("label", "text"),
    [
        ("libpng", b"libpng version 1.6.43"),
        ("libjpeg-turbo", b"libjpeg-turbo version 3.0.4 (build 20240101)"),
        ("LIBTIFF", b"LIBTIFF, Version 4.6.0"),
        ("OpenJPEG", b"openjpeg-2.5.2"),
        ("zlib", b" inflate 1.3.1 Copyright 1995-2024 Mark Adler "),
        ("zlib", b" deflate 1.3.1 Copyright 1995-2024 Jean-loup Gailly and Mark Adler "),
        ("OpenSSL", b"OpenSSL 3.5.10 1 Dec 2026"),
        ("BoringSSL", b"compatible; BoringSSL"),
        ("BoringSSL", b"BORINGSSL_keccak_st"),
        ("BoringSSL", b"third_party/boringssl-with-bazel/crypto/fipsmodule/sha/sha1.cc"),
        ("protobuf", b"This program requires version 3.21.12 of the Protocol Buffer runtime library"),
        ("libwebp", b"libwebp 1.4.0"),
        ("HarfBuzz", b"HarfBuzz 9.0.0"),
        ("Brotli", b"brotli 1.1.0"),
        ("zstd", b"zstd 1.5.6"),
        ("lz4", b"lz4 1.9.4"),
        ("snappy", b"snappy 1.2.1"),
    ],
)
def test_native_cover_knows_the_version_strings_of_static_libraries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], label: str, text: bytes,
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    _write_native(runtime, "venv/lib/ext.so", b"\x00" + text + b"\x00", size=LARGE + 1)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"Static copy not covered by any static_in: venv/lib/ext.so ({label})",
    ]


# Lines copied from `strings -a` of the real cv2.abi3.so of the E4c runtime tree.
OPENCV_STRINGS = b"\n".join([
    b"    3rdparty dependencies:       ittnotify libprotobuf libjpeg-turbo libwebp libpng libtiff libopenjp2 zlib "
    b"libharfbuzz tegra_hal kleidicv_hal kleidicv kleidicv_thread",
    b"    ZLib:                        build (ver 1.3.2)",
    b"    JPEG:                        build-libjpeg-turbo (ver 3.1.2-70)",
    b"    WEBP:                        build (ver decoder: 0x0210, encoder: 0x0210, demux: 0x0107)",
    b"    PNG:                         build (ver 1.6.57)",
    b"    TIFF:                        build (ver 42 - 4.7.2)",
    b"    JPEG 2000:                   build (ver 2.5.4)",
    b"    HarfBuzz:                    build (14.2.1)",
    b"Copyright (C) 1991-2025 The libjpeg-turbo Project and many others",
    b'%s: Ignored %stag "%s" (not supported by libtiff)',
    b"Created by OpenJPEG version ",
    b"[libprotobuf %s %s:%d] %s",
])
CV2 = "venv/lib/python3.12/site-packages/cv2/cv2.abi3.so"


def test_native_cover_finds_the_static_libraries_in_the_real_opencv_strings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    _write_native(runtime, CV2, b"\x00" + OPENCV_STRINGS + b"\x00", size=LARGE + 1)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"Static copy not covered by any static_in: {CV2} ({label})"
        for label in ("HarfBuzz", "LIBTIFF", "OpenJPEG", "libjpeg-turbo", "libpng", "libwebp", "protobuf", "zlib")
    ]


@pytest.mark.parametrize(
    ("line", "label"),
    [
        (b"    ZLib:                        build (ver 1.3.2)", "zlib"),
        (b"    JPEG:                        build-libjpeg-turbo (ver 3.1.2-70)", "libjpeg-turbo"),
        (b"Copyright (C) 1991-2025 The libjpeg-turbo Project and many others", "libjpeg-turbo"),
        (b"    WEBP:                        build (ver decoder: 0x0210, encoder: 0x0210, demux: 0x0107)", "libwebp"),
        (b"    PNG:                         build (ver 1.6.57)", "libpng"),
        (b"    TIFF:                        build (ver 42 - 4.7.2)", "LIBTIFF"),
        (b'%s: Ignored %stag "%s" (not supported by libtiff)', "LIBTIFF"),
        (b"    JPEG 2000:                   build (ver 2.5.4)", "OpenJPEG"),
        (b"Created by OpenJPEG version ", "OpenJPEG"),
        (b"    HarfBuzz:                    build (14.2.1)", "HarfBuzz"),
        (b"[libprotobuf %s %s:%d] %s", "protobuf"),
    ],
)
def test_native_cover_finds_each_real_opencv_line_on_its_own(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], line: bytes, label: str,
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    _write_native(runtime, CV2, b"\x00" + line + b"\x00", size=LARGE + 1)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"Static copy not covered by any static_in: {CV2} ({label})",
    ]


def _static_entry(name: str, version: str = "not determined") -> dict:
    return {
        "name": name, "version": version, "version_source": "fixture", "shipped_by": "fixture",
        "static_in": [CV2], "osv": {"none": "reviewed"},
    }


def test_a_static_in_entry_clears_only_its_own_library_in_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY, _static_entry("libpng"))
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    _write_native(runtime, CV2, b"libpng version 1.6.43\x00LIBTIFF, Version 4.6.0", size=LARGE + 1)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"Static copy not covered by any static_in: {CV2} (LIBTIFF)",
    ]


@pytest.mark.parametrize(
    ("label", "text", "names"),
    [
        ("libpng", b"libpng version 1.6.43", ["libpng"]),
        ("libjpeg-turbo", b"libjpeg-turbo version 3.0.4", ["libjpeg-turbo"]),
        ("LIBTIFF", b"LIBTIFF, Version 4.6.0", ["libtiff", "LIBTIFF"]),
        ("OpenJPEG", b"openjpeg-2.5.2", ["OpenJPEG"]),
        ("zlib", b" inflate 1.3.1 Copyright 1995-2024 Mark Adler ", ["zlib", "zlib-ng"]),
        ("OpenSSL", b"OpenSSL 3.5.10 1 Dec 2026", ["OpenSSL"]),
        ("BoringSSL", b"boringssl-with-bazel", ["BoringSSL"]),
        ("protobuf", b"of the Protocol Buffer runtime library", ["protobuf"]),
        ("libwebp", b"libwebp 1.4.0", ["libwebp"]),
        ("HarfBuzz", b"HarfBuzz 9.0.0", ["HarfBuzz"]),
        ("Brotli", b"brotli 1.1.0", ["Brotli"]),
        ("zstd", b"zstd 1.5.6", ["zstd"]),
        ("lz4", b"lz4 1.9.4", ["lz4"]),
        ("snappy", b"snappy 1.2.1", ["snappy"]),
    ],
)
def test_an_entry_clears_a_label_only_under_the_inventory_names_of_that_library(
    tmp_path: Path, label: str, text: bytes, names: list[str],
) -> None:
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    _write_native(runtime, CV2, b"\x00" + text + b"\x00", size=LARGE + 1)
    for name in names:
        inventory = _inventory(tmp_path / "list.json", LIBRARY, _static_entry(name))
        assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 0, name
    for name in ("unrelated", label.upper() + "-x", "libpng" if label != "libpng" else "zstd"):
        inventory = _inventory(tmp_path / "list.json", LIBRARY, _static_entry(name))
        assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1, name


@pytest.mark.parametrize("path", ["/etc/hosts", "../outside"])
def test_native_cover_rejects_a_version_check_file_outside_the_runtime(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], path: str,
) -> None:
    entry = {**ZLIB_NG, "static_in": [], "version_check": {**ZLIB_NG["version_check"], "file": path}}
    inventory = _inventory(tmp_path / "list.json", entry)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (tmp_path / "outside").write_bytes(b"zlib-ng 2.3.3")

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"zlib-ng 2.3.3 (numpy): {path} must be relative to the runtime",
    ]


def test_native_cover_leaves_a_large_file_without_version_strings_alone(tmp_path: Path) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    _write_native(runtime, "venv/lib/ext.so", b"nothing to see", size=LARGE + 1)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 0


def test_static_entries_keep_the_form_of_the_reviewed_inventory() -> None:
    inventory = json.loads((MAC / "native-libraries.json").read_text(encoding="utf-8"))["libraries"]
    for library in inventory:
        for path in [*library.get("static_in", []), *([library["version_check"]["file"]] if "version_check" in library else [])]:
            assert not Path(path).is_absolute() and ".." not in Path(path).parts
        if "version_check" in library:
            assert re.compile(library["version_check"]["pattern"]).groups == 1


def test_reviewed_inventory_names_the_native_libraries() -> None:
    inventory = json.loads((MAC / "native-libraries.json").read_text(encoding="utf-8"))["libraries"]
    assert {
        "OpenSSL", "FFmpeg", "libX11", "libXdmcp", "xz", "libvpx", "dav1d", "libpng",
        "libjpeg-turbo", "libavif", "libwebp", "zlib", "zlib-ng", "HarfBuzz", "FreeType",
        "libtiff", "OpenJPEG", "Brotli", "Little CMS", "libzmq", "libsodium", "libsndfile",
        "FLAC", "libvorbis", "expat", "SQLite", "Tcl", "protobuf", "libxcb", "libXau",
        "libogg", "Opus", "LAME", "mpg123", "PortAudio", "bzip2", "mpdecimal", "libffi",
        "Tk", "libc++", "libomp", "libgfortran", "libquadmath", "libgcc_s", "Ninja",
    } <= {library["name"] for library in inventory}
    assert {(item["name"], item["version"]) for item in inventory} >= {
        ("Brotli", "1.2.1"), ("OpenSSL", "4.1.1"), ("OpenSSL", "3.5.10"),
        ("expat", "2.11.0"), ("SQLite", "3.55.0"), ("xz", "5.8.4"), ("xz", "5.8.5"),
        ("bzip2", "1.0.8"), ("mpdecimal", "4.0.0"), ("libffi", "3.8.3"),
    }
    for library in inventory:
        for field in ("name", "version", "version_source", "shipped_by"):
            assert isinstance(library[field], str) and library[field].strip(), library
        assert library.get("files") or library["static_in"]
        for path in [*library.get("files", []), *library.get("static_in", [])]:
            assert not Path(path).is_absolute() and ".." not in Path(path).parts
        osv = library["osv"]
        if "none" in osv:
            assert isinstance(osv["none"], str) and osv["none"].strip()
        elif osv["ecosystem"] == "crates.io":
            assert all(isinstance(osv[key], str) and osv[key] for key in ("name", "version", "marker_version", "marker_id")), library
        elif "commit" in osv:
            assert osv["ecosystem"] == "GIT" and osv["repo"].startswith("https://")
            assert re.fullmatch(r"[0-9a-f]{40}", osv["commit"]) and "tag" not in osv and "tag_commit" not in osv, library
            assert osv["marker_tag"] and osv["marker_id"]
        else:
            assert osv["ecosystem"] == "GIT"
            assert osv["repo"].startswith("https://")
            assert re.fullmatch(r"[0-9a-f]{40}", osv.get("tag_commit", "")), library
            assert osv["marker_tag"]
            assert (osv["marker_id"] and osv["tag"]) or osv["unconfirmed"]
    assert all(
        item["version_source"].startswith("assumed")
        for item in inventory
        if item["name"] in {"libXdmcp", "libwebp"} and "version_check" not in item and "version_pin" not in item
    )


def test_release_workflow_pins_scanners_stamps_and_gates_before_a_separate_push_job() -> None:
    import yaml

    path = MAC.parents[1] / ".github" / "workflows" / "mac-runtime-release.yml"
    document = path.read_text(encoding="utf-8")
    assert "vLLM 0.35" in document.splitlines()[0]
    assert "vLLM-Metal 0.35" in document.splitlines()[1]
    workflow = yaml.safe_load(document)
    env = workflow["env"]
    build_steps = workflow["jobs"]["build"]["steps"]
    syft, = [step for step in build_steps if "download-syft@" in step.get("uses", "")]
    syft_pin = syft["with"]["syft-version"]
    assert syft_pin == "${{ env.SYFT_VERSION }}"
    assert env["SYFT_VERSION"] == f"v{supply_chain.SYFT_VERSION}"
    assert env["OSV_SCANNER_VERSION"] == f"v{supply_chain.OSV_SCANNER_VERSION}"
    assert env["OSV_SCANNER_SHA256"] == "b22c02877a811c8f78956e8643efa554932b7378f590d13f8e97d4e9448a29f3"
    installed, = [step["run"] for step in build_steps if step.get("name") == "Install osv-scanner"]
    assert "${OSV_SCANNER_VERSION}/osv-scanner_darwin_arm64" in installed
    assert 'echo "${OSV_SCANNER_SHA256}  $RUNNER_TEMP/osv-scanner" | shasum -a 256 -c -' in installed

    host_check, = [step["run"] for step in build_steps if step.get("name") == "Check the runner is the bundle's platform"]
    assert "MIN_MACOS" in host_check and "runtime-image/mac/build_mac_runtime.sh" in host_check
    scripts = "\n".join(step.get("run", "") for step in build_steps)
    commands = [
        'supply_chain.py sbom', 'supply_chain.py check-sbom', '"$SYFT" scan',
        '"$tool" prepare', '"$mac" osv-scan', '"$tool" finish',
        '"$mac" native-scan', '"$mac" native-cover', '"$mac" sbom-native', '"$mac" vex-stamp', '"$mac" gate',
    ]
    offsets = [scripts.index(command) for command in commands]
    assert offsets == sorted(offsets)
    scan, = [step["run"] for step in build_steps if step.get("name") == "Scan and gate the release"]
    scan_lines = scan.splitlines()
    assert scan_lines[0] == "set -euo pipefail"
    status_check = 'test "$native_status" -eq 0'
    gate_line = next(index for index, line in enumerate(scan_lines) if line.startswith('python3 "$mac" gate '))
    assert scan_lines.index(status_check) < gate_line
    assert '"$mac" native-cover "$inventory" "$build/stage/runtime"' in scan
    gate_command = " ".join(" ".join(scan_lines[gate_line:gate_line + 3]).replace("\\", " ").split())
    assert gate_command == (
        'python3 "$mac" gate "$build/osv.json" "$build/native-osv.json" '
        '--vex "$build/openvex.stamped.json" --digests "$build/digests.json" '
        "--known runtime-image/mac/known-issues.json"
    )
    assert '--vex .vex/openvex.json --out "$build/openvex.stamped.json"' in " ".join(scan.split())
    assert '--sbom "$sbom" --commit "$commit"' in " ".join(scan.split())
    assert scan.index('commit="$(') < scan.index('"$mac" vex-stamp')
    assert 'sbom-native --list "$inventory" --sbom "$sbom" --digests "$build/digests.json"' in scan
    assert "no artifact signature or provenance" in scan

    names = [step.get("name") for step in build_steps]
    assert names.index("Scan and gate the release") + 1 == names.index("Upload the stamped statements")
    stamped_upload = build_steps[names.index("Upload the stamped statements")]
    assert "if" not in stamped_upload
    assert stamped_upload["with"]["path"] == "${{ runner.temp }}/build/openvex.stamped.json"

    # The only job that can write packages comes after the build job and its gate.
    jobs = workflow["jobs"]
    assert {name for name, job in jobs.items() if "packages" in job.get("permissions", {})} == {"push"}
    assert jobs["push"]["permissions"]["packages"] == "write"
    assert jobs["build"]["permissions"] == {"contents": "read"}
    assert jobs["push"]["needs"] == "build"
    assert jobs["push"]["if"] == "${{ inputs.push }}"
    push, = [step for step in jobs["push"]["steps"] if step.get("name") == "Push to GHCR"]
    assert 'go run "$CRANE" push' in push["run"]
    assert 'go run "$CRANE" push' not in scripts
    pushed_image, = [
        step["with"]["path"] for step in build_steps if step.get("name") == "Upload the image for the push"
    ]
    assert "${{ runner.temp }}/build/mac-runtime.oci.tar" in pushed_image.splitlines()
    uploads = [step["with"]["path"] for step in build_steps if "upload-artifact@" in step.get("uses", "")]
    upload = uploads[-1]
    assert "openvex.stamped.json" not in upload
    for artifact in ("*.spdx.json", "*.cdx.json", "osv.json", "native-osv.json", "native-swaps.json"):
        assert "${{ runner.temp }}/build/" + artifact in upload.splitlines()


@pytest.mark.parametrize(
    "tag_commit", [None, "0123456789abcdef", TAG_COMMIT.upper(), "g" * 40, 42],
    ids=["missing", "short", "uppercase", "non-hex", "non-string"],
)
def test_native_scan_rejects_an_invalid_tag_commit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], tag_commit: str | int | None,
) -> None:
    osv = {**LIBRARY["osv"]}
    if tag_commit is None:
        del osv["tag_commit"]
    else:
        osv["tag_commit"] = tag_commit
    inventory = _inventory(tmp_path / "list.json", {**LIBRARY, "osv": osv})
    output = tmp_path / "results.json"

    assert supply_chain.main(["native-scan", str(inventory), str(output)], opener=FixtureOSV([])) == 1
    assert "OpenSSL 4.1.1 (opencv-python): tag_commit" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize("tag_has_findings", [False, True])
def test_native_scan_reports_the_union_of_tag_and_commit_findings(
    tmp_path: Path, tag_has_findings: bool,
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    output = tmp_path / "results.json"
    tag_records = [{"id": "OSV-EXAMPLE-2"}, {"id": "OSV-EXAMPLE-3"}] if tag_has_findings else []
    expected = [("OSV-EXAMPLE-1", ["commit"]), ("OSV-EXAMPLE-2", ["commit"])]
    if tag_has_findings:
        expected[1] = ("OSV-EXAMPLE-2", ["tag", "commit"])
        expected.append(("OSV-EXAMPLE-3", ["tag"]))
    opener = FixtureOSV([
        *_queries(
            {"vulns": tag_records},
            {"vulns": [{"id": "CVE-2022-0778"}]},
            commit={"vulns": [{"id": "OSV-EXAMPLE-1"}, {"id": "OSV-EXAMPLE-2"}]},
        ),
        *((f"vulns/{vid}", None, {"id": vid}) for vid, _ in expected),
    ])

    assert supply_chain.main(["native-scan", str(inventory), str(output)], opener=opener) == 0
    opener.assert_complete()
    package, = json.loads(output.read_text(encoding="utf-8"))["results"][0]["packages"]
    assert [(record["id"], record["found_by"]) for record in package["vulnerabilities"]] == expected
    assert [group["ids"] for group in package["groups"]] == [[vid] for vid, _ in expected]


def test_native_scan_lists_libraries_without_an_osv_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    reason = "No marker hit for https://example.com/library with tags v1.0 and v1.1"
    library = {**LIBRARY, "name": "example", "osv": {"none": reason}}
    inventory = _inventory(tmp_path / "list.json", library)
    output = tmp_path / "result.json"

    assert supply_chain.main(["native-scan", str(inventory), str(output)], opener=FixtureOSV([])) == 0
    assert f"not scanned, {reason}" in capsys.readouterr().out
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["results"] == []
    assert [(item["name"], item["reason"]) for item in report["unscanned"]] == [("example", reason)]


def test_native_scan_refuses_an_unconfirmed_git_entry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    note = "Confirm which tag form OSV accepts."
    library = {**LIBRARY, "osv": {**LIBRARY["osv"], "unconfirmed": note}}
    inventory = _inventory(tmp_path / "list.json", library)
    output = tmp_path / "result.json"

    assert supply_chain.main(["native-scan", str(inventory), str(output)], opener=FixtureOSV([])) == 1
    assert f"OpenSSL 4.1.1 (opencv-python): {note}" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ({"vulns": [], "next_page_token": "fixture-next-page"}, "OSV returned a partial result"),
        ({"vulns": {}}, "expected an OSV vulnerability list"),
        ([], "expected an OSV response object"),
        ({"padding": "x" * (10 * 1024 * 1024)}, "OSV response exceeds the size limit"),
    ],
    ids=["partial", "vulns-object", "response-array", "oversize"],
)
def test_native_scan_rejects_unusable_osv_responses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], response: dict | list, error: str,
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    output = tmp_path / "results.json"

    def opener(request: Request, *, timeout: float) -> io.BytesIO:
        assert request.full_url == "https://api.osv.dev/v1/query"
        return io.BytesIO(json.dumps(response).encode())

    assert supply_chain.main(["native-scan", str(inventory), str(output)], opener=opener) == 1
    assert f"OpenSSL 4.1.1 (opencv-python): {error}" in capsys.readouterr().err
    assert not output.exists()


@pytest.mark.parametrize(
    "error",
    [
        URLError("unavailable"),
        TimeoutError("request timed out"),
        HTTPError("https://api.osv.dev/v1/query", 503, "Service Unavailable", {}, None),
    ],
    ids=["url-error", "timeout", "http-503"],
)
def test_native_scan_fails_when_osv_is_unavailable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], error: OSError,
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    output = tmp_path / "results.json"
    output.write_text('{"results": []}', encoding="utf-8")

    def opener(request: Request, *, timeout: float) -> io.BytesIO:
        assert request.full_url == "https://api.osv.dev/v1/query"
        raise error

    assert supply_chain.main(["native-scan", str(inventory), str(output)], opener=opener) == 1
    assert f"OpenSSL 4.1.1 (opencv-python): {error}" in capsys.readouterr().err
    assert not output.exists()


def test_native_scan_rejects_a_mismatched_detail_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    output = tmp_path / "results.json"
    opener = FixtureOSV([
        *_queries({"vulns": [{"id": "OSV-EXAMPLE-1"}]}, {"vulns": [{"id": "CVE-2022-0778"}]}, commit={}),
        ("vulns/OSV-EXAMPLE-1", None, {"id": "OSV-EXAMPLE-2"}),
    ])

    assert supply_chain.main(["native-scan", str(inventory), str(output)], opener=opener) == 1
    opener.assert_complete()
    assert "OpenSSL 4.1.1 (opencv-python): OSV returned the wrong record for OSV-EXAMPLE-1" in capsys.readouterr().err
    assert not output.exists()


def _reviewed_sbom_purls(tmp_path: Path) -> list[tuple[str, str]]:
    sbom = tmp_path / "sbom.json"
    sbom.write_text('{"components": []}', encoding="utf-8")
    digests = tmp_path / "digests.json"
    digests.write_text(json.dumps({"manifest_digest": "sha256:" + "ab" * 32}), encoding="utf-8")

    assert supply_chain.main(["sbom-native", "--list", str(MAC / "native-libraries.json"), "--sbom", str(sbom),
                              "--digests", str(digests)]) == 0
    return [(item["name"], item["purl"]) for item in json.loads(sbom.read_text(encoding="utf-8"))["components"]]


def test_every_entry_of_the_reviewed_inventory_gives_its_own_purl(tmp_path: Path) -> None:
    inventory = json.loads((MAC / "native-libraries.json").read_text(encoding="utf-8"))["libraries"]

    purls = [purl for _, purl in _reviewed_sbom_purls(tmp_path)]

    assert len(purls) == len(inventory)
    assert len(set(purls)) == len(purls)
    assert all("?file_name=" in purl for purl in purls)


def test_the_reviewed_inventory_gives_each_copy_of_a_library_its_own_purl(tmp_path: Path) -> None:
    purls = _reviewed_sbom_purls(tmp_path)
    site = "venv%2Flib%2Fpython3.12%2Fsite-packages%2F"

    assert [purl for name, purl in purls if name == "OpenJPEG"] == [
        f"pkg:generic/OpenJPEG@2.5.4?file_name={site}PIL%2F.dylibs%2Flibopenjp2.2.5.4.dylib"
        "&vcs_url=https%3A%2F%2Fgithub.com%2Fuclouvain%2Fopenjpeg",
        f"pkg:generic/OpenJPEG@2.5.4?file_name={site}cv2%2Fcv2.abi3.so"
        "&vcs_url=https%3A%2F%2Fgithub.com%2Fuclouvain%2Fopenjpeg",
    ]
    assert [purl for name, purl in purls if name == "FLAC"] == [
        f"pkg:generic/FLAC@1.4.3?file_name={site}_soundfile_data%2Flibsndfile_arm64.dylib"
        "&vcs_url=https%3A%2F%2Fgithub.com%2Fxiph%2Fflac",
    ]


def test_the_reviewed_inventory_lists_the_soundfile_copies_as_static_and_libsndfile_as_a_file() -> None:
    inventory = json.loads((MAC / "native-libraries.json").read_text(encoding="utf-8"))["libraries"]
    inside = "venv/lib/python3.12/site-packages/_soundfile_data/libsndfile_arm64.dylib"

    by_name = {item["name"]: item for item in inventory if item["shipped_by"] == "soundfile"}

    assert by_name["libsndfile"]["files"] == [inside] and "static_in" not in by_name["libsndfile"]
    for name in ("FLAC", "libvorbis", "libogg", "Opus", "LAME", "mpg123"):
        assert by_name[name]["static_in"] == [inside] and by_name[name].get("files", []) == [], name


def test_every_static_copy_with_a_version_checks_it_in_the_file() -> None:
    inventory = json.loads((MAC / "native-libraries.json").read_text(encoding="utf-8"))["libraries"]
    static = [item for item in inventory if "static_in" in item]

    assert len(static) >= 24
    for library in static:
        if library["version"] != "not determined":
            assert "version_check" in library or "version_pin" in library, library["name"]
            if "version_check" in library:
                assert library["version_check"]["file"] in library["static_in"], library["name"]
        else:
            assert library["version_source"].startswith("Not determined"), library["name"]


@pytest.mark.parametrize("name", ["Libpng", "LIBPNG", "libPNG"])
def test_a_static_in_entry_named_in_another_case_does_not_clear_the_libpng_label(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str,
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY, _static_entry(name))
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    _write_native(runtime, CV2, b"libpng version 1.6.43", size=LARGE + 1)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [f"Static copy not covered by any static_in: {CV2} (libpng)"]


# -- version_pin, presence_check, bundled_check -----------------------------------------------

def _macho(*dylibs: str, command: int = 0x0C) -> bytes:
    """A thin 64-bit little-endian Mach-O header with one load command per dylib name."""
    commands = b""
    for name in dylibs:
        raw = name.encode() + b"\0"
        raw += b"\0" * (-(24 + len(raw)) % 8)
        commands += struct.pack("<IIIIII", command, 24 + len(raw), 24, 0, 0, 0) + raw
    header = struct.pack("<IiiIIIII", 0xFEEDFACF, 0x0100000C, 0, 6, len(dylibs), len(commands), 0, 0)
    return header + commands


def _fat(*slices: bytes) -> bytes:
    offset = 8 + 20 * len(slices)
    table, body = b"", b""
    for item in slices:
        table += struct.pack(">IIIII", 0x0100000C, 0, offset + len(body), len(item), 14)
        body += item
    return struct.pack(">II", 0xCAFEBABE, len(slices)) + table + body


PIN_FILE = "venv/lib/python3.12/site-packages/cv2/cv2.abi3.so"
PIN_META = "venv/lib/python3.12/site-packages/opencv_python-5.1.0.95.dist-info/METADATA"
PINNED = {
    "name": "libwebp", "version": "1.6.0", "version_source": "from the source of OpenCV 5.1.0", "shipped_by": "opencv-python",
    "static_in": [PIN_FILE],
    "version_pin": {
        "checks": [
            {"file": PIN_FILE, "pattern": r"Version control: +(\S+)", "expected": "5.1.0"},
            {"file": PIN_META, "pattern": r"(?m)^Version: (\S+)$", "expected": "5.1.0.95"},
        ],
        "source": "OpenCV tag 5.1.0, 3rdparty/libwebp/src/dec/vp8i_dec.h: 1/6/0",
    },
    "presence_check": {"file": PIN_FILE, "pattern": r"WEBP: +build \(ver decoder: 0x[0-9a-f]+"},
    "bundled_check": {"file": PIN_FILE, "must_match": [r"3rdparty dependencies:[^\n]*\blibwebp\b"], "must_not_link": "webp"},
    "osv": {"none": "fixture"},
}
PIN_BYTES = (
    b"Version control: 5.1.0\n    3rdparty dependencies:       libpng libwebp zlib\n"
    b"    WEBP:                        build (ver decoder: 0x0210, encoder: 0x0210)\n"
)


def _pinned_runtime(tmp_path: Path, *, binary: bytes = PIN_BYTES, links: tuple[str, ...] = ("/usr/lib/libSystem.B.dylib",),
                    meta: bytes | None = b"Metadata-Version: 2.4\nVersion: 5.1.0.95\n") -> Path:
    runtime = tmp_path / "runtime"
    path = runtime / PIN_FILE
    path.parent.mkdir(parents=True)
    path.write_bytes(_macho(*links) + binary)
    if meta is not None:
        (runtime / PIN_META).parent.mkdir(parents=True)
        (runtime / PIN_META).write_bytes(meta)
    return runtime


def _cover(tmp_path: Path, runtime: Path, entry: dict, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[str]]:
    inventory = _inventory(tmp_path / "list.json", entry)
    code = supply_chain.main(["native-cover", str(inventory), str(runtime)])
    return code, capsys.readouterr().err.splitlines()


def test_a_pinned_copy_with_all_proofs_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _cover(tmp_path, _pinned_runtime(tmp_path), PINNED, capsys) == (0, [])


def _without(entry: dict, *path: str) -> dict:
    copy = json.loads(json.dumps(entry))
    target = copy
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]
    return copy


def _changed(entry: dict, value: object, *path: object) -> dict:
    copy = json.loads(json.dumps(entry))
    target = copy
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return copy


ID = "libwebp 1.6.0 (opencv-python)"


@pytest.mark.parametrize(
    ("kwargs", "entry", "message"),
    [
        ({"binary": b"Version control: 5.0.0\n3rdparty dependencies: libwebp\nWEBP: build (ver decoder: 0x02"}, PINNED,
         f"{ID}: version_pin found 5.0.0 in {PIN_FILE}, expected 5.1.0"),
        ({"binary": b"3rdparty dependencies: libwebp\nWEBP: build (ver decoder: 0x02"}, PINNED,
         f"{ID}: version_pin pattern not found in {PIN_FILE}"),
        ({"meta": b"Version: 5.1.0.96\n"}, PINNED, f"{ID}: version_pin found 5.1.0.96 in {PIN_META}, expected 5.1.0.95"),
        ({"meta": None}, PINNED, f"{ID}: version_pin file {PIN_META} does not exist"),
        ({}, _changed(PINNED, r"Version control: +(\S+)(\S*)", "version_pin", "checks", 0, "pattern"),
         f"{ID}: version_pin pattern needs exactly one group"),
        ({}, _changed(PINNED, r"Version control: +\S+", "version_pin", "checks", 0, "pattern"),
         f"{ID}: version_pin pattern needs exactly one group"),
        ({}, _changed(PINNED, "Version control: +(", "version_pin", "checks", 0, "pattern"), None),
        ({}, _without(PINNED, "version_pin", "source"), f"{ID}: version_pin needs a source text"),
        ({}, _changed(PINNED, "  ", "version_pin", "source"), f"{ID}: version_pin needs a source text"),
        ({}, _changed(PINNED, [], "version_pin", "checks"), f"{ID}: version_pin needs a list of checks"),
        ({}, _changed(PINNED, "/etc/hosts", "version_pin", "checks", 0, "file"),
         f"{ID}: /etc/hosts must be relative to the runtime"),
    ],
)
def test_a_version_pin_fails_loudly_and_names_the_entry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kwargs: dict, entry: dict, message: str | None,
) -> None:
    code, lines = _cover(tmp_path, _pinned_runtime(tmp_path, **kwargs), entry, capsys)

    assert code == 1
    if message is None:
        assert len(lines) == 1 and lines[0].startswith(f"{ID}: version_pin pattern is invalid")
    else:
        assert lines == [message]


@pytest.mark.parametrize(
    ("kwargs", "entry", "message"),
    [
        ({"binary": b"Version control: 5.1.0\n3rdparty dependencies: libwebp\n"}, PINNED,
         f"{ID}: presence_check pattern not found in {PIN_FILE}"),
        ({}, _without(PINNED, "presence_check"), f"{ID}: a version_pin entry needs a presence_check"),
        ({}, _without(PINNED, "bundled_check"), f"{ID}: a version_pin entry needs a bundled_check"),
        ({"binary": PIN_BYTES.replace(b"libwebp", b"libpng")}, PINNED,
         f"{ID}: bundled_check must_match 3rdparty dependencies:[^\\n]*\\blibwebp\\b not found in {PIN_FILE}"),
        ({"links": ("/usr/lib/libSystem.B.dylib", "@loader_path/.dylibs/libwebp.7.dylib")}, PINNED,
         f"{ID}: bundled_check {PIN_FILE} links @loader_path/.dylibs/libwebp.7.dylib, which matches webp"),
        ({"binary": PIN_BYTES + b"libwebp.7.dylib"}, PINNED, None),
    ],
)
def test_a_pinned_copy_needs_its_presence_and_bundled_proofs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kwargs: dict, entry: dict, message: str | None,
) -> None:
    code, lines = _cover(tmp_path, _pinned_runtime(tmp_path, **kwargs), entry, capsys)

    if message is None:
        assert (code, lines) == (0, [])  # a dylib name in the bytes, not in the load commands, is not a link
    else:
        assert code == 1
        assert lines == [message]


@pytest.mark.parametrize("command", [0x0C, 0x80000018, 0x8000001F, 0x20])
def test_must_not_link_reads_every_kind_of_dylib_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: int,
) -> None:
    runtime = _pinned_runtime(tmp_path)
    (runtime / PIN_FILE).write_bytes(_macho("libwebp.7.dylib", command=command) + PIN_BYTES)

    code, lines = _cover(tmp_path, runtime, PINNED, capsys)

    assert code == 1 and lines == [f"{ID}: bundled_check {PIN_FILE} links libwebp.7.dylib, which matches webp"]


def test_must_not_link_reads_every_slice_of_a_fat_binary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _pinned_runtime(tmp_path)
    (runtime / PIN_FILE).write_bytes(_fat(_macho("/usr/lib/libSystem.B.dylib"), _macho("libwebp.7.dylib")) + PIN_BYTES)

    code, lines = _cover(tmp_path, runtime, PINNED, capsys)

    assert code == 1 and lines == [f"{ID}: bundled_check {PIN_FILE} links libwebp.7.dylib, which matches webp"]


def test_a_fat_binary_without_a_forbidden_link_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _pinned_runtime(tmp_path)
    (runtime / PIN_FILE).write_bytes(_fat(_macho("/usr/lib/libSystem.B.dylib"), _macho("/usr/lib/libc++.1.dylib")) + PIN_BYTES)

    assert _cover(tmp_path, runtime, PINNED, capsys) == (0, [])


def test_a_file_that_is_not_a_mach_o_cannot_prove_a_bundled_copy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _pinned_runtime(tmp_path)
    (runtime / PIN_FILE).write_bytes(b"text only " + PIN_BYTES)

    code, lines = _cover(tmp_path, runtime, PINNED, capsys)

    assert code == 1 and len(lines) == 1 and "cannot read the load commands" in lines[0]


def test_a_cut_off_mach_o_cannot_prove_a_bundled_copy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _pinned_runtime(tmp_path)
    (runtime / PIN_FILE).write_bytes(_macho("libSystem.dylib")[:40])

    code, lines = _cover(tmp_path, runtime, PINNED, capsys)

    assert code == 1 and any("cannot read the load commands" in line for line in lines)


@pytest.mark.parametrize("field", ["files", "static_in"])
@pytest.mark.parametrize("value", [None, "venv/lib/x.so", {"a": 1}])
def test_a_location_field_that_is_not_a_list_is_a_clean_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, value: object,
) -> None:
    entry = {**LIBRARY, field: value}
    inventory = _inventory(tmp_path / "list.json", entry)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    name = f"OpenSSL 4.1.1 (opencv-python): {field} must be a list"

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [name]
    digests = tmp_path / "digests.json"
    digests.write_text(json.dumps({"manifest_digest": "sha256:" + "ab" * 32}), encoding="utf-8")
    sbom = tmp_path / "sbom.json"
    sbom.write_text(json.dumps({"components": []}), encoding="utf-8")
    capsys.readouterr()

    code = supply_chain.main(["sbom-native", "--list", str(inventory), "--sbom", str(sbom), "--digests", str(digests)])

    assert code != 0 and name in capsys.readouterr().err
    assert json.loads(sbom.read_text(encoding="utf-8")) == {"components": []}


def test_the_grpc_error_text_alone_is_not_a_boringssl_copy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    text = b"grpc_tls_identity_pairs_add_pair_with_signer is only supported with BoringSSL."
    _write_native(runtime, "venv/lib/ext.so", b"\x00" + text + b"\x00", size=LARGE + 1)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 0
    assert capsys.readouterr().err == ""


def test_every_pinned_entry_of_the_reviewed_inventory_has_all_three_proofs() -> None:
    inventory = json.loads((MAC / "native-libraries.json").read_text(encoding="utf-8"))["libraries"]
    pinned = {(item["name"], item["version"]): item for item in inventory if "version_pin" in item}

    assert {("libwebp", "1.6.0"), ("protobuf", "3.21.12"), ("BoringSSL", "0.20260929.0")} <= set(pinned)
    for item in [item for item in inventory if "version_pin" in item]:
        assert "version_check" not in item
        assert item["presence_check"]["file"] == item["bundled_check"]["file"] in item["static_in"]
        assert item["version_pin"]["source"].strip()
        assert len(item["version_pin"]["checks"]) >= 2
        assert all(check["expected"] and re.compile(check["pattern"]).groups == 1 for check in item["version_pin"]["checks"])
    assert pinned[("libwebp", "1.6.0")]["version_pin"]["checks"][0]["file"] in pinned[("libwebp", "1.6.0")]["static_in"]
    assert pinned[("protobuf", "3.21.12")]["version_pin"]["checks"][0] == {
        "file": "venv/lib/python3.12/site-packages/torch/lib/libtorch_cpu.dylib",
        "pattern": "(af1d942f8f63bd38a2970291979fcce6850c9cc5)", "expected": "af1d942f8f63bd38a2970291979fcce6850c9cc5",
    }
    assert pinned[("BoringSSL", "0.20260929.0")]["bundled_check"]["must_not_link"] == "libssl|libcrypto"
    assert pinned[("BoringSSL", "0.20260929.0")]["osv"] == {"none": pinned[("BoringSSL", "0.20260929.0")]["osv"]["none"]}


def test_a_static_copy_with_a_version_has_a_check_or_a_pin_in_the_reviewed_inventory() -> None:
    inventory = json.loads((MAC / "native-libraries.json").read_text(encoding="utf-8"))["libraries"]

    for item in inventory:
        if item.get("static_in") and item["version"] != "not determined":
            assert "version_check" in item or "version_pin" in item, item["name"]


def test_the_false_boringssl_copy_in_libarrow_flight_is_gone() -> None:
    inventory = json.loads((MAC / "native-libraries.json").read_text(encoding="utf-8"))["libraries"]

    assert [item["static_in"] for item in inventory if item["name"] == "BoringSSL"] == [
        ["venv/lib/python3.12/site-packages/grpc/_cython/cygrpc.cpython-312-darwin.so"],
    ]
    assert any(
        item["name"] == "OpenSSL" and item["version"] == "3.6.5" and item["static_in"] == [
            "venv/lib/python3.12/site-packages/pyarrow/libarrow_flight.2600.dylib"]
        for item in inventory
    )


def test_a_pin_fails_when_the_file_holds_two_different_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _pinned_runtime(tmp_path, binary=PIN_BYTES + b"Version control: 5.0.0\n")

    code, lines = _cover(tmp_path, runtime, PINNED, capsys)

    assert code == 1
    assert lines == [f"{ID}: version_pin found 5.0.0 and 5.1.0 in {PIN_FILE}, expected 5.1.0"]


def test_a_pin_passes_when_every_match_gives_the_expected_value(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _pinned_runtime(tmp_path, binary=PIN_BYTES + b"Version control: 5.1.0\n")

    assert _cover(tmp_path, runtime, PINNED, capsys) == (0, [])


def test_native_cover_fails_a_static_copy_with_a_version_and_no_check_or_pin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = _pinned_runtime(tmp_path)
    entry = {key: value for key, value in PINNED.items() if key not in {"version_pin", "presence_check", "bundled_check"}}

    code, lines = _cover(tmp_path, runtime, entry, capsys)

    assert code == 1
    assert lines == [f"{ID}: has a version but neither a version_check nor a version_pin"]
    assert _cover(tmp_path, runtime, {**entry, "version": "not determined"}, capsys) == (0, [])


@pytest.mark.parametrize("slice_bytes", [
    struct.pack("<IiiIIIII", 0xFEEDFACE, 12, 0, 6, 0, 0, 0, 0),  # 32-bit
    struct.pack(">IiiIIIII", 0xFEEDFACF, 0x0100000C, 0, 6, 0, 0, 0, 0),  # big-endian
])
def test_an_unreadable_second_slice_of_a_fat_binary_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], slice_bytes: bytes,
) -> None:
    runtime = _pinned_runtime(tmp_path)
    (runtime / PIN_FILE).write_bytes(_fat(_macho("/usr/lib/libSystem.B.dylib"), slice_bytes) + PIN_BYTES)

    code, lines = _cover(tmp_path, runtime, PINNED, capsys)

    assert code == 1 and len(lines) == 2 and "cannot read the load commands" in lines[0]
    assert lines[1].startswith(f"Cannot read the symbols of {PIN_FILE}: ")


@pytest.mark.parametrize("field", ["presence_check", "bundled_check"])
def test_a_proof_must_read_a_file_that_static_in_matches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str,
) -> None:
    runtime = _pinned_runtime(tmp_path, meta=b"Version: 5.1.0.95\n3rdparty dependencies: libwebp\nWEBP: build (ver decoder: 0x0210\n")
    entry = _changed(PINNED, PIN_META, field, "file")

    code, lines = _cover(tmp_path, runtime, entry, capsys)

    assert code == 1
    assert len(lines) == 1 and lines[0] == f"{ID}: {field} file {PIN_META} is not one of the files that static_in matches"


def test_a_proof_file_may_be_found_through_a_glob_in_static_in(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = {**PINNED, "static_in": [PIN_FILE.replace("cv2.abi3.so", "cv2.*.so")]}

    assert _cover(tmp_path, _pinned_runtime(tmp_path), entry, capsys) == (0, [])


def _fat64(*slices: bytes) -> bytes:
    offset = 8 + 32 * len(slices)
    table, body = b"", b""
    for item in slices:
        table += struct.pack(">iiQQII", 0x0100000C, 0, offset + len(body), len(item), 14, 0)
        body += item
    return struct.pack(">II", 0xCAFEBABF, len(slices)) + table + body


def test_a_forbidden_link_in_the_second_slice_of_a_fat64_binary_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = _pinned_runtime(tmp_path)
    (runtime / PIN_FILE).write_bytes(_fat64(_macho("/usr/lib/libSystem.B.dylib"), _macho("libwebp.7.dylib")) + PIN_BYTES)

    code, lines = _cover(tmp_path, runtime, PINNED, capsys)

    assert code == 1 and lines == [f"{ID}: bundled_check {PIN_FILE} links libwebp.7.dylib, which matches webp"]


def test_a_fat64_binary_without_a_forbidden_link_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _pinned_runtime(tmp_path)
    (runtime / PIN_FILE).write_bytes(_fat64(_macho("/usr/lib/libSystem.B.dylib"), _macho("/usr/lib/libc++.1.dylib")) + PIN_BYTES)

    assert _cover(tmp_path, runtime, PINNED, capsys) == (0, [])


@pytest.mark.parametrize("field", ["version_pin", "presence_check", "bundled_check"])
def test_a_proof_file_outside_the_runtime_is_refused_in_each_field(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str,
) -> None:
    entry = _changed(PINNED, "../x", "version_pin", "checks", 0, "file") if field == "version_pin" else _changed(PINNED, "../x", field, "file")
    (tmp_path / "x").write_bytes(b"Version control: 5.1.0")

    code, lines = _cover(tmp_path, _pinned_runtime(tmp_path), entry, capsys)

    assert code == 1
    assert lines == [f"{ID}: ../x must be relative to the runtime"]


@pytest.mark.parametrize(("text", "found"), [
    (b"BORINGSSL_", False), (b"BORINGSSL_ab", False), (b"BORINGSSL_abc", True), (b"BORINGSSL_keccak_st", True),
])
def test_a_boringssl_symbol_needs_a_suffix_of_three_characters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: bytes, found: bool,
) -> None:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    _write_native(runtime, "venv/lib/ext.so", b"\x00" + text + b"\x00", size=LARGE + 1)

    code = supply_chain.main(["native-cover", str(inventory), str(runtime)])

    expected = ["Static copy not covered by any static_in: venv/lib/ext.so (BoringSSL)"] if found else []
    assert code == int(found)
    assert capsys.readouterr().err.splitlines() == expected


# -- defined symbols (STATIC_SYMBOL_PATTERNS) -------------------------------------------------

N_UNDF_EXT, N_ABS_EXT, N_SECT, N_SECT_EXT, N_SECT_PEXT_EXT, N_INDR_EXT, N_STAB_FUN = 0x01, 0x03, 0x0E, 0x0F, 0x1F, 0x0B, 0x24
SYMBOL_FILE = "venv/lib/ext.so"


def _symbol_macho(*symbols: tuple[str, int], command: int = 2) -> bytes:
    """A thin 64-bit Mach-O with one LC_SYMTAB: nlist_64 entries (name, n_type) and their string table."""
    strings, entries = b"\0", b""
    for name, kind in symbols:
        entries += struct.pack("<IBBHQ", len(strings), kind, 0 if kind & 0x0E == 0 else 1, 0, 0x1000)
        strings += name.encode() + b"\0"
    offset = 32 + 24
    table = struct.pack("<IIIIII", command, 24, offset, len(symbols), offset + len(entries), len(strings))
    header = struct.pack("<IiiIIIII", 0xFEEDFACF, 0x0100000C, 0, 6, 1, 24, 0, 0)
    return header + table + entries + strings


def _symbol_runtime(tmp_path: Path, binary: bytes, relative: str = SYMBOL_FILE) -> Path:
    runtime = tmp_path / "runtime"
    _write_native(runtime, LIBRARY["files"][0])
    path = runtime / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(binary)
    return runtime


def _swept(tmp_path: Path, runtime: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, list[str]]:
    inventory = _inventory(tmp_path / "list.json", LIBRARY)
    code = supply_chain.main(["native-cover", str(inventory), str(runtime)])
    return code, capsys.readouterr().err.splitlines()


def _not_covered(label: str, relative: str = SYMBOL_FILE) -> str:
    return f"Static copy not covered by any static_in: {relative} ({label})"


@pytest.mark.parametrize("kind", [N_SECT_EXT, N_SECT, N_SECT_PEXT_EXT, N_ABS_EXT, N_INDR_EXT, 0x1E])
def test_a_defined_symbol_finds_its_label_whatever_its_visibility(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: int,
) -> None:
    runtime = _symbol_runtime(tmp_path, _symbol_macho(("_ZSTD_versionNumber", kind)))

    assert _swept(tmp_path, runtime, capsys) == (1, [_not_covered("zstd")])


@pytest.mark.parametrize("kind", [0x00, N_UNDF_EXT, 0x10, 0x11])
def test_an_undefined_symbol_with_the_same_name_finds_no_label(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: int,
) -> None:
    runtime = _symbol_runtime(tmp_path, _symbol_macho(("_ZSTD_versionNumber", kind), ("_inflateInit2_", N_UNDF_EXT)))

    assert _swept(tmp_path, runtime, capsys) == (0, [])


def test_a_debugger_entry_is_not_a_defined_symbol(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _symbol_runtime(tmp_path, _symbol_macho(("_ZSTD_versionNumber", N_STAB_FUN)))

    assert _swept(tmp_path, runtime, capsys) == (0, [])


def test_a_symbol_is_matched_from_the_start_of_its_own_name(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _symbol_runtime(tmp_path, _symbol_macho(("__ZSTD_x", N_SECT_EXT), ("a_ZSTD_b", N_SECT_EXT), ("_ZSTD", N_SECT_EXT)))

    assert _swept(tmp_path, runtime, capsys) == (0, [])


def test_defined_symbols_of_two_labels_in_one_file_give_one_line_each_sorted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = _symbol_runtime(tmp_path, _symbol_macho(("_ZSTD_versionNumber", N_SECT_EXT), ("_BZ2_bzlibVersion", N_SECT_EXT)))

    assert _swept(tmp_path, runtime, capsys) == (1, [_not_covered("bzip2"), _not_covered("zstd")])


def test_the_defined_symbols_of_every_slice_of_a_fat_file_count(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    quiet = _symbol_macho(("_main", N_SECT_EXT))
    loud = _symbol_macho(("_BZ2_bzlibVersion", N_SECT_EXT))
    for fat in (_fat(quiet, loud), _fat64(quiet, loud)):
        runtime = _symbol_runtime(tmp_path, fat)

        assert _swept(tmp_path, runtime, capsys) == (1, [_not_covered("bzip2")])


def test_a_file_without_a_symbol_table_is_swept_by_its_text_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _symbol_runtime(tmp_path, THIN_HEADER + b"\0libpng version 1.6.43\0")
    assert _swept(tmp_path, runtime, capsys) == (1, [_not_covered("libpng")])

    runtime = _symbol_runtime(tmp_path, THIN_HEADER + b"\0nothing\0")
    assert _swept(tmp_path, runtime, capsys) == (0, [])


def test_text_and_symbols_of_one_file_are_both_swept(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _symbol_runtime(tmp_path, _symbol_macho(("_BZ2_bzlibVersion", N_SECT_EXT)) + b"\0libpng version 1.6.43\0")

    assert _swept(tmp_path, runtime, capsys) == (1, [_not_covered("bzip2"), _not_covered("libpng")])


@pytest.mark.parametrize("damage", ["table_past_end", "strings_past_end", "command_past_end", "bad_command_size", "short_slice"])
def test_an_unreadable_symbol_table_fails_the_sweep(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], damage: str,
) -> None:
    good = _symbol_macho(("_ZSTD_versionNumber", N_SECT_EXT))
    broken = {
        "table_past_end": good[:60],
        "strings_past_end": good[:-8],
        "command_past_end": good[:40],
        "bad_command_size": good[:36] + struct.pack("<I", 4) + good[40:],
        "short_slice": _fat(good[:20]),
    }[damage]
    runtime = _symbol_runtime(tmp_path, broken)

    code, lines = _swept(tmp_path, runtime, capsys)

    assert code == 1
    assert len(lines) == 1 and lines[0].startswith(f"Cannot read the symbols of {SYMBOL_FILE}: ")


def test_a_file_shorter_than_a_header_has_no_symbols(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _symbol_runtime(tmp_path, MACHO)

    assert _swept(tmp_path, runtime, capsys) == (0, [])


def test_a_small_file_with_an_unreviewed_static_copy_is_named(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _symbol_runtime(tmp_path, THIN_HEADER + b"\0libpng version 1.6.43\0")

    assert (runtime / SYMBOL_FILE).stat().st_size < 100
    assert _swept(tmp_path, runtime, capsys) == (1, [_not_covered("libpng")])


def test_a_library_listed_in_files_clears_its_own_label_in_that_file_and_no_other(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    png = "venv/lib/python3.12/site-packages/PIL/.dylibs/libpng16.16.dylib"
    entry = {**LIBRARY, "name": "libpng", "version": "1.6.58", "files": [png]}
    runtime = tmp_path / "runtime"
    _write_native(runtime, png, b"\0libpng version 1.6.58\0PNG: build (ver 1.6.58)")
    inventory = _inventory(tmp_path / "list.json", entry)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 0

    _write_native(runtime, png, b"\0libpng version 1.6.58\0zstd 1.5.6")
    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [_not_covered("zstd", png)]


def test_an_entry_named_otherwise_does_not_clear_a_label_in_its_files(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    png = "venv/lib/python3.12/site-packages/PIL/.dylibs/libpng16.16.dylib"
    entry = {**LIBRARY, "name": "pillow", "files": [png]}
    runtime = tmp_path / "runtime"
    _write_native(runtime, png, b"\0libpng version 1.6.58\0")
    inventory = _inventory(tmp_path / "list.json", entry)

    assert supply_chain.main(["native-cover", str(inventory), str(runtime)]) == 1
    assert capsys.readouterr().err.splitlines() == [_not_covered("libpng", png)]


# -- libraries compiled into pyarrow, grpcio and sentencepiece ---------------------------------

# (label, the inventory name that clears it, text of a compiled-in copy, text of a file that only imports the library)
BUILD_LABELS = [
    ("gRPC", "gRPC", b"/work/grpcio-1.86.0/src/core/lib/surface/call.cc", b"grpc_channel_create src/core/mod.rs"),
    ("gRPC", "gRPC", b"/x/buildtrees/grpc/src/v1.81.1-f067b41624.clean/src/core/lib/iomgr/error.cc", b"_grpc_init grpc_core"),
    ("abseil", "abseil", b"/work/grpcio-1.86.0/third_party/abseil-cpp/absl/strings/numbers.cc", b"__ZN4absl12lts_202605263Mutex4LockEv"),
    ("abseil", "abseil", b"/x/buildtrees/abseil/src/20260107.1-b1a4a53e9a.clean/absl/log/globals.cc", b"lts_20260107"),
    ("abseil", "abseil", b"/build/abseil-cpp-src/absl/strings/numbers.cc", b"abseil-cpp"),
    ("re2", "re2", b"/work/grpcio-1.86.0/third_party/re2/re2/re2.cc", b"__ZN3re23RE2C1EPKc"),
    ("re2", "re2", b"/x/buildtrees/re2/src/86bb745f55-648e6b982e.clean/re2/re2.cc", b"re2::RE2"),
    ("c-ares", "c-ares", b"/work/grpcio-1.86.0/third_party/cares/cares/src/lib/ares_init.c", b"_ares_init ares_library_init"),
    ("c-ares", "c-ares", b"/x/buildtrees/c-ares/src/v1.34.9-0123456789.clean/src/lib/ares_init.c", b"libcares.2.dylib"),
    ("utf8proc", "utf8proc", b"Memory for processing UTF-8 data could not be allocated.", b"utf8proc_NFC utf8proc_version"),
    ("curl", "curl", b"/x/buildtrees/curl/src/url-8_23_0-7ec8cad9a3.clean/lib/url.c", b"curl_easy_init curl-config"),
    ("curl", "curl", b"libcurl/8.23.0 SecureTransport", b"libcurl.4.dylib"),
    ("google-cloud-cpp", "google-cloud-cpp", b"/x/buildtrees/google-cloud-cpp/src/v2.37.0-dcffbfa290.clean/google/cloud/x.cc",
     b"__ZN6google5cloud7StatusOr"),
    ("opentelemetry-cpp", "opentelemetry-cpp", b"/x/buildtrees/opentelemetry-cpp/src/v1.29.0-a7cfeb0d25.clean/api/x.h",
     b"__ZN13opentelemetry3sdk"),
    ("protobuf", "protobuf", b"/x/buildtrees/protobuf/src/v36.2-e8871f8b83.clean/src/google/protobuf/arena.cc",
     b"google/protobuf/any.proto"),
]


@pytest.mark.parametrize(("label", "name", "compiled_in", "imported"), BUILD_LABELS)
def test_a_library_compiled_into_a_file_is_found_by_its_own_text_and_not_by_a_name_it_imports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], label: str, name: str, compiled_in: bytes, imported: bytes,
) -> None:
    runtime = _symbol_runtime(tmp_path, THIN_HEADER + b"\0" + compiled_in + b"\0")
    assert _swept(tmp_path, runtime, capsys) == (1, [_not_covered(label)])

    runtime = _symbol_runtime(tmp_path, THIN_HEADER + b"\0" + imported + b"\0")
    assert _swept(tmp_path, runtime, capsys) == (0, [])

    runtime = _symbol_runtime(tmp_path, THIN_HEADER + b"\0" + compiled_in + b"\0")
    cleared = _inventory(tmp_path / "cleared.json", LIBRARY, {**_static_entry(name), "static_in": [SYMBOL_FILE]})
    assert supply_chain.main(["native-cover", str(cleared), str(runtime)]) == 0
    other = _inventory(tmp_path / "other.json", LIBRARY, {**_static_entry(name.upper() + "-x"), "static_in": [SYMBOL_FILE]})
    assert supply_chain.main(["native-cover", str(other), str(runtime)]) == 1


# (label, a symbol that a copy defines, a symbol that no copy of the library has)
SYMBOL_LABELS = [
    ("zstd", "_ZSTD_versionNumber", "_ZSTDx"),
    ("lz4", "_LZ4_versionNumber", "_LZ4X_x"),
    ("lz4", "_LZ4F_createCompressionContext", "_LZ5F_x"),
    ("snappy", "__ZN6snappy10RawCompressEPKcmPcPm", "__ZN6snapp10x"),
    ("bzip2", "_BZ2_bzlibVersion", "_BZ3_x"),
    ("libxml2", "_xmlParserVersion", "_xmlparser"),
    ("uriparser", "_uriParseUriA", "_uriparse"),
    ("Apache ORC", "__ZN3orc12createReaderE", "__ZN3orx12createReaderE"),
    ("simdjson", "__ZN8simdjson8internal8dom_parse", "__ZN7simdjso8internal"),
    ("RapidJSON", "__ZN5arrow9rapidjson6WriterE", "__ZN5arrow4json6WriterE"),
    ("nlohmann-json", "__ZN8nlohmann16json_abi_v3_12_010basic_jsonE", "__ZN8nlohmann6detail4lexerE"),
    ("nlohmann-json", "__ZNK8nlohmann16json_abi_v3_11_36detail9exceptionE", "_nlohmann_json"),
    ("crc32c", "__ZN6crc32c6ExtendEjPKhm", "__ZN6crc32d6ExtendE"),
    ("crc32c", "_crc32c_extend", "_crc32c"),
    ("mimalloc", "_mi_malloc", "_mi_malloc_aligned"),
    ("azure-core-cpp", "__ZN5Azure4Core4Http7RequestE", "__ZN5Azure4Corx4Http"),
    ("azure-core-cpp", "__ZNK5Azure4Core7Context3GetE", "__ZN5arrow2fs15AzureFileSystem"),
    ("azure-identity-cpp", "__ZN5Azure8Identity26ClientSecretCredentialE", "__ZN5Azure8Identit"),
    ("azure-storage-common-cpp", "__ZN5Azure7Storage9_internal9XmlReaderE", "__ZN5Azure7Storag9_internal"),
    ("azure-storage-blobs-cpp", "__ZN5Azure7Storage5Blobs10BlobClientE", "__ZN5Azur7Storage5Blobs10BlobClientE"),
    ("azure-storage-files-datalake-cpp", "__ZN5Azure7Storage5Files8DataLake16ListPathsOptionsD1Ev", "__ZN5Azur7Storage5Files8DataLake"),
    ("aws-sdk-cpp", "__ZN3Aws2S36Model13GetObjectRequestE", "__ZN3Awx2S36Model"),
    ("aws-sdk-cpp", "__ZNK3Aws6Client10AWSClientE", "__ZN3Awx6Client"),
    ("aws-crt-cpp", "__ZN3Aws3Crt4Http14HttpConnectionE", "__ZN3Awx3Crt4Http"),
    ("aws-c-common", "_aws_byte_buf_init", "_aws_xbyte_buf_init"),
    ("aws-c-common", "_aws_hash_table_put", "_aws_hash_update"),
    ("aws-c-io", "_aws_tls_ctx_new", "_aws_tlsx"),
    ("aws-c-io", "_aws_event_loop_group_new", "_aws_event_x"),
    ("aws-c-http", "_aws_http_connection_close", "_aws_httpx_close"),
    ("aws-c-auth", "_aws_credentials_new", "_aws_credential_new"),
    ("aws-c-cal", "_aws_sha256_new", "_aws_sha257_new"),
    ("aws-c-compression", "_aws_huffman_encode", "_aws_huffmanx"),
    ("aws-c-event-stream", "_aws_event_stream_message_init", "_aws_event_streamx_init"),
    ("aws-c-mqtt", "_aws_mqtt_library_init", "_aws_mqtx_library_init"),
    ("aws-c-s3", "_aws_s3_library_init", "_aws_s4_library_init"),
    ("aws-c-sdkutils", "_aws_endpoints_ruleset_new", "_aws_endpoint_ruleset_new"),
    ("aws-checksums", "_aws_checksums_crc32", "_aws_checksum_crc32"),
    ("s2n-tls", "_s2n_init", "_s2nx"),
    ("Apache Thrift", "__ZN6apache6thrift9TExceptionE", "__ZN6apache5other9TException"),
    ("c-ares", "_ares_init_options", "__ares_init_options"),
    ("utf8proc", "_utf8proc_NFC", "_utf8proc"),
]


@pytest.mark.parametrize(("label", "defined", "other"), SYMBOL_LABELS)
def test_each_symbol_label_finds_a_defined_symbol_and_not_an_imported_or_other_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], label: str, defined: str, other: str,
) -> None:
    runtime = _symbol_runtime(tmp_path, _symbol_macho((defined, N_SECT_EXT)))
    assert _swept(tmp_path, runtime, capsys) == (1, [_not_covered(label)])

    runtime = _symbol_runtime(tmp_path, _symbol_macho((defined, N_UNDF_EXT), (other, N_SECT_EXT)))
    assert _swept(tmp_path, runtime, capsys) == (0, [])

    runtime = _symbol_runtime(tmp_path, _symbol_macho((defined, N_SECT_EXT)))
    cleared = _inventory(tmp_path / "cleared.json", LIBRARY, {**_static_entry(label), "static_in": [SYMBOL_FILE]})
    assert supply_chain.main(["native-cover", str(cleared), str(runtime)]) == 0
    other_name = _inventory(tmp_path / "other.json", LIBRARY, {**_static_entry(label.upper() + "-x"), "static_in": [SYMBOL_FILE]})
    assert supply_chain.main(["native-cover", str(other_name), str(runtime)]) == 1


# -- build paths: vcpkg ports, CMake _deps and Bazel external ----------------------------------

def _path_runtime(tmp_path: Path, *paths: bytes, relative: str = SYMBOL_FILE) -> Path:
    return _symbol_runtime(tmp_path, THIN_HEADER + b"\0" + b"\0".join(paths) + b"\0", relative)


def _named(field: str, value: object, relative: str = SYMBOL_FILE, name: str = "nanoarrow") -> dict:
    return {**_static_entry(name), "static_in": [relative], field: value}


def _path_cover(tmp_path: Path, runtime: Path, capsys: pytest.CaptureFixture[str], *entries: dict) -> tuple[int, list[str]]:
    inventory = _inventory(tmp_path / "list.json", LIBRARY, *entries)
    code = supply_chain.main(["native-cover", str(inventory), str(runtime)])
    return code, capsys.readouterr().err.splitlines()


BUILD_PATHS = [
    ("vcpkg_port", b"/work/vcpkg/buildtrees/nanoarrow/src/anoarrow-0-f0b9ca3a24.clean/src/x.c", "nanoarrow", "vcpkg port"),
    ("cmake_dep", b"/work/build/_deps/darts-clone-src/include/darts.h", "darts-clone", "CMake dependency"),
    ("bazel_external", b"bazel-out/darwin_arm64-opt/bin/external/com_google_re2x/re2/re2.cc", "com_google_re2x", "Bazel external repository"),
    ("bazel_external", b"external/nanoarrow/src/x.c", "nanoarrow", "Bazel external repository"),
]


@pytest.mark.parametrize(("field", "text", "name", "kind"), BUILD_PATHS)
def test_a_build_path_must_be_named_by_an_entry_of_that_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, text: bytes, name: str, kind: str,
) -> None:
    runtime = _path_runtime(tmp_path, text)

    assert _path_cover(tmp_path, runtime, capsys) == (1, [f"Build path not covered by any entry: {SYMBOL_FILE} ({kind} {name})"])
    assert _path_cover(tmp_path, runtime, capsys, _named(field, name)) == (0, [])


@pytest.mark.parametrize(("field", "text", "name", "kind"), BUILD_PATHS)
def test_a_build_path_is_not_named_by_another_field_another_value_or_another_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, text: bytes, name: str, kind: str,
) -> None:
    runtime = _path_runtime(tmp_path, text)
    _write_native(runtime, "venv/lib/other.so")
    failure = (1, [f"Build path not covered by any entry: {SYMBOL_FILE} ({kind} {name})"])
    others = [item for item in ("vcpkg_port", "cmake_dep", "bazel_external") if item != field]

    assert _path_cover(tmp_path, runtime, capsys, _named(field, name + "-other")) == failure
    assert _path_cover(tmp_path, runtime, capsys, _named(field, name, "venv/lib/other.so")) == failure
    for other in others:
        assert _path_cover(tmp_path, runtime, capsys, _named(other, name)) == failure
    assert _path_cover(tmp_path, runtime, capsys, {**_named(field, name), "static_in": []}) == failure


def test_each_build_path_is_named_once_per_file_in_sorted_order(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _path_runtime(
        tmp_path, b"vcpkg/buildtrees/zeta/src/a.c", b"vcpkg/buildtrees/zeta/src/b.c", b"vcpkg/buildtrees/alpha/src/a.c",
        b"/b/_deps/mid-src/x.h", b"/b/_deps/mid-src/y.h",
    )

    assert _path_cover(tmp_path, runtime, capsys, _named("vcpkg_port", "zeta")) == (1, [
        f"Build path not covered by any entry: {SYMBOL_FILE} (CMake dependency mid)",
        f"Build path not covered by any entry: {SYMBOL_FILE} (vcpkg port alpha)",
    ])


def test_an_entry_may_name_a_path_through_a_glob_in_static_in_and_one_entry_names_several(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = _path_runtime(tmp_path, b"vcpkg/buildtrees/alpha/src/a.c", b"/b/_deps/mid-src/x.h", b"external/zlib/z.c")
    entry = {**_static_entry("nanoarrow"), "static_in": ["venv/lib/*.so"], "vcpkg_port": "alpha", "cmake_dep": "mid", "bazel_external": "zlib"}

    assert _path_cover(tmp_path, runtime, capsys, entry) == (0, [])


@pytest.mark.parametrize("text", [
    b"buildtrees/nanoarrow/src/x.c", b"vcpkg/buildtrees/nanoarrow/include/x.h", b"vcpkg/buildtrees/nanoarrow/x.c",
    b"/b/_deps/darts-build/x.h", b"/b/deps/darts-src/x.h", b"/usr/my_external/zlib/z.c", b"/usr/lib/external-tools/zlib/z.c",
    b"external/zlib", b"external//z.c",
])
def test_a_text_that_is_not_a_build_path_is_not_one(tmp_path: Path, capsys: pytest.CaptureFixture[str], text: bytes) -> None:
    assert _path_cover(tmp_path, _path_runtime(tmp_path, text), capsys) == (0, [])


@pytest.mark.parametrize("field", ["vcpkg_port", "cmake_dep", "bazel_external"])
@pytest.mark.parametrize("value", [["nanoarrow"], 7, ""])
def test_a_build_path_field_must_be_a_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, value: object,
) -> None:
    runtime = _path_runtime(tmp_path, b"nothing")
    entry = _named(field, value)

    assert _path_cover(tmp_path, runtime, capsys, entry) == (1, [f"nanoarrow not determined (fixture): {field} must be a text"])


def test_a_build_path_in_a_file_that_is_not_a_mach_o_is_not_looked_at(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _path_runtime(tmp_path, b"nothing")
    (runtime / "venv/lib/notes.txt").write_bytes(b"vcpkg/buildtrees/zeta/src/a.c")

    assert _path_cover(tmp_path, runtime, capsys) == (0, [])


# -- the reviewed inventory: libraries compiled into pyarrow, grpcio, sentencepiece and others -----

SITE = "venv/lib/python3.12/site-packages/"
# (file under site-packages, name, version): the libraries found in each file, from the E4c2 tree (strings, build
# paths and `nm -m` of the defined symbols) and the pyarrow 26.0.1 source chain (vcpkg 61d7eaeb).
STATIC_COPIES = [
    *[("pyarrow/libarrow.2600.dylib", name, version) for name, version in [
        ("protobuf", "7.36.2"), ("abseil", "20260107.1"), ("google-cloud-cpp", "2.37.0"), ("opentelemetry-cpp", "1.29.0"),
        ("curl", "8.23.0"), ("nanoarrow", "0.9.0"), ("zstd", "1.5.7"), ("lz4", "1.10.0"), ("snappy", "1.2.2"),
        ("bzip2", "1.0.8"), ("libxml2", "2.15.4"), ("uriparser", "1.0.2"), ("Apache ORC", "2.2.2"), ("simdjson", "5.0.5"),
        ("RapidJSON", "2025-02-26"), ("nlohmann-json", "3.12.0"), ("crc32c", "1.1.2"), ("mimalloc", "3.4.1"),
        ("azure-core-cpp", "1.16.4"), ("azure-identity-cpp", "1.13.3"), ("azure-storage-common-cpp", "12.15.0"),
        ("azure-storage-blobs-cpp", "12.19.1"), ("azure-storage-files-datalake-cpp", "12.17.0"),
    ]],
    ("pyarrow/libarrow_compute.2600.dylib", "re2", "2025-11-05"),
    ("pyarrow/libarrow_compute.2600.dylib", "abseil", "20260107.1"),
    ("pyarrow/libarrow_compute.2600.dylib", "utf8proc", "2.12.0"),
    ("pyarrow/libarrow_flight.2600.dylib", "gRPC", "1.81.1"),
    ("pyarrow/libarrow_flight.2600.dylib", "protobuf", "7.36.2"),
    ("pyarrow/libarrow_flight.2600.dylib", "re2", "2025-11-05"),
    ("pyarrow/libarrow_flight.2600.dylib", "abseil", "20260107.1"),
    ("pyarrow/libarrow_flight.2600.dylib", "c-ares", "1.34.9"),
    ("pyarrow/libarrow_substrait.2600.dylib", "protobuf", "7.36.2"),
    ("pyarrow/libarrow_substrait.2600.dylib", "abseil", "20260107.1"),
    *[("pyarrow/libarrow_s3.2600.dylib", name, version) for name, version in [
        ("aws-sdk-cpp", "1.11.900"), ("aws-crt-cpp", "0.44.1"), ("aws-c-common", "1.0.3"), ("aws-c-io", "1.1.0"),
        ("aws-c-http", "1.1.1"), ("aws-c-auth", "1.0.1"), ("aws-c-cal", "1.0.0"), ("aws-c-compression", "1.0.0"),
        ("aws-c-event-stream", "1.0.0"), ("aws-c-mqtt", "1.1.2"), ("aws-c-s3", "1.3.1"), ("aws-c-sdkutils", "1.0.0"),
        ("aws-checksums", "1.0.1"), ("s2n-tls", "1.7.6"),
    ]],
    ("pyarrow/libparquet.2600.dylib", "Apache Thrift", "0.25.0"),
    ("pyarrow/libparquet.2600.dylib", "simdjson", "5.0.5"),
    ("grpc/_cython/cygrpc.cpython-312-darwin.so", "gRPC", "1.86.0"),
    ("grpc/_cython/cygrpc.cpython-312-darwin.so", "abseil", "20260526.0"),
    ("grpc/_cython/cygrpc.cpython-312-darwin.so", "c-ares", "1.34.9"),
    ("grpc/_cython/cygrpc.cpython-312-darwin.so", "re2", "2022-04-01"),
    ("grpc/_cython/cygrpc.cpython-312-darwin.so", "upb", "not determined"),
    ("sentencepiece/_sentencepiece.cpython-312-darwin.so", "abseil", "20260817.0"),
    ("sentencepiece/_sentencepiece.cpython-312-darwin.so", "protobuf", "7.36.2"),
    # found by the sweep outside the pyarrow, grpcio and sentencepiece lists
    ("fastar/fastar.cpython-312-darwin.so", "zstd", "1.5.7"),
    ("mlx/lib/libmlx.dylib", "nlohmann-json", "3.11.3"),
    ("mlx/lib/libjaccl.dylib", "nlohmann-json", "3.11.3"),
    ("torch/lib/libtorch_cpu.dylib", "nlohmann-json", "3.12.0"),
    ("torch/lib/libtorch_python.dylib", "nlohmann-json", "3.12.0"),
]
TCL = "python/cpython-3.12.16-macos-aarch64-none/lib/libtcl9.0.dylib"


def _reviewed() -> list[dict]:
    return json.loads((MAC / "native-libraries.json").read_text(encoding="utf-8"))["libraries"]


def test_the_reviewed_inventory_lists_each_library_compiled_into_the_files_of_the_e4c2_tree() -> None:
    found = {
        (item["static_in"][0].removeprefix(SITE), item["name"], item["version"])
        for item in _reviewed() if len(item.get("static_in", [])) == 1
    }

    assert set(STATIC_COPIES) <= found
    assert (TCL, "zlib", "1.4") in found
    assert len(STATIC_COPIES) == len(set(STATIC_COPIES)) == 61


def test_every_new_static_entry_names_its_ports_and_proofs() -> None:
    by_key = {(i["static_in"][0].removeprefix(SITE), i["name"], i["version"]): i for i in _reviewed() if len(i.get("static_in", [])) == 1}
    ports = {
        "protobuf": "protobuf", "abseil": "abseil", "google-cloud-cpp": "google-cloud-cpp", "opentelemetry-cpp": "opentelemetry-cpp",
        "curl": "curl", "nanoarrow": "nanoarrow", "re2": "re2", "utf8proc": "utf8proc", "gRPC": "grpc", "c-ares": "c-ares",
        "s2n-tls": "s2n", "Apache Thrift": "thrift", "Apache ORC": "orc", "RapidJSON": "rapidjson",
    }
    for (file, name, version) in STATIC_COPIES:
        entry = by_key[(file, name, version)]
        if file.startswith("pyarrow/") and name in ports:
            assert entry["vcpkg_port"] == ports[name], (file, name)
        if file.startswith("pyarrow/") and name.startswith(("aws-", "azure-")):
            assert entry["vcpkg_port"] == name, (file, name)
        if file.startswith("pyarrow/") and name == "mimalloc":
            assert "vcpkg_port" not in entry
        if file.startswith("sentencepiece/"):
            assert entry["cmake_dep"] == {"abseil": "abseil-cpp", "protobuf": "protobuf"}[name]
        if version == "not determined":
            assert entry["version_source"].startswith("Not determined") and "none" in entry["osv"]
        else:
            assert ("version_check" in entry) != ("version_pin" in entry), (file, name)
            if "version_pin" in entry:
                assert "presence_check" in entry and "bundled_check" in entry, (file, name)
        assert not any(field in entry for field in ("files", "bazel_external")), (file, name)


def test_the_flight_copy_of_c_ares_is_pinned_and_proved_by_its_defined_functions() -> None:
    (entry,) = [i for i in _reviewed() if i["name"] == "c-ares" and i["static_in"][0].endswith("libarrow_flight.2600.dylib")]

    assert entry["version"] == "1.34.9" and entry["vcpkg_port"] == "c-ares"
    assert entry["presence_check"]["file"] == entry["bundled_check"]["file"] == entry["static_in"][0]
    assert entry["presence_check"]["defined_symbol"] == "^_ares_init_options$" and "pattern" not in entry["presence_check"]
    assert "cares" in entry["bundled_check"]["must_not_link"]
    assert "ports/c-ares" in entry["version_pin"]["source"] and "61d7eaeb094a6acbc23d9c2e54de9208175fda47" in entry["version_pin"]["source"]


def test_the_pyarrow_pins_read_the_arrow_commit_from_the_binary_and_the_version_from_the_dist_info() -> None:
    pins = [i for i in _reviewed() if "version_pin" in i and i["shipped_by"] == "pyarrow"]

    assert len(pins) >= 20
    for entry in pins:
        checks = {check["file"].removeprefix(SITE): check for check in entry["version_pin"]["checks"]}
        assert checks["pyarrow-26.0.1.dist-info/METADATA"]["expected"] == "26.0.1", entry["name"]
        assert any(
            check["file"] == SITE + "pyarrow/libarrow.2600.dylib" and check["expected"] == "9e5d6978e9acf372cc989aaaf94e863fe8582c90"
            for check in entry["version_pin"]["checks"]
        ), entry["name"]
        assert "9e5d6978e9acf372cc989aaaf94e863fe8582c90" in entry["version_pin"]["source"], entry["name"]
        assert "61d7eaeb094a6acbc23d9c2e54de9208175fda47" in entry["version_pin"]["source"] or entry["name"] == "mimalloc"


def test_every_pin_that_reads_an_installed_projects_version_equals_the_pin_of_the_lock() -> None:
    lock = {}
    for line in (MAC / "requirements-lock.txt").read_text(encoding="utf-8").splitlines():
        pin = supply_chain._lock_pin(line.strip().removesuffix(" \\").rstrip())
        if pin:
            lock[supply_chain._package_name(pin[0])] = pin[1]
    version_files = {
        "torch/version.py": "torch", "grpc/_grpcio_metadata.py": "grpcio", "pyarrow/_generated_version.py": "pyarrow",
        "sentencepiece/_version.py": "sentencepiece",
    }
    seen = {}
    for entry in _reviewed():
        for check in entry.get("version_pin", {}).get("checks", []):
            relative = check["file"].removeprefix(SITE)
            dist = re.fullmatch(r"([^/]+)-[^/-]+\.dist-info/METADATA", relative)
            if dist:
                project = supply_chain._package_name(dist[1])
            elif relative in version_files and "__version__" in check["pattern"]:
                project = version_files[relative]
            else:
                continue
            assert lock[project] == check["expected"], (entry["name"], relative)
            seen[project] = check["expected"]

    assert seen == {
        "pyarrow": "26.0.1", "grpcio": "1.86.0", "opencv-python": "5.1.0.95", "torch": "2.16.0.dev20261130",
        "sentencepiece": "0.2.3", "mlx-metal": "0.32.5",
        "fastar": "0.12.0", "tokenizers": "0.23.3", "outlines-core": "0.2.14", "hf-xet": "1.8.2", "kernels": "0.19.1",
    }


def test_the_pyarrow_entry_names_the_code_vendored_in_arrow() -> None:
    (entry,) = [i for i in _reviewed() if i["name"] == "pyarrow" and i["version"] == "26.0.1"]

    assert {"double-conversion", "fast_float", "xxhash", "date", "pcg"} <= set(entry["vendored"])
    assert set(entry["vendored"]) >= {"musl", "portable-snippets", "safeint", "utfcpp", "whereami", "base64.cpp", "ProducerConsumerQueue.h"}
    assert entry["vendored"] == sorted(entry["vendored"], key=str.casefold)


def test_the_entries_for_upb_and_fastar_say_what_is_not_determined() -> None:
    by_name = {(i["name"], i["shipped_by"]): i for i in _reviewed() if i["name"] in {"upb", "zstd"} and i["version"] == "not determined"}

    assert "protobuf's C runtime" in by_name[("upb", "grpcio")]["version_source"] and "third_party/upb/upb" in by_name[("upb", "grpcio")]["version_source"]
    assert by_name[("upb", "grpcio")]["osv"]["none"].strip()
    assert "zstd-safe 8.2.0" in by_name[("zstd", "openai-harmony")]["version_source"]


def test_the_libxml2_entry_pins_the_version_number_that_arrow_prints_for_its_entity_depth() -> None:
    (entry,) = [i for i in _reviewed() if i["name"] == "libxml2"]

    assert entry["version"] == "2.15.4"
    assert [(c["pattern"], c["expected"]) for c in entry["version_pin"]["checks"][:1]] == [
        (r"\x00(21504)\x00Maximum entity nesting depth exceeded", "21504")
    ]


@pytest.mark.parametrize("pack", [_fat, _fat64])
@pytest.mark.parametrize("field", ["string_table", "nlist_array"])
def test_a_symbol_table_that_ends_inside_the_next_slice_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], pack, field: str,
) -> None:
    good = bytearray(_symbol_macho(("_ZSTD_versionNumber", N_SECT_EXT)))
    # LC_SYMTAB sits at 32; its fields are symoff 40, nsyms 44, stroff 48, strsize 52.
    if field == "string_table":
        struct.pack_into("<I", good, 52, struct.unpack_from("<I", good, 52)[0] + 40)
    else:
        struct.pack_into("<I", good, 44, 3)
    runtime = _symbol_runtime(tmp_path, pack(bytes(good), _symbol_macho(("_main", N_SECT_EXT))))

    assert _swept(tmp_path, runtime, capsys) == (
        1, [f"Cannot read the symbols of {SYMBOL_FILE}: symbol table runs past the end of the file"],
    )


def test_a_symbol_name_without_its_terminating_zero_fails_closed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = bytearray(_symbol_macho(("_ZSTD_versionNumber", N_SECT_EXT)))
    # The string table loses its last byte, the zero that ends the only name, and its size says so.
    struct.pack_into("<I", good, 52, struct.unpack_from("<I", good, 52)[0] - 1)
    runtime = _symbol_runtime(tmp_path, bytes(good[:-1]))

    assert _swept(tmp_path, runtime, capsys) == (
        1, [f"Cannot read the symbols of {SYMBOL_FILE}: symbol name outside the string table"],
    )


@pytest.mark.parametrize(("field", "text", "name", "kind"), BUILD_PATHS[:3])
def test_an_entry_that_only_lists_the_file_in_files_does_not_name_its_build_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str, text: bytes, name: str, kind: str,
) -> None:
    runtime = _path_runtime(tmp_path, text)
    entry = {**_static_entry("nanoarrow"), "static_in": [], "files": [SYMBOL_FILE], field: name}

    assert _path_cover(tmp_path, runtime, capsys, entry) == (1, [f"Build path not covered by any entry: {SYMBOL_FILE} ({kind} {name})"])


# -- presence_check by a defined symbol ---------------------------------------------------------

def _symbol_pinned(tmp_path: Path, *symbols: tuple[str, int], binary: bytes | None = None) -> Path:
    runtime = _pinned_runtime(tmp_path)
    (runtime / PIN_FILE).write_bytes((_symbol_macho(*symbols) if binary is None else binary) + PIN_BYTES)
    return runtime


def _by_symbol(**check: object) -> dict:
    return {**PINNED, "presence_check": {"file": PIN_FILE, **check}}


def test_a_presence_check_by_defined_symbol_passes_for_a_defined_symbol(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _symbol_pinned(tmp_path, ("_WebPGetDecoderVersion", N_SECT_EXT), ("_main", N_SECT_EXT))

    assert _cover(tmp_path, runtime, _by_symbol(defined_symbol="^_WebPGetDecoderVersion$"), capsys) == (0, [])


@pytest.mark.parametrize("kind", [0x00, N_UNDF_EXT, 0x10, 0x11])
def test_a_presence_check_by_defined_symbol_is_not_met_by_an_undefined_symbol_of_that_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: int,
) -> None:
    runtime = _symbol_pinned(tmp_path, ("_WebPGetDecoderVersion", kind), ("_main", N_SECT_EXT))

    assert _cover(tmp_path, runtime, _by_symbol(defined_symbol="_WebPGetDecoderVersion"), capsys) == (
        1, [f"{ID}: presence_check defined symbol not found in {PIN_FILE}"],
    )


def test_a_presence_check_by_defined_symbol_is_not_met_by_the_name_in_the_bytes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = _symbol_pinned(tmp_path, ("_main", N_SECT_EXT))
    (runtime / PIN_FILE).write_bytes(_symbol_macho(("_main", N_SECT_EXT)) + PIN_BYTES + b"\0_WebPGetDecoderVersion\0")

    assert _cover(tmp_path, runtime, _by_symbol(defined_symbol="_WebPGetDecoderVersion"), capsys) == (
        1, [f"{ID}: presence_check defined symbol not found in {PIN_FILE}"],
    )


def test_a_presence_check_by_defined_symbol_looks_in_every_slice_of_a_fat_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    fat = _fat(_symbol_macho(("_main", N_SECT_EXT)), _symbol_macho(("_WebPGetDecoderVersion", N_SECT_EXT)))
    runtime = _symbol_pinned(tmp_path, binary=fat)

    assert _cover(tmp_path, runtime, _by_symbol(defined_symbol="_WebPGetDecoderVersion"), capsys) == (0, [])


@pytest.mark.parametrize("check", [{"pattern": "WEBP", "defined_symbol": "_WebP"}, {}])
def test_a_presence_check_names_exactly_one_of_pattern_and_defined_symbol(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], check: dict,
) -> None:
    runtime = _symbol_pinned(tmp_path, ("_WebPGetDecoderVersion", N_SECT_EXT))

    code, lines = _cover(tmp_path, runtime, _by_symbol(**check), capsys)

    assert code == 1
    assert lines == [f"{ID}: presence_check needs exactly one of pattern and defined_symbol"]


def test_a_presence_check_by_defined_symbol_in_a_file_without_a_symbol_table_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = _pinned_runtime(tmp_path)

    assert _cover(tmp_path, runtime, _by_symbol(defined_symbol="_WebPGetDecoderVersion"), capsys) == (
        1, [f"{ID}: presence_check file {PIN_FILE} has no symbol table"],
    )


def test_a_presence_check_by_defined_symbol_in_a_file_with_an_unreadable_symbol_table_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    good = _symbol_macho(("_WebPGetDecoderVersion", N_SECT_EXT))
    runtime = _symbol_pinned(tmp_path, binary=good[:36] + struct.pack("<I", 4) + good[40:])

    code, lines = _cover(tmp_path, runtime, _by_symbol(defined_symbol="_WebPGetDecoderVersion"), capsys)

    assert code == 1
    assert len(lines) >= 1 and f"{ID}: presence_check cannot read the symbols of {PIN_FILE}: " in lines[0]


def test_a_presence_check_by_defined_symbol_needs_a_valid_pattern(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _symbol_pinned(tmp_path, ("_WebPGetDecoderVersion", N_SECT_EXT))

    code, lines = _cover(tmp_path, runtime, _by_symbol(defined_symbol="(["), capsys)

    assert code == 1
    assert len(lines) == 1 and lines[0].startswith(f"{ID}: presence_check pattern is invalid")


@pytest.mark.parametrize("value", ["", None, 7])
def test_a_presence_check_by_defined_symbol_needs_a_text(tmp_path: Path, capsys: pytest.CaptureFixture[str], value: object) -> None:
    runtime = _symbol_pinned(tmp_path, ("_WebPGetDecoderVersion", N_SECT_EXT))

    assert _cover(tmp_path, runtime, _by_symbol(defined_symbol=value), capsys) == (1, [f"{ID}: presence_check needs a pattern"])


# libraries whose presence is proved by a symbol that the file defines, by file: every other pinned entry proves it by a
# text of its own (a message, a version string, a build path).
SYMBOL_PRESENCE = {
    ("BoringSSL", "cygrpc.cpython-312-darwin.so"), ("snappy", "libarrow.2600.dylib"), ("libxml2", "libarrow.2600.dylib"),
    ("uriparser", "libarrow.2600.dylib"), ("simdjson", "libarrow.2600.dylib"), ("RapidJSON", "libarrow.2600.dylib"),
    ("nlohmann-json", "libarrow.2600.dylib"), ("crc32c", "libarrow.2600.dylib"), ("azure-storage-common-cpp", "libarrow.2600.dylib"),
    ("c-ares", "libarrow_flight.2600.dylib"), ("aws-c-compression", "libarrow_s3.2600.dylib"),
    ("aws-checksums", "libarrow_s3.2600.dylib"), ("Apache Thrift", "libparquet.2600.dylib"), ("simdjson", "libparquet.2600.dylib"),
    ("nlohmann-json", "libmlx.dylib"), ("nlohmann-json", "libjaccl.dylib"), ("nlohmann-json", "libtorch_cpu.dylib"),
    ("nlohmann-json", "libtorch_python.dylib"),
    ("zstd", "fastar.cpython-312-darwin.so"), ("Oniguruma", "tokenizers.abi3.so"), ("AWS-LC", "_rust.abi3.so"),
}


def test_the_presence_of_a_library_known_by_its_symbols_is_proved_by_a_defined_symbol() -> None:
    by_symbol, by_text = set(), set()
    for entry in _reviewed():
        check = entry.get("presence_check")
        if check is None:
            continue
        assert ("pattern" in check) != ("defined_symbol" in check), entry["name"]
        (by_symbol if "defined_symbol" in check else by_text).add((entry["name"], check["file"].rsplit("/", 1)[-1]))

    assert by_symbol == SYMBOL_PRESENCE
    assert by_text.isdisjoint(SYMBOL_PRESENCE)
    assert {name for name, _file in by_text} >= {"mimalloc", "azure-core-cpp", "azure-storage-files-datalake-cpp", "libwebp"}


# -- Rust crates: cargo registry paths ----------------------------------------------------------

INDEX = b"/home/ci/.cargo/registry/src/index.crates.io-1949cf8c6b5b557f/"
RUST_A = "venv/lib/python3.12/site-packages/alpha/_alpha.abi3.so"
RUST_B = "venv/lib/python3.12/site-packages/beta/_beta.abi3.so"


def _rust_runtime(tmp_path: Path, files: dict[str, bytes]) -> Path:
    runtime = tmp_path / "runtime"
    runtime.mkdir(exist_ok=True)
    for relative, content in files.items():
        _write_native(runtime, relative, content)
    return runtime


def test_the_crates_are_read_from_the_cargo_registry_paths_of_every_mach_o(tmp_path: Path) -> None:
    runtime = _rust_runtime(tmp_path, {RUST_A: b"\0".join([
        INDEX + b"serde-1.0.200/src/lib.rs",
        b"registry/src/github.com-1ecc6299db9ec823/base64-0.22.1/src/engine.rs",
        INDEX + b"aws-lc-rs-1.18.1/src/aead.rs",
        INDEX + b"lz4_flex-0.13.0/src/block/mod.rs",
        INDEX + b"x86-64-2.0.0/lib.rs",
    ])})

    assert supply_chain.collect_crates(runtime) == [
        (RUST_A, "aws-lc-rs", "1.18.1"),
        (RUST_A, "base64", "0.22.1"),
        (RUST_A, "lz4_flex", "0.13.0"),
        (RUST_A, "serde", "1.0.200"),
        (RUST_A, "x86-64", "2.0.0"),
    ]


def test_a_path_component_that_is_not_a_crate_directory_is_ignored(tmp_path: Path) -> None:
    runtime = _rust_runtime(tmp_path, {RUST_A: b"\0".join([
        INDEX + b"serde-1.0.200/src/lib.rs",
        INDEX + b"foo-1.2/lib.rs",
        INDEX + b"foo-latest/lib.rs",
        INDEX + b"foo-01.2.3/lib.rs",
        INDEX + b"foo-1.2.3.4/lib.rs",
        INDEX + b"foo/lib.rs",
        INDEX + b"-1.2.3/lib.rs",
        b"registry/cache/index.crates.io-1949cf8c6b5b557f/bar-1.0.0.crate",
        b"registry/src/bar-1.0.0/lib.rs",
        b"/other/baz-1.0.0/lib.rs",
    ])})

    assert supply_chain.collect_crates(runtime) == [(RUST_A, "serde", "1.0.200")]


def test_a_crate_is_listed_once_per_file_and_once_for_each_file_that_holds_it(tmp_path: Path) -> None:
    runtime = _rust_runtime(tmp_path, {
        RUST_B: INDEX + b"serde-1.0.200/src/a.rs\0" + INDEX + b"serde-1.0.200/src/b.rs\0" + INDEX + b"serde-1.0.201/src/a.rs",
        RUST_A: INDEX + b"serde-1.0.200/src/a.rs",
    })

    assert supply_chain.collect_crates(runtime) == [
        (RUST_A, "serde", "1.0.200"),
        (RUST_B, "serde", "1.0.200"),
        (RUST_B, "serde", "1.0.201"),
    ]


def test_a_version_with_pre_release_or_build_metadata_is_kept_whole(tmp_path: Path) -> None:
    runtime = _rust_runtime(tmp_path, {RUST_A: b"\0".join([
        INDEX + b"zstd-sys-2.0.16+zstd.1.5.7/zstd/lib.c",
        INDEX + b"rustls-0.24.0-alpha.1/src/lib.rs",
        INDEX + b"odd-1.0.0-rc.1+build.5/src/lib.rs",
    ])})

    assert supply_chain.collect_crates(runtime) == [
        (RUST_A, "odd", "1.0.0-rc.1+build.5"),
        (RUST_A, "rustls", "0.24.0-alpha.1"),
        (RUST_A, "zstd-sys", "2.0.16+zstd.1.5.7"),
    ]


def test_a_file_that_is_not_a_mach_o_gives_no_crate(tmp_path: Path) -> None:
    runtime = _rust_runtime(tmp_path, {RUST_A: INDEX + b"serde-1.0.200/src/lib.rs"})
    text = runtime / "venv/notes.txt"
    text.write_bytes(INDEX + b"serde-1.0.200/src/lib.rs")

    assert supply_chain.collect_crates(runtime) == [(RUST_A, "serde", "1.0.200")]


# -- osv forms: a GIT commit without a tag, and a crates.io package for a native library ---------

ONIG_REPO = "https://github.com/kkos/oniguruma"
ONIG_COMMIT = "94877ac5901c30cc7022f4f464da393b04cd3375"
ONIG_FILE = "venv/lib/python3.12/site-packages/tokenizers/tokenizers.abi3.so"
ONIG_PURL = (
    f"pkg:generic/Oniguruma@{ONIG_COMMIT}?file_name=venv%2Flib%2Fpython3.12%2Fsite-packages%2Ftokenizers%2Ftokenizers.abi3.so"
    "&vcs_url=https%3A%2F%2Fgithub.com%2Fkkos%2Foniguruma"
)
BY_COMMIT = {
    "name": "Oniguruma", "version": ONIG_COMMIT, "version_source": "fixture note", "shipped_by": "tokenizers",
    "static_in": [ONIG_FILE],
    "osv": {"ecosystem": "GIT", "repo": ONIG_REPO, "commit": ONIG_COMMIT, "marker_tag": "v6.9.2", "marker_id": "CVE-2019-13224"},
}
ONIG_MARKER = ("query", {"package": {"name": ONIG_REPO, "ecosystem": "GIT"}, "version": "v6.9.2"}, {"vulns": [{"id": "CVE-2019-13224"}]})
ONIG_COMMIT_QUERY = ("query", {"commit": ONIG_COMMIT})


def _scan(tmp_path: Path, opener, *entries: dict, extra: list[str] | None = None) -> tuple[int, dict | None]:
    inventory = _inventory(tmp_path / "list.json", *entries)
    output = tmp_path / "results.json"
    code = supply_chain.main(["native-scan", str(inventory), str(output), *(extra or [])], opener=opener)
    return code, json.loads(output.read_text(encoding="utf-8")) if output.exists() else None


def test_a_git_entry_with_a_commit_and_no_tag_is_queried_by_the_commit_only(tmp_path: Path) -> None:
    opener = FixtureOSV([
        ONIG_MARKER,
        (*ONIG_COMMIT_QUERY, {"vulns": [{"id": "OSV-EXAMPLE-9"}]}),
        ("vulns/OSV-EXAMPLE-9", None, {"id": "OSV-EXAMPLE-9"}),
    ])

    code, report = _scan(tmp_path, opener, BY_COMMIT)

    assert code == 0
    opener.assert_complete()
    package, = report["results"][0]["packages"]
    assert package["package"] == {"name": "Oniguruma", "version": ONIG_COMMIT, "ecosystem": "GIT", "purl": ONIG_PURL}
    assert [(item["id"], item["found_by"]) for item in package["vulnerabilities"]] == [("OSV-EXAMPLE-9", ["commit"])]


def test_a_commit_that_has_no_record_gives_no_finding(tmp_path: Path) -> None:
    opener = FixtureOSV([ONIG_MARKER, (*ONIG_COMMIT_QUERY, {})])

    code, report = _scan(tmp_path, opener, BY_COMMIT)

    assert code == 0
    opener.assert_complete()
    assert report["results"] == []


@pytest.mark.parametrize("marker_response", [{}, {"vulns": [{"id": "CVE-2019-0000"}]}], ids=["no-record", "other-record"])
def test_a_commit_entry_fails_when_the_marker_is_not_returned(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], marker_response: dict,
) -> None:
    opener = FixtureOSV([(*ONIG_MARKER[:2], marker_response)])

    code, report = _scan(tmp_path, opener, BY_COMMIT)

    assert (code, report) == (1, None)
    assert "OSV marker v6.9.2 did not return CVE-2019-13224" in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["marker_tag", "marker_id"])
def test_a_commit_entry_without_its_marker_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str], missing: str) -> None:
    osv = {key: value for key, value in BY_COMMIT["osv"].items() if key != missing}

    code, report = _scan(tmp_path, FixtureOSV([]), {**BY_COMMIT, "osv": osv})

    assert (code, report) == (1, None)
    assert f"Oniguruma {ONIG_COMMIT} (tokenizers): " in capsys.readouterr().err


@pytest.mark.parametrize(
    "osv_change",
    [{"commit": "0123456789abcdef"}, {"commit": ONIG_COMMIT.upper()}, {"tag": "v6.9.10"}, {"unconfirmed": "not checked"}],
    ids=["short", "uppercase", "tag-and-commit", "unconfirmed"],
)
def test_a_commit_entry_with_a_bad_commit_or_a_tag_or_unconfirmed_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], osv_change: dict,
) -> None:
    code, report = _scan(tmp_path, FixtureOSV([]), {**BY_COMMIT, "osv": {**BY_COMMIT["osv"], **osv_change}})

    assert (code, report) == (1, None)
    assert capsys.readouterr().err.startswith(f"Oniguruma {ONIG_COMMIT} (tokenizers): ")


@pytest.mark.parametrize("error", [URLError("unavailable"), TimeoutError("timed out")], ids=["url-error", "timeout"])
def test_a_commit_entry_fails_when_osv_is_unavailable(tmp_path: Path, capsys: pytest.CaptureFixture[str], error: OSError) -> None:
    def opener(request: Request, *, timeout: float) -> io.BytesIO:
        raise error

    code, report = _scan(tmp_path, opener, BY_COMMIT)

    assert (code, report) == (1, None)
    assert f"Oniguruma {ONIG_COMMIT} (tokenizers): {error}" in capsys.readouterr().err


AWSLC_FILE = "venv/lib/python3.12/site-packages/hf_xet/hf_xet.abi3.so"
AWSLC_PURL = "pkg:generic/AWS-LC@5.7.0?file_name=venv%2Flib%2Fpython3.12%2Fsite-packages%2Fhf_xet%2Fhf_xet.abi3.so"
BY_CRATE = {
    "name": "AWS-LC", "version": "5.7.0", "version_source": "fixture note", "shipped_by": "hf-xet",
    "static_in": [AWSLC_FILE],
    "osv": {"ecosystem": "crates.io", "name": "aws-lc-sys", "version": "0.45.0", "marker_version": "0.20.0", "marker_id": "RUSTSEC-2026-0045"},
}
CRATE_PACKAGE = {"name": "aws-lc-sys", "ecosystem": "crates.io"}
CRATE_MARKER = ("query", {"package": CRATE_PACKAGE, "version": "0.20.0"}, {"vulns": [{"id": "RUSTSEC-2026-0045"}]})
CRATE_QUERY = ("query", {"package": CRATE_PACKAGE, "version": "0.45.0"})


def test_a_crates_io_entry_queries_the_package_version_and_reports_under_the_native_purl(tmp_path: Path) -> None:
    opener = FixtureOSV([
        (*CRATE_QUERY, {"vulns": [{"id": "RUSTSEC-2026-0100"}]}),
        CRATE_MARKER,
        ("vulns/RUSTSEC-2026-0100", None, {"id": "RUSTSEC-2026-0100"}),
    ])

    code, report = _scan(tmp_path, opener, BY_CRATE)

    assert code == 0
    opener.assert_complete()
    package, = report["results"][0]["packages"]
    assert package["package"] == {"name": "AWS-LC", "version": "5.7.0", "ecosystem": "crates.io", "purl": AWSLC_PURL}
    assert [(item["id"], item["found_by"]) for item in package["vulnerabilities"]] == [("RUSTSEC-2026-0100", ["version"])]


def test_a_crates_io_entry_with_no_record_for_its_version_gives_no_finding(tmp_path: Path) -> None:
    opener = FixtureOSV([(*CRATE_QUERY, {}), CRATE_MARKER])

    code, report = _scan(tmp_path, opener, BY_CRATE)

    assert code == 0
    opener.assert_complete()
    assert report["results"] == []


@pytest.mark.parametrize("marker_response", [{}, {"vulns": [{"id": "RUSTSEC-2026-0001"}]}], ids=["no-record", "other-record"])
def test_a_crates_io_entry_fails_when_the_marker_is_not_returned(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], marker_response: dict,
) -> None:
    opener = FixtureOSV([(*CRATE_QUERY, {}), (*CRATE_MARKER[:2], marker_response)])

    code, report = _scan(tmp_path, opener, BY_CRATE)

    assert (code, report) == (1, None)
    assert "OSV marker 0.20.0 did not return RUSTSEC-2026-0045" in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["name", "version", "marker_version", "marker_id"])
def test_a_crates_io_entry_without_a_field_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str], missing: str) -> None:
    osv = {key: value for key, value in BY_CRATE["osv"].items() if key != missing}

    code, report = _scan(tmp_path, FixtureOSV([]), {**BY_CRATE, "osv": osv})

    assert (code, report) == (1, None)
    assert "AWS-LC 5.7.0 (hf-xet): " in capsys.readouterr().err


@pytest.mark.parametrize("error", [URLError("unavailable"), TimeoutError("timed out")], ids=["url-error", "timeout"])
def test_a_crates_io_entry_fails_when_osv_is_unavailable(tmp_path: Path, capsys: pytest.CaptureFixture[str], error: OSError) -> None:
    def opener(request: Request, *, timeout: float) -> io.BytesIO:
        raise error

    code, report = _scan(tmp_path, opener, BY_CRATE)

    assert (code, report) == (1, None)
    assert f"AWS-LC 5.7.0 (hf-xet): {error}" in capsys.readouterr().err


# -- native-scan --runtime: the Rust crates, one OSV query per crate version ----------------------

REGISTRY = b"/work/.cargo/registry/src/index.crates.io-1949cf8c6b5b557f/"
CRATE_A = "venv/lib/python3.12/site-packages/alpha/_alpha.abi3.so"
CRATE_B = "venv/lib/python3.12/site-packages/beta/_beta.abi3.so"
CRATE_A_Q = "venv%2Flib%2Fpython3.12%2Fsite-packages%2Falpha%2F_alpha.abi3.so"
CRATE_B_Q = "venv%2Flib%2Fpython3.12%2Fsite-packages%2Fbeta%2F_beta.abi3.so"


def _query_of(crate: str, version: str) -> dict:
    return {"package": {"ecosystem": "crates.io", "name": crate}, "version": version}


def _crate_tree(tmp_path: Path) -> Path:
    runtime = tmp_path / "runtime"
    _write_native(runtime, CRATE_A, REGISTRY + b"serde-1.0.200/a.rs\0" + REGISTRY + b"serde-1.0.201/a.rs\0" + REGISTRY + b"tiny-2.0.0/a.rs")
    _write_native(runtime, CRATE_B, REGISTRY + b"serde-1.0.200/a.rs")
    return runtime


def _crate_scan(tmp_path: Path, opener, *, extra_entries: tuple = ()) -> tuple[int, dict | None]:
    return _scan(tmp_path, opener, *extra_entries, extra=["--runtime", str(_crate_tree(tmp_path))])


def test_native_scan_queries_every_crate_version_once_and_reports_each_copy_under_its_own_purl(tmp_path: Path) -> None:
    opener = FixtureOSV([
        ("querybatch", {"queries": [_query_of("serde", "1.0.200"), _query_of("serde", "1.0.201"), _query_of("tiny", "2.0.0")]},
         {"results": [{"vulns": [{"id": "RUSTSEC-1", "modified": "x"}, {"id": "RUSTSEC-2"}]}, {}, {"vulns": [{"id": "RUSTSEC-2"}]}]}),
        ("vulns/RUSTSEC-1", None, {"id": "RUSTSEC-1"}),
        ("vulns/RUSTSEC-2", None, {"id": "RUSTSEC-2"}),
    ])

    code, report = _crate_scan(tmp_path, opener)

    assert code == 0
    opener.assert_complete()
    packages = report["results"][0]["packages"]
    assert [item["package"] for item in packages] == [
        {"name": "serde", "version": "1.0.200", "ecosystem": "crates.io", "purl": f"pkg:cargo/serde@1.0.200?file_name={CRATE_A_Q}"},
        {"name": "tiny", "version": "2.0.0", "ecosystem": "crates.io", "purl": f"pkg:cargo/tiny@2.0.0?file_name={CRATE_A_Q}"},
        {"name": "serde", "version": "1.0.200", "ecosystem": "crates.io", "purl": f"pkg:cargo/serde@1.0.200?file_name={CRATE_B_Q}"},
    ]
    assert [[(r["id"], r["found_by"]) for r in item["vulnerabilities"]] for item in packages] == [
        [("RUSTSEC-1", ["version"]), ("RUSTSEC-2", ["version"])], [("RUSTSEC-2", ["version"])],
        [("RUSTSEC-1", ["version"]), ("RUSTSEC-2", ["version"])],
    ]
    assert [item["groups"] for item in packages][1] == [{"ids": ["RUSTSEC-2"], "max_severity": None}]


def test_native_scan_with_crates_that_have_no_record_reports_nothing(tmp_path: Path) -> None:
    opener = FixtureOSV([("querybatch", {"queries": [_query_of("serde", "1.0.200"), _query_of("serde", "1.0.201"), _query_of("tiny", "2.0.0")]},
                          {"results": [{}, {}, {}]})])

    code, report = _crate_scan(tmp_path, opener)

    assert code == 0
    opener.assert_complete()
    assert report["results"] == []


def test_native_scan_adds_the_crates_to_the_findings_of_the_entries(tmp_path: Path) -> None:
    opener = FixtureOSV([
        ONIG_MARKER, (*ONIG_COMMIT_QUERY, {"vulns": [{"id": "OSV-EXAMPLE-9"}]}), ("vulns/OSV-EXAMPLE-9", None, {"id": "OSV-EXAMPLE-9"}),
        ("querybatch", {"queries": [_query_of("serde", "1.0.200"), _query_of("serde", "1.0.201"), _query_of("tiny", "2.0.0")]},
         {"results": [{}, {"vulns": [{"id": "RUSTSEC-1"}]}, {}]}),
        ("vulns/RUSTSEC-1", None, {"id": "RUSTSEC-1"}),
    ])

    code, report = _crate_scan(tmp_path, opener, extra_entries=(BY_COMMIT,))

    assert code == 0
    opener.assert_complete()
    assert [item["package"]["name"] for item in report["results"][0]["packages"]] == ["Oniguruma", "serde"]


def test_native_scan_without_crates_in_the_tree_sends_no_crate_query(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    _write_native(runtime, CRATE_A, b"no registry path")

    code, report = _scan(tmp_path, FixtureOSV([]), extra=["--runtime", str(runtime)])

    assert (code, report["results"]) == (0, [])


def test_native_scan_sends_the_crate_queries_in_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supply_chain, "OSV_BATCH_SIZE", 2)
    opener = FixtureOSV([
        ("querybatch", {"queries": [_query_of("serde", "1.0.200"), _query_of("serde", "1.0.201")]}, {"results": [{}, {}]}),
        ("querybatch", {"queries": [_query_of("tiny", "2.0.0")]}, {"results": [{"vulns": [{"id": "RUSTSEC-3"}]}]}),
        ("vulns/RUSTSEC-3", None, {"id": "RUSTSEC-3"}),
    ])

    code, report = _crate_scan(tmp_path, opener)

    assert code == 0
    opener.assert_complete()
    assert [item["package"]["name"] for item in report["results"][0]["packages"]] == ["tiny"]


CRATE_BATCH = ("querybatch", {"queries": [_query_of("serde", "1.0.200"), _query_of("serde", "1.0.201"), _query_of("tiny", "2.0.0")]})


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ({"results": [{}, {}]}, "expected one OSV result for each crate query"),
        ({}, "expected one OSV result for each crate query"),
        ({"results": [{}, {"vulns": [], "next_page_token": "more"}, {}]}, "OSV returned a partial result for serde 1.0.201"),
        ({"results": [{}, {"vulns": {}}, {}]}, "expected an OSV vulnerability list"),
        ({"results": [{}, [], {}]}, "expected one OSV result for each crate query"),
    ],
    ids=["too-few", "no-results", "partial", "vulns-object", "result-array"],
)
def test_native_scan_fails_on_an_unusable_crate_response(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], response: dict, error: str,
) -> None:
    code, report = _crate_scan(tmp_path, FixtureOSV([(*CRATE_BATCH, response)]))

    assert (code, report) == (1, None)
    assert f"Rust crates: {error}" in capsys.readouterr().err


@pytest.mark.parametrize("error", [URLError("unavailable"), TimeoutError("timed out"),
                                   HTTPError("https://api.osv.dev/v1/querybatch", 503, "Service Unavailable", {}, None)])
def test_native_scan_fails_when_osv_does_not_answer_the_crate_queries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], error: OSError,
) -> None:
    def opener(request: Request, *, timeout: float) -> io.BytesIO:
        raise error

    code, report = _crate_scan(tmp_path, opener)

    assert (code, report) == (1, None)
    assert f"Rust crates: {error}" in capsys.readouterr().err


def test_native_scan_fails_when_a_crate_record_is_the_wrong_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    opener = FixtureOSV([(*CRATE_BATCH, {"results": [{"vulns": [{"id": "RUSTSEC-1"}]}, {}, {}]}),
                         ("vulns/RUSTSEC-1", None, {"id": "RUSTSEC-9"})])

    code, report = _crate_scan(tmp_path, opener)

    assert (code, report) == (1, None)
    assert "Rust crates: OSV returned the wrong record for RUSTSEC-1" in capsys.readouterr().err


def test_native_scan_fails_for_a_runtime_folder_that_does_not_exist(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, report = _scan(tmp_path, FixtureOSV([]), extra=["--runtime", str(tmp_path / "missing")])

    assert (code, report) == (1, None)
    assert "Rust crates: Expected a runtime directory" in capsys.readouterr().err


def test_a_vex_statement_for_one_copy_of_a_crate_does_not_cover_the_finding_of_the_other(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    opener = FixtureOSV([
        ("querybatch", {"queries": [_query_of("serde", "1.0.200"), _query_of("serde", "1.0.201"), _query_of("tiny", "2.0.0")]},
         {"results": [{"vulns": [{"id": "RUSTSEC-1"}]}, {}, {}]}),
        ("vulns/RUSTSEC-1", None, {"id": "RUSTSEC-1", "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}]}),
    ])
    code, report = _crate_scan(tmp_path, opener)
    assert code == 0
    product = "pkg:oci/mac-runtime-arm64@sha256:" + "ab" * 32 + "?repository_url=ghcr.io/fadenstack/mac-runtime-arm64"
    vex = tmp_path / "vex"
    vex.mkdir()
    statement = {
        "vulnerability": {"name": "RUSTSEC-1"}, "status": "not_affected", "justification": "vulnerable_code_not_present",
        "products": [{"@id": product, "subcomponents": [{"@id": f"pkg:cargo/serde@1.0.200?file_name={CRATE_A_Q}"}]}],
    }
    (vex / "openvex.json").write_text(json.dumps({"statements": [statement]}), encoding="utf-8")
    digests = tmp_path / "digests.json"
    digests.write_text(json.dumps({"manifest_digest": "sha256:" + "ab" * 32}), encoding="utf-8")
    capsys.readouterr()

    assert supply_chain.main(["gate", str(tmp_path / "results.json"), "--vex", str(vex), "--digests", str(digests)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        "RUSTSEC-1 Critical serde 1.0.200 covered (native-scan)",
        "RUSTSEC-1 Critical serde 1.0.200 not covered (native-scan)",
    ]


# -- native-cover: the crate rules and the labels of the libraries that crates bundle -------------

# (the crate, the library it compiles in): the pairs of the brief; the library name is the inventory name.
BUNDLING = [
    ("zstd-sys", "zstd"), ("zstd-safe", "zstd"), ("zstd", "zstd"), ("onig", "Oniguruma"), ("onig_sys", "Oniguruma"),
    ("aws-lc-rs", "AWS-LC"), ("aws-lc-sys", "AWS-LC"), ("esaxx-rs", "esaxx"), ("openssl-sys", "OpenSSL"),
    ("openssl-src", "OpenSSL"), ("libz-sys", "zlib"), ("bzip2-sys", "bzip2"), ("lzma-sys", "xz"),
    ("libsqlite3-sys", "SQLite"), ("lz4-sys", "lz4"), ("libmimalloc-sys", "mimalloc"),
    ("tikv-jemalloc-sys", "jemalloc"), ("jemalloc-sys", "jemalloc"), ("libgit2-sys", "libgit2"), ("curl-sys", "curl"),
]
OTHER_RUST = "venv/lib/python3.12/site-packages/other/_other.abi3.so"


def _bundled_message(library: str, crate: str, version: str = "1.2.3", file: str = SYMBOL_FILE) -> str:
    return f"Bundled library not covered by any static_in: {file} ({library}: {crate} {version})"


def _crate_cover(tmp_path: Path, crate: str, capsys: pytest.CaptureFixture[str], *entries: dict) -> tuple[int, list[str]]:
    runtime = _symbol_runtime(tmp_path, THIN_HEADER + b"\0" + REGISTRY + crate.encode() + b"-1.2.3/src/lib.rs\0")
    _write_native(runtime, OTHER_RUST)
    inventory = _inventory(tmp_path / "list.json", LIBRARY, *entries)
    code = supply_chain.main(["native-cover", str(inventory), str(runtime)])
    # A crate directory name can also be a version text of the sweep (zstd-1.2.3); this test reads the bundling lines.
    return code, [line for line in capsys.readouterr().err.splitlines() if line.startswith("Bundled library")]


@pytest.mark.parametrize(("crate", "library"), BUNDLING)
def test_a_crate_that_bundles_a_library_needs_an_entry_of_that_library_for_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], crate: str, library: str,
) -> None:
    entry = {**_static_entry(library), "static_in": [SYMBOL_FILE]}

    assert _crate_cover(tmp_path, crate, capsys) == (1, [_bundled_message(library, crate)])
    assert _crate_cover(tmp_path, crate, capsys, entry) == (0, [])


@pytest.mark.parametrize(("crate", "library"), BUNDLING[:3] + BUNDLING[8:9])
def test_the_entry_must_name_the_library_and_have_the_file_in_its_static_in(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], crate: str, library: str,
) -> None:
    expected = (1, [_bundled_message(library, crate)])
    other_file = {**_static_entry(library), "static_in": [OTHER_RUST]}
    other_name = {**_static_entry("ring"), "static_in": [SYMBOL_FILE]}
    files_only = {**_static_entry(library), "static_in": [], "files": [SYMBOL_FILE]}

    assert _crate_cover(tmp_path, crate, capsys, other_file) == expected
    assert _crate_cover(tmp_path, crate, capsys, other_name) == expected
    assert _crate_cover(tmp_path, crate, capsys, files_only) == expected


def test_a_crate_that_bundles_nothing_needs_no_entry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for crate in ("serde", "ring", "blake3", "zstd-compat", "libz"):
        assert _crate_cover(tmp_path, crate, capsys) == (0, []), crate


def test_one_library_with_two_crates_in_a_file_is_named_once_with_both_crates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = _symbol_runtime(
        tmp_path, THIN_HEADER + b"\0" + REGISTRY + b"zstd-safe-7.2.4/a.rs\0" + REGISTRY + b"zstd-sys-2.0.16+zstd.1.5.7/b.c\0",
    )

    assert _swept(tmp_path, runtime, capsys) == (1, [
        f"Bundled library not covered by any static_in: {SYMBOL_FILE} (zstd: zstd-safe 7.2.4, zstd-sys 2.0.16+zstd.1.5.7)",
    ])


RUSTC = "ded5c06cf21d2b93bffd5d884aa6e96934ee4234"


def _rustc_cover(tmp_path: Path, capsys: pytest.CaptureFixture[str], table: object) -> tuple[int, list[str]]:
    runtime = _symbol_runtime(tmp_path, THIN_HEADER + b"\0/rustc/" + RUSTC.encode() + b"/library/core/src/fmt/mod.rs\0")
    path = tmp_path / "list.json"
    path.write_text(json.dumps({"libraries": [LIBRARY], **({} if table is None else {"rust_toolchains": table})}), encoding="utf-8")
    code = supply_chain.main(["native-cover", str(path), str(runtime)])
    return code, capsys.readouterr().err.splitlines()


def test_a_rustc_commit_that_the_toolchain_table_does_not_know_fails_and_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    message = [f"Unknown rustc commit {RUSTC} in {SYMBOL_FILE}: add it to rust_toolchains"]

    assert _rustc_cover(tmp_path, capsys, None) == (1, message)
    assert _rustc_cover(tmp_path, capsys, {"0" * 40: "1.0.0"}) == (1, message)
    assert _rustc_cover(tmp_path, capsys, {RUSTC: "1.92.0"}) == (0, [])


@pytest.mark.parametrize("table", [["x"], {"short": "1.92.0"}, {RUSTC: ""}, {RUSTC: 92}, {RUSTC.upper(): "1.92.0"}])
def test_a_malformed_toolchain_table_fails_native_cover(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], table: object,
) -> None:
    code, lines = _rustc_cover(tmp_path, capsys, table)

    assert code == 1
    assert lines == ["rust_toolchains must map 40-character rustc commits to versions"]


# (label, text of a compiled-in copy, text that is not one)
NEW_BYTE_LABELS = [
    ("AWS-LC", b"aws_lc_0_45_0_OPENSSL_free", b"aws_lc_rs aws_lc_0_45_OPENSSL_free aws_lc_0_45_0_"),
    ("AWS-LC", b"aws_lc_12_5_103_X509_free", b"aws-lc-sys 0.45.0"),
    ("Oniguruma", b"too big number for repeat range", b"too big number for repeat count"),
]
NEW_SYMBOL_LABELS = [
    # No letter after the prefix, so that the byte label of the same library does not find the name.
    ("AWS-LC", "_aws_lc_0_45_0__2", "_aws_lc_x_45_0__2"),
    ("AWS-LC", "_aws_lc_12_5_103_9", "__aws_lc_12_5_103_9"),
    ("Oniguruma", "_onig_new", "_onigx_new"),
    ("Oniguruma", "_onig_search", "__onig_search"),
    ("esaxx", "_esaxx_int32", "_esax_int32"),
    ("esaxx", "__RNvCs2KFVLv7V29Y_8esaxx_rs6suffix", "__RNvCs2KFVLv7V29Y_8esax_rs6suffix"),
]


@pytest.mark.parametrize(("label", "compiled_in", "other"), NEW_BYTE_LABELS)
def test_the_new_byte_labels_find_their_own_text_and_the_entry_name_clears_them(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], label: str, compiled_in: bytes, other: bytes,
) -> None:
    runtime = _symbol_runtime(tmp_path, THIN_HEADER + b"\0" + compiled_in + b"\0")
    assert _swept(tmp_path, runtime, capsys) == (1, [_not_covered(label)])

    runtime = _symbol_runtime(tmp_path, THIN_HEADER + b"\0" + other + b"\0")
    assert _swept(tmp_path, runtime, capsys) == (0, [])

    runtime = _symbol_runtime(tmp_path, THIN_HEADER + b"\0" + compiled_in + b"\0")
    cleared = _inventory(tmp_path / "cleared.json", LIBRARY, {**_static_entry(label), "static_in": [SYMBOL_FILE]})
    assert supply_chain.main(["native-cover", str(cleared), str(runtime)]) == 0
    named_otherwise = _inventory(tmp_path / "other.json", LIBRARY, {**_static_entry(label.upper() + "-x"), "static_in": [SYMBOL_FILE]})
    assert supply_chain.main(["native-cover", str(named_otherwise), str(runtime)]) == 1


@pytest.mark.parametrize(("label", "defined", "other"), NEW_SYMBOL_LABELS)
def test_the_new_symbol_labels_find_a_defined_symbol_and_not_an_imported_or_other_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], label: str, defined: str, other: str,
) -> None:
    runtime = _symbol_runtime(tmp_path, _symbol_macho((defined, N_SECT_EXT)))
    assert _swept(tmp_path, runtime, capsys) == (1, [_not_covered(label)])

    runtime = _symbol_runtime(tmp_path, _symbol_macho((defined, N_UNDF_EXT), (other, N_SECT_EXT)))
    assert _swept(tmp_path, runtime, capsys) == (0, [])

    runtime = _symbol_runtime(tmp_path, _symbol_macho((defined, N_SECT_EXT)))
    cleared = _inventory(tmp_path / "cleared.json", LIBRARY, {**_static_entry(label), "static_in": [SYMBOL_FILE]})
    assert supply_chain.main(["native-cover", str(cleared), str(runtime)]) == 0


# -- the reviewed inventory: libraries that Rust crates compile in, and the rustc table ------------

RUST_TOOLCHAINS = {
    "ded5c06cf21d2b93bffd5d884aa6e96934ee4234": "1.92.0",
    "59807616e1fa2540724bfbac14d7976d7e4a3860": "1.95.0",
    "ac68faa20c58cbccd01ee7208bf3b6e93a7d7f96": "1.96.0",
    "8bab26f4f68e0e26f0bb7960be334d5b520ea452": "1.97.1",
    "48a229ceaefd4985c50990b14116b6d856af0985": "1.98.1",
    "b940084d7eb6a299eb4bfeb8e34901bc051e7ac4": "1.99.0",
    "58cf8f9c35b355199727627d07ae34a4e2846d67": "1.99.1",
    "0ef1bc386059596dada8fb65b50425aab2ea637a": "1.100.0",
    "20ddd01716a87c0fcf06ae4752d85a4abc15bcdf": "1.100.1",
}
ONIG_COMMIT_TIP = "94877ac5901c30cc7022f4f464da393b04cd3375"


def _entry_of(name: str, module: str) -> dict:
    (entry,) = [i for i in _reviewed() if i["name"] == name and module in i["static_in"][0]]
    return entry


def test_the_toolchain_table_maps_the_nine_rustc_commits_of_the_tree_to_their_release_tags() -> None:
    document = json.loads((MAC / "native-libraries.json").read_text(encoding="utf-8"))

    assert document["rust_toolchains"] == RUST_TOOLCHAINS


def test_the_fastar_zstd_entry_is_version_1_5_7_with_the_osv_tag_of_the_pyarrow_copy() -> None:
    entry = _entry_of("zstd", "fastar/")

    assert [i["version"] for i in _reviewed() if i["name"] == "zstd" and i["shipped_by"] == "fastar"] == ["1.5.7"]
    assert entry["osv"] == {
        "ecosystem": "GIT", "repo": "https://github.com/facebook/zstd", "tag": "v1.5.7",
        "tag_commit": "f8745da6ff1ad1e7bab384bd1f9d742439278e99", "marker_tag": "v1.4.8", "marker_id": "OSV-2022-15",
    }
    checks = {(c["file"].removeprefix(SITE), c["pattern"], c["expected"]) for c in entry["version_pin"]["checks"]}
    assert checks == {
        ("fastar-0.12.0.dist-info/METADATA", "(?m)^Version: (\\S+)$", "0.12.0"),
        ("fastar/fastar.cpython-312-darwin.so", "registry/src/[^/]+/zstd-safe-(7\\.2\\.4)/", "7.2.4"),
    }
    assert entry["presence_check"] == {"file": entry["static_in"][0], "defined_symbol": "^_ZSTD_"}
    assert entry["bundled_check"]["must_not_link"] == "libzstd"
    for text in ("v0.12.0", "c11fea7bda54d51b32d28be54b5799e53c770ab3", "zstd-sys 2.0.16+zstd.1.5.7", "zstd-safe 7.2.4", "zstd 0.13.3"):
        assert text in entry["version_pin"]["source"], text


def test_the_harmony_zstd_entry_stays_not_determined() -> None:
    entry = _entry_of("zstd", "openai_harmony/")

    assert entry["version"] == "not determined" and entry["osv"] == {"none": "Version unknown, so no tag can be queried."}
    assert "zstd-safe 8.2.0" in entry["version_source"]


ONIG_OSV = {
    "ecosystem": "GIT", "repo": "https://github.com/kkos/oniguruma", "commit": ONIG_COMMIT_TIP,
    "marker_tag": "v6.9.2", "marker_id": "CVE-2019-13224",
}


@pytest.mark.parametrize(("module", "crate_check", "presence", "dist"), [
    ("tokenizers/", ("registry/src/[^/]+/onig-(6\\.5\\.3)/", "6.5.3"), {"defined_symbol": "^_onig_"}, ("tokenizers-0.23.3", "0.23.3")),
    ("outlines_core/", ("registry/src/[^/]+/onig-(6\\.5\\.1)/", "6.5.1"), {"pattern": "too big number for repeat range"},
     ("outlines_core-0.2.14", "0.2.14")),
])
def test_the_oniguruma_entries_are_named_by_their_commit_and_proved_by_crate_path_dist_info_and_code(
    module: str, crate_check: tuple[str, str], presence: dict, dist: tuple[str, str],
) -> None:
    entry = _entry_of("Oniguruma", module)

    assert entry["version"] == ONIG_COMMIT_TIP and entry["osv"] == ONIG_OSV
    checks = {(c["file"].removeprefix(SITE), c["pattern"], c["expected"]) for c in entry["version_pin"]["checks"]}
    file = entry["static_in"][0]
    assert checks == {
        (f"{dist[0]}.dist-info/METADATA", "(?m)^Version: (\\S+)$", dist[1]),
        (file.removeprefix(SITE), crate_check[0], crate_check[1]),
    }
    assert entry["presence_check"] == {"file": file, **presence}
    assert entry["bundled_check"]["must_not_link"] == "libonig"
    assert "onig_sys" in entry["version_pin"]["source"] and "94877ac5" in entry["version_pin"]["source"]


def test_oniguruma_is_called_by_its_commit_and_the_header_version_is_only_in_the_note() -> None:
    entries = [i for i in _reviewed() if i["name"] == "Oniguruma"]
    note = "header says 6.9.10; 5 commits before tag v6.9.10"

    assert len(entries) == 2
    for entry in entries:
        assert note in entry["version_source"]
        assert "6.9.10" not in json.dumps({key: value for key, value in entry.items() if key != "version_source"})
        assert entry["version"] == ONIG_COMMIT_TIP
        assert supply_chain._native_purl(entry).startswith(f"pkg:generic/Oniguruma@{ONIG_COMMIT_TIP}?file_name=")


def test_oniguruma_leaves_no_6_9_10_in_the_sbom_components(tmp_path: Path) -> None:
    sbom = tmp_path / "sbom.json"
    sbom.write_text(json.dumps({"bomFormat": "CycloneDX", "specVersion": "1.6", "components": []}), encoding="utf-8")
    digests = tmp_path / "digests.json"
    digests.write_text(json.dumps({"manifest_digest": "sha256:" + "ab" * 32}), encoding="utf-8")

    assert supply_chain.main(["sbom-native", "--list", str(MAC / "native-libraries.json"), "--sbom", str(sbom), "--digests", str(digests)]) == 0

    components = [c for c in json.loads(sbom.read_text(encoding="utf-8"))["components"] if c["name"] == "Oniguruma"]
    assert len(components) == 2 and "6.9.10" not in json.dumps(components)
    assert all(c["version"] == ONIG_COMMIT_TIP and c["purl"].startswith(f"pkg:generic/Oniguruma@{ONIG_COMMIT_TIP}?") for c in components)


@pytest.mark.parametrize(("module", "presence"), [
    ("hf_xet/", {"pattern": "aws_lc_0_45_0_OPENSSL_free"}),
    ("kernels/", {"defined_symbol": "^_aws_lc_0_45_0_"}),
])
def test_the_aws_lc_entries_are_version_5_7_0_by_the_symbol_prefix_and_scanned_as_a_crate(module: str, presence: dict) -> None:
    entry = _entry_of("AWS-LC", module)
    file = entry["static_in"][0]
    dist = {"hf_xet/": ("hf_xet-1.8.2", "1.8.2"), "kernels/": ("kernels-0.19.1", "0.19.1")}[module]

    assert entry["version"] == "5.7.0"
    assert entry["osv"] == {
        "ecosystem": "crates.io", "name": "aws-lc-sys", "version": "0.45.0",
        "marker_version": "0.20.0", "marker_id": "RUSTSEC-2026-0045",
    }
    checks = {(c["file"].removeprefix(SITE), c["pattern"], c["expected"]) for c in entry["version_pin"]["checks"]}
    assert checks == {
        (f"{dist[0]}.dist-info/METADATA", "(?m)^Version: (\\S+)$", dist[1]),
        (file.removeprefix(SITE), "aws_lc_(\\d+_\\d+_\\d+)_OPENSSL_free", "0_45_0"),
    }
    assert entry["presence_check"] == {"file": file, **presence}
    assert entry["bundled_check"]["must_not_link"] == "libcrypto|libssl"
    assert "aws-lc-sys 0.45.0" in entry["version_pin"]["source"] and "v5.7.0" in entry["version_pin"]["source"]
    assert "7943223c99d909bc399bdf1b856821bb04f1f3c5" in entry["version_pin"]["source"]
    assert "02561621ffa4cf17c0c4f70bc11a82df36b42ae9" in entry["version_pin"]["source"]


def test_the_hf_xet_aws_lc_entry_says_that_osv_has_no_git_records_for_aws_lc() -> None:
    entry = _entry_of("AWS-LC", "hf_xet/")

    assert "no GIT records" in entry["version_source"] and "v5.7.0" in entry["version_source"]


def test_the_esaxx_entry_is_not_determined_and_names_the_crate_that_is_scanned_instead() -> None:
    entry = _entry_of("esaxx", "tokenizers/")

    assert entry["version"] == "not determined" and entry["version_source"].startswith("Not determined")
    assert entry["osv"] == {
        "none": "the upstream esaxx (github.com/hillbig/esaxx) has no releases and OSV holds no records for it; "
                "the crate esaxx-rs 0.1.10 is scanned on crates.io",
    }
    assert "esaxx-rs 0.1.10" in entry["version_source"]


def test_the_release_workflow_passes_the_runtime_tree_to_native_scan_and_sbom_native() -> None:
    import yaml

    path = MAC.parents[1] / ".github" / "workflows" / "mac-runtime-release.yml"
    steps = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["build"]["steps"]
    scan, = [step["run"] for step in steps if step.get("name") == "Scan and gate the release"]
    lines = " ".join(scan.replace("\\\n", " ").split("\n")).split("python3 ")
    native_scan, = [line for line in lines if line.startswith('"$mac" native-scan')]
    sbom_native, = [line for line in lines if line.startswith('"$mac" sbom-native')]

    assert '--runtime "$build/stage/runtime"' in native_scan
    assert '--runtime "$build/stage/runtime"' in sbom_native
    assert '"$mac" native-cover "$inventory" "$build/stage/runtime"' in scan


def _scan_step_before_the_tools() -> str:
    """The "Scan and gate the release" step up to the line that names the tools: the part that reads the commit."""
    import yaml

    path = MAC.parents[1] / ".github" / "workflows" / "mac-runtime-release.yml"
    steps = yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]["build"]["steps"]
    scan, = [step["run"] for step in steps if step.get("name") == "Scan and gate the release"]
    lines = scan.splitlines()
    return "\n".join(lines[:next(index for index, line in enumerate(lines) if line.startswith("mac="))])


def _run_step(script: str, tmp_path: Path) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path)}
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=tmp_path, env=env, check=False)


def test_the_stamp_step_reads_the_commit_from_the_release_record(tmp_path: Path) -> None:
    (tmp_path / "build").mkdir()
    commit = "0123456789abcdef0123456789abcdef01234567"
    (tmp_path / "build" / "release-record.json").write_text(json.dumps({"commit": commit, "other": {"commit": "f" * 40}}))

    result = _run_step(_scan_step_before_the_tools() + '\nprintf %s "$commit"', tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == commit


def test_the_stamp_step_refuses_a_build_without_a_release_record(tmp_path: Path) -> None:
    (tmp_path / "build").mkdir()

    result = _run_step(_scan_step_before_the_tools() + "\necho reached", tmp_path)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == (
        "vex-stamp needs release-record.json: build the image with the release build script and --release "
        "on a workstation (prebuilt path)"
    )


def test_the_stamp_step_fails_on_a_record_without_a_commit(tmp_path: Path) -> None:
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "release-record.json").write_text("{}")

    result = _run_step(_scan_step_before_the_tools() + "\necho reached", tmp_path)

    assert result.returncode == 1
    assert "reached" not in result.stdout
