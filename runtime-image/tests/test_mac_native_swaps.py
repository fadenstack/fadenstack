"""Offline checks for the dependency pins and native Mac runtime build."""
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
needs_clang = pytest.mark.skipif(sys.platform != "darwin" or shutil.which("clang") is None,
                                 reason="needs macOS with clang")
needs_dyld = pytest.mark.skipif(sys.platform != "darwin",
                                reason="the Pillow check script loads libraries through dyld, macOS only")


def load_module(name):
    spec = importlib.util.spec_from_file_location(name, MAC / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_archives_are_pinned_to_the_reviewed_upstream_releases():
    deps = json.loads((MAC / "deps.json").read_text())
    assert deps["release_tag"] == "mac-runtime-deps-3"
    python = deps["python"]
    assert python["url"] == (
        "https://github.com/astral-sh/python-build-standalone/releases/download/20261211/"
        "cpython-3.12.16%2B20261211-aarch64-apple-darwin-install_only_stripped.tar.gz"
    )
    assert python["sha256"] == "3bd0bed8be496ce15ab7cd4e6d0426a43d72c238c3e101a618f078b8204ce937"
    assert python["asset"] == "cpython-3.12.16_plus_20261211-aarch64-apple-darwin-install_only_stripped.tar.gz"
    assert set(deps["sources"]) == {"brotli", "openssl", "libjpeg_turbo", "colored_crate", "option_ext_crate"}
    brotli, openssl = (deps["sources"][name] for name in ("brotli", "openssl"))
    assert brotli["url"] == "https://github.com/google/brotli/archive/refs/tags/v1.2.1.tar.gz"
    assert brotli["sha256"] == "98d35d11a78dc453aebb7d10c3748f3f73ff78c8267c0dc697b8631f67bf7e8f"
    assert brotli["asset"] == "brotli-1.2.1.tar.gz"
    assert brotli["tag"] == "v1.2.1"
    assert brotli["commit"] == "db24a98aed38a16de78cc05ca15cdd8dc2a0d92d"
    assert openssl["url"] == (
        "https://github.com/openssl/openssl/releases/download/openssl-4.1.1/openssl-4.1.1.tar.gz"
    )
    assert openssl["sha256"] == "cb6a1080edd2f71fd0cf785d57df479fe67998aa166151f407cb50e50db8fc62"
    assert openssl["asset"] == "openssl-4.1.1.tar.gz"
    assert openssl["tag"] == "openssl-4.1.1"
    assert openssl["commit"] == "e6d19b7ea82019f3b12f1dc6c291e4d7bda36e39"
    for archive in (python, brotli, openssl):
        assert len(archive["sha256"]) == 64
    for source in (brotli, openssl):
        assert len(source["commit"]) == 40


def test_fetch_checks_local_and_mirrored_archives(tmp_path, monkeypatch):
    from io import BytesIO

    fetcher = load_module("fetch_deps")
    names = ("python", "brotli", "openssl")
    archives = {
        name: {"file": f"{name}.tar.gz", "asset": f"mirror-{name}.tar.gz",
               "sha256": hashlib.sha256(name.encode()).hexdigest()}
        for name in names
    }
    pins = {"wheels": [], "repository": "example/runtime", "release_tag": "archives",
            "python": archives["python"], "sources": {name: archives[name] for name in names[1:]}}
    source = tmp_path / "source"
    source.mkdir()
    (source / "python.tar.gz").write_bytes(b"python")
    (source / "openssl.tar.gz").write_bytes(b"openssl")
    downloads = []

    def download(url, *, timeout):
        downloads.append(url)
        return BytesIO(b"brotli")

    monkeypatch.setattr(fetcher.urllib.request, "urlopen", download)
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "python.tar.gz").write_bytes(b"stale cache")
    fetcher.fetch(dest, source=source, pins=pins)
    assert downloads == ["https://github.com/example/runtime/releases/download/archives/mirror-brotli.tar.gz"]
    assert {p.name: p.read_bytes() for p in dest.iterdir()} == {
        "python.tar.gz": b"python", "brotli.tar.gz": b"brotli", "openssl.tar.gz": b"openssl",
    }
    (dest / "openssl.tar.gz").write_bytes(b"stale cache")
    (source / "openssl.tar.gz").write_bytes(b"changed")
    with pytest.raises(SystemExit, match=r"openssl\.tar\.gz: sha256 .* refusing it"):
        fetcher.fetch(dest, source=source, pins=pins)
    assert not (dest / "openssl.tar.gz").exists()


def test_publisher_stages_all_mirrored_dependencies_by_asset_name(tmp_path):
    fetcher = load_module("fetch_deps")
    source = tmp_path / "source"
    source.mkdir()

    def pin(name, file):
        data = name.encode()
        (source / file).write_bytes(data)
        return {"file": file, "asset": f"mirror-{file}", "sha256": hashlib.sha256(data).hexdigest()}

    wheel = pin("wheel", "package.whl")
    python = pin("python", "python.tar.gz")
    brotli = pin("brotli", "brotli.tar.gz")
    openssl = pin("openssl", "openssl.tar.gz")
    cmake = pin("cmake", "cmake.whl")
    pins = {"wheels": [wheel], "python": python, "sources": {"brotli": brotli, "openssl": openssl},
            "tools": {"cmake": cmake}}
    pins_path = tmp_path / "deps.json"
    pins_path.write_text(json.dumps(pins))
    fetched = tmp_path / "fetched"
    fetcher.fetch(fetched, source=source, pins=pins)

    # Run the publisher's asset preparation without any release operations.
    script = (MAC / "publish_deps.sh").read_text()
    _, staging = script.split("<<'PY'\n", 1)
    staging, _ = staging.split("\nPY\n", 1)
    stage = tmp_path / "stage"
    stage.mkdir()
    command = [sys.executable, "-I", "-B", "-", str(pins_path), str(fetched), str(stage)]
    subprocess.run(command, input=staging, text=True, check=True)
    assert {path.name: path.read_bytes() for path in stage.iterdir() if path.name != "SHA256SUMS"} == {
        "mirror-package.whl": b"wheel",
        "mirror-python.tar.gz": b"python",
        "mirror-brotli.tar.gz": b"brotli",
        "mirror-openssl.tar.gz": b"openssl",
        "mirror-cmake.whl": b"cmake",
    }
    assert set((stage / "SHA256SUMS").read_text().splitlines()) == {
        f"{entry['sha256']}  {entry['asset']}" for entry in (wheel, python, brotli, openssl, cmake)
    }

    (fetched / "python.tar.gz").write_bytes(b"changed")
    failed = subprocess.run(command, input=staging, capture_output=True, text=True, check=False)
    assert failed.returncode != 0
    assert "python.tar.gz: sha256" in failed.stderr


def test_unpack_uses_the_checked_python_archive(tmp_path):
    import tarfile

    swaps = load_module("native_swaps")
    interpreter = tmp_path / "source" / "bin" / "python3.12"
    interpreter.parent.mkdir(parents=True)
    interpreter.write_bytes(b"interpreter fixture")
    interpreter.chmod(0o755)
    archive = tmp_path / "python.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(interpreter.parent.parent, arcname="python")
    pin = {"file": archive.name, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    dest = tmp_path / "runtime" / "python" / "cpython-3.12.16-macos-aarch64-none"
    with pytest.raises(SystemExit, match=r"python\.tar\.gz: sha256"):
        swaps.unpack_python(tmp_path, {**pin, "sha256": "0" * 64}, dest)
    assert not dest.exists()
    assert swaps.unpack_python(tmp_path, pin, dest) == dest / "bin" / "python3.12"
    assert (dest / "bin" / "python3.12").read_bytes() == b"interpreter fixture"
    assert (dest / "bin" / "python3.12").stat().st_mode & 0o100

    script = (MAC / "build_mac_runtime.sh").read_text()
    assert 'cpython-$PYTHON_VERSION-macos-aarch64-none' in script
    assert 'native_swaps.py" unpack-python' in script
    assert 'case "$PY" in "$RT/python/"*)' in script


def test_unpack_requires_the_python312_interpreter(tmp_path):
    import tarfile
    from io import BytesIO

    swaps = load_module("native_swaps")
    archive = tmp_path / "python.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("python/bin/python3.13")
        info.size = 7
        info.mode = 0o755
        tar.addfile(info, BytesIO(b"fixture"))
    pin = {"file": archive.name, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    dest = tmp_path / "runtime" / "python" / "cpython-3.12.16-macos-aarch64-none"

    with pytest.raises(SystemExit, match=r"python\.tar\.gz: expected python/bin/python3\.12"):
        swaps.unpack_python(tmp_path, pin, dest)
    assert not dest.exists()


def test_build_script_uses_pinned_python_and_checks_swaps_before_patches_and_smoke():
    script = (MAC / "build_mac_runtime.sh").read_text()
    commands = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert 'PYTHON_VERSION="3.12.16"' in commands.splitlines()
    assert "uv python install" not in commands
    [create_venv] = [line for line in commands.splitlines() if line.startswith("uv venv ")]
    assert ' --python "$PY" ' in create_venv
    steps = [
        'if ! diff -u ',
        'native_swaps.py" apply "$SITE" "$WHEELS" "$OUT/native-swaps.json"',
        'native_swaps.py" remove "$SITE" "$OUT/native-swaps.json"',
        'native_swaps.py" strip-rpaths "$RT" "$OUT/native-swaps.json" "$SITE"',
        'native_swaps.py" check-tree "$RT"',
        'patch_mlx_lm_rlimit.py" "$SITE"',
        'vllm_metal_patch.py" apply "$SITE" "$OUT/vllm-metal-patch.json"',
        'vllm_metal_patch.py" apply-inputs "$SITE" "$OUT/inputs-patch.json"',
        'smoke_inputs.py" --site "$SITE" --record "$OUT/inputs-patch.json"',
        """SMOKE="$("$RT/venv/bin/python" -I - <<'PY'""",
        'release_record.py" file-list "$RT"',
        'oci_pack.py" "$STAGE"',
    ]
    positions = [commands.index(step) for step in steps]
    assert positions == sorted(positions)


@pytest.mark.parametrize("absolute", [False, True], ids=["parent", "absolute"])
@pytest.mark.parametrize("operation", ["unpack-python", "apply"])
def test_archives_reject_members_outside_the_extraction_directory(tmp_path, monkeypatch, operation, absolute):
    import tarfile
    from io import BytesIO

    swaps = load_module("native_swaps")
    outside = tmp_path / "outside"
    member = str(outside) if absolute else "../outside"
    archive = tmp_path / "fixture.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name in (member, "python/bin/python3.12"):
            info = tarfile.TarInfo(name)
            info.size = 7
            tar.addfile(info, BytesIO(b"fixture"))
    pin = {"file": archive.name, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    dest = tmp_path / "python"
    report = tmp_path / "native-swaps.json"

    def unexpected_build(*args, **kwargs):
        pytest.fail("the archive was passed to a native library build")

    monkeypatch.setattr(subprocess, "run", unexpected_build)
    if operation == "unpack-python":
        with pytest.raises(tarfile.FilterError):
            swaps.unpack_python(tmp_path, pin, dest)
    else:
        site = tmp_path / "site"
        site.mkdir()
        original = site / "original.dylib"
        original.write_bytes(b"abc")
        targets = {original.name: "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}
        sources = {
            "brotli": {**pin, "version": "1.2.1", "targets": targets},
            "openssl": {**pin, "version": "4.1.1", "targets": targets},
            "libjpeg_turbo": {**pin, "version": "3.2.1", "targets": targets},
        }
        with pytest.raises(tarfile.FilterError):
            swaps.apply_swaps(site, tmp_path, sources, report, {"cmake": pin})
        assert original.read_bytes() == b"abc"
    assert not outside.exists()
    assert not dest.exists()
    assert not report.exists()


@pytest.mark.parametrize("eol", [b"\r\n", b"\n"])
def test_remove_vllm_rs_cleans_every_record_and_logs_missing(tmp_path, capsys, eol):
    swaps = load_module("native_swaps")
    exe = tmp_path / "vllm" / "vllm-rs"
    exe.parent.mkdir()
    exe.write_bytes(b"fixture")
    records = []
    for package in ("vllm-0.35.0+cpu", "another-package"):
        record = tmp_path / f"{package}.dist-info" / "RECORD"
        record.parent.mkdir()
        record.write_bytes(eol.join([b'vllm/vllm-rs,sha256=fixture,7', b'"other,file",,', b"end,,"]))
        records.append(record)

    swaps.remove_vllm_rs(tmp_path)
    assert not exe.exists()
    assert all(record.read_bytes() == eol.join([b'"other,file",,', b"end,,"]) for record in records)
    swaps.remove_vllm_rs(tmp_path)
    assert "vllm/vllm-rs is already absent" in capsys.readouterr().out


def test_original_dylib_must_match_the_reviewed_wheel(tmp_path):
    swaps = load_module("native_swaps")
    name = "PIL/.dylibs/libbrotlidec.1.2.0.dylib"
    original = tmp_path / name
    original.parent.mkdir(parents=True)
    original.write_bytes(b"abc")
    expected = {name: "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}
    assert swaps.check_originals(tmp_path, expected) == expected
    original.write_bytes(b"changed")
    for exists in (True, False):
        if not exists:
            original.unlink()
        with pytest.raises(SystemExit) as exc:
            swaps.check_originals(tmp_path, expected)
        assert f"{name}: the wheel changed" in str(exc.value)
        assert "check whether it already ships the fixed version, then drop or renew this swap" in str(exc.value)


def otool_output(flag, path, *, install_name="/DLC/PIL/.dylibs/libbrotlidec.1.2.0.dylib",
                 arch="ARM64", minos="11.0", dependency="@loader_path/libbrotlicommon.1.2.0.dylib"):
    """Match the verbose Mach header, LC_BUILD_VERSION and dylib listings from otool."""
    if flag == "-hv":
        return (f"{path}:\nMach header\n      magic  cputype cpusubtype caps filetype ncmds sizeofcmds flags\n"
                f"MH_MAGIC_64 {arch} ALL 0x00 DYLIB 17 1664 NOUNDEFS DYLDLINK TWOLEVEL\n")
    if flag == "-l":
        return (f"{path}:\nLoad command 7\n       cmd LC_BUILD_VERSION\n   cmdsize 32\n"
                f"  platform MACOS\n     minos {minos}\n       sdk 27.0\n    ntools 1\n")
    if flag == "-D":
        return f"{path}:\n{install_name}\n"
    if flag == "-L":
        return (f"{path}:\n"
                f"\t{install_name} (compatibility version 1.0.0, current version 1.2.0)\n"
                "\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1356.0.0)\n"
                f"\t{dependency} (compatibility version 1.0.0, current version 1.2.0)\n")
    raise AssertionError(flag)


@pytest.mark.parametrize(("field", "changed"), [
    ("install_name", "/DLC/other.dylib"),
    ("arch", "X86_64"),
    ("minos", "15.0"),
    ("dependency", "@loader_path/libother.dylib"),
    (None, None),
])
def test_shape_comparison_uses_mach_o_headers(tmp_path, monkeypatch, field, changed):
    swaps = load_module("native_swaps")
    name = "PIL/.dylibs/libbrotlidec.1.2.0.dylib"
    before = tmp_path / "wheel" / name
    after = tmp_path / "built" / before.name

    def fake_otool(command, *, text):
        assert command[:3] == ["otool", "-arch", "all"]
        path = Path(command[4])
        change = {field: changed} if field and path == after else {}
        return otool_output(command[3], path, **change)

    monkeypatch.setattr(swaps.subprocess, "check_output", fake_otool)
    if field:
        with pytest.raises(SystemExit) as exc:
            swaps.compare_shape(before, after)
        assert before.name in str(exc.value)
        assert ("dependencies" if field == "dependency" else field) in str(exc.value)
    else:
        original, replacement = swaps.compare_shape(before, after)
        assert original == replacement == {
            "install_name": "/DLC/PIL/.dylibs/libbrotlidec.1.2.0.dylib",
            "arch": "arm64", "minos": "11.0",
            "dependencies": ["/usr/lib/libSystem.B.dylib", "@loader_path/libbrotlicommon.1.2.0.dylib"],
        }


@pytest.mark.parametrize("eol", [b"\r\n", b"\n"])
def test_install_swap_signs_when_needed_and_records_the_final_bytes(tmp_path, monkeypatch, eol):
    import subprocess

    swaps = load_module("native_swaps")
    name = "PIL/.dylibs/libbrotlidec.1.2.0.dylib"
    site = tmp_path / "site"
    target = site / name
    target.parent.mkdir(parents=True)
    target.write_bytes(b"abc")
    built = tmp_path / target.name
    built.write_bytes(b"ab")
    records = []
    for package in ("pillow-13.0.0", "pillow-copy-13.0.0", "unrelated"):
        record = site / f"{package}.dist-info" / "RECORD"
        record.parent.mkdir()
        first = f"{name},sha256=old,3".encode() if package != "unrelated" else b"other,,"
        record.write_bytes(eol.join([first, b'"other,file",,', b"end,,"]))
        records.append(record)

    commands = []

    def fake_codesign(command, *, check, **kwargs):
        commands.append(command[:-1])
        path = Path(command[-1])
        if command[1] == "--force":
            path.write_bytes(b"hello")
            return subprocess.CompletedProcess(command, 0)
        return subprocess.CompletedProcess(command, 1 if path.read_bytes() == b"ab" else 0)

    def fake_otool(command, *, text):
        return otool_output(command[3], command[4])

    monkeypatch.setattr(subprocess, "run", fake_codesign)
    monkeypatch.setattr(subprocess, "check_output", fake_otool)
    pin = {
        "version": "1.2.1", "tag": "v1.2.1", "commit": "db24a98aed38a16de78cc05ca15cdd8dc2a0d92d",
        "url": "https://github.com/google/brotli/archive/refs/tags/v1.2.1.tar.gz",
        "sha256": "98d35d11a78dc453aebb7d10c3748f3f73ff78c8267c0dc697b8631f67bf7e8f",
    }
    old = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    new = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    report = swaps.install_swap(
        site, built.parent, {name: old}, "brotli", pin, "Pillow ships a wheel with Brotli >= 1.2.1",
    )
    assert target.read_bytes() == b"hello"
    assert commands == [
        ["codesign", "--verify"], ["codesign", "--force", "--sign", "-"], ["codesign", "--verify"],
    ]
    first = f"{name},sha256=LPJNul-wow4m6DsqxbninhsWHlwfp0JecwQzYpOLmCQ,5".encode()
    assert records[0].read_bytes() == records[1].read_bytes() == eol.join([first, b'"other,file",,', b"end,,"])
    assert records[2].read_bytes() == eol.join([b"other,,", b'"other,file",,', b"end,,"])
    dependencies = ["/usr/lib/libSystem.B.dylib", "@loader_path/libbrotlicommon.1.2.0.dylib"]
    assert report == {
        "library": "brotli", "version": "1.2.1", "tag": "v1.2.1",
        "commit": "db24a98aed38a16de78cc05ca15cdd8dc2a0d92d",
        "archive": {
            "url": "https://github.com/google/brotli/archive/refs/tags/v1.2.1.tar.gz",
            "sha256": "98d35d11a78dc453aebb7d10c3748f3f73ff78c8267c0dc697b8631f67bf7e8f",
        },
        "files": {name: {
            "old_sha256": old, "new_sha256": new,
            "install_name": "/DLC/PIL/.dylibs/libbrotlidec.1.2.0.dylib", "arch": "arm64", "minos": "11.0",
            "dependencies_before": dependencies, "dependencies_after": dependencies,
        }},
        "records": ["pillow-13.0.0.dist-info/RECORD", "pillow-copy-13.0.0.dist-info/RECORD"],
        "undo_when": "Pillow ships a wheel with Brotli >= 1.2.1",
        "release_signature": "none",
    }
    commands.clear()
    built.write_bytes(b"hello")
    swaps.install_swap(site, built.parent, {name: new}, "brotli", pin, report["undo_when"])
    assert commands == [["codesign", "--verify"]]


@pytest.mark.parametrize("forbidden", [
    None,
    "/opt/homebrew/lib/libextra.dylib",
    "/Users/example/libextra.dylib",
    "/usr/local/lib/x.dylib",
    "/usr/libexec/x",
    "/System/Volumes/x",
    "/usr/lib/../../opt/x.dylib",
    "/System/Library/../../opt/x.dylib",
    "@loader_path/../../../../opt/x.dylib",
])
@pytest.mark.parametrize("fat64", [False, True], ids=["fat32", "fat64"])
def test_tree_checks_all_mach_o_slices_and_ignores_install_ids(tmp_path, monkeypatch, forbidden, fat64):
    import struct
    import subprocess

    swaps = load_module("native_swaps")
    package = tmp_path / "venv" / "site-packages"
    package.mkdir(parents=True)
    (package / "text.so").write_text("ordinary text")
    (package / "Java.class").write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x3d" + b"\x00" * 24)
    thin = tmp_path / "python3.12"
    thin.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 28)
    fat = package / "extension"
    header = struct.pack(">2I", 0xCAFEBABF if fat64 else 0xCAFEBABE, 2)
    for cpu, subtype, offset in ((0x01000007, 3, 64), (0x0100000C, 0, 96)):
        if fat64:
            header += struct.pack(">IIQQII", cpu, subtype, offset + 32, 32, 5, 0)
        else:
            header += struct.pack(">5I", cpu, subtype, offset, 32, 5)
    fat.write_bytes(header.ljust(96 if fat64 else 64, b"\x00") + thin.read_bytes() * 2)
    checked = []

    def fake_otool(command, *, text):
        flag, file = command[3:]
        path = Path(file)
        if flag == "-L":
            checked.append(path.name)
        if path == thin:
            return f"{file}:\n" + (
                "\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1.0.0)\n"
                if flag == "-L" else "          cmd LC_LOAD_DYLIB\n" if flag == "-l" else ""
            )
        assert path == fat
        result = ""
        second_path = forbidden or "@loader_path/libok.dylib"
        for arch, dependencies in (
            ("x86_64", ("/System/Library/Frameworks/example", "@loader_path/libok.dylib")),
            ("arm64", (second_path, "@rpath/libok.dylib")),
        ):
            result += f"{file} (architecture {arch}):\n"
            identity = "/DLC/vendor/libextension.dylib"
            if flag == "-l":
                result += "          cmd LC_ID_DYLIB\n" + "          cmd LC_LOAD_DYLIB\n" * 2
            elif flag == "-D":
                result += f"{identity}\n"
            else:
                for dependency in (identity, *dependencies):
                    result += f"\t{dependency} (compatibility version 1.0.0, current version 1.0.0)\n"
        return result

    monkeypatch.setattr(subprocess, "check_output", fake_otool)
    if forbidden:
        with pytest.raises(SystemExit) as exc:
            swaps.check_tree(tmp_path)
        assert f"extension: disallowed Mach-O dependency {forbidden}" in str(exc.value)
    else:
        swaps.check_tree(tmp_path)
        assert sorted(checked) == ["extension", "python3.12"]


def test_setuptools_is_locked_to_the_reviewed_wheel():
    lock = (MAC / "requirements-lock.txt").read_text()
    fetcher = load_module("fetch_deps")
    assert [(requirement, hashes) for _, requirement, hashes in fetcher.parse_lock(lock)
            if requirement.startswith("setuptools==")] == [
        ("setuptools==84.2.1", ["ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2"]),
    ]


def test_build_brotli_links_the_wheel_names_at_macos_11(tmp_path, monkeypatch):
    import subprocess

    swaps = load_module("native_swaps")
    source = tmp_path / "source"
    common = source / "c/common/constants.c"
    decoder = source / "c/dec/decode.c"
    for file in (common, decoder):
        file.parent.mkdir(parents=True)
        file.write_text("fixture")
    originals = tmp_path / "site" / "PIL" / ".dylibs"
    originals.mkdir(parents=True)
    built = tmp_path / "built"
    built.mkdir()

    def fake_otool(command, *, text):
        flag, path = command[3:]
        name = Path(path).name
        return otool_output(flag, path, install_name=f"/DLC/PIL/.dylibs/{name}")

    commands = []

    def build_command(command, *, check, env=None):
        assert check
        commands.append(command)
        if command[0] == "clang":
            assert env["MACOSX_DEPLOYMENT_TARGET"] == "11.0"
            Path(command[command.index("-o") + 1]).write_bytes(b"dylib")

    monkeypatch.setattr(subprocess, "check_output", fake_otool)
    monkeypatch.setattr(subprocess, "run", build_command)
    swaps.build_brotli(source, built, originals)
    common_name = "libbrotlicommon.1.2.0.dylib"
    decoder_name = "libbrotlidec.1.2.0.dylib"
    flags = ["clang", "-arch", "arm64", "-O2", "-fPIC", "-dynamiclib", "-I", str(source / "c/include")]
    version = ["-compatibility_version", "1.0.0", "-current_version", "1.2.0"]
    assert commands == [
        [*flags, "-install_name", f"@loader_path/{common_name}", *version, "-Wl,-headerpad_max_install_names",
         "-o", str(built / common_name), str(common)],
        [*flags, "-install_name", f"/DLC/PIL/.dylibs/{decoder_name}", *version,
         "-o", str(built / decoder_name), str(decoder), str(built / common_name)],
        ["install_name_tool", "-id", f"/DLC/PIL/.dylibs/{common_name}", str(built / common_name)],
    ]


@pytest.mark.parametrize(("pin", "version_override", "error"), [
    ("4.1.1", {}, None),
    ("4.1.1", {0: b"OpenSSL 4.1.10 15 Dec 2026"}, r"OpenSSL.*4\.1"),
    ("4.2.0", {0: b"OpenSSL 4.2.0 15 Dec 2026"}, r"OpenSSL.*4\.1"),
    ("4.1.1", {4: b'OPENSSLDIR: "/opt/homebrew/etc/openssl@4"'}, "OPENSSLDIR.* /var/empty"),
    ("4.1.1", {8: b'MODULESDIR: "/var/empty-other/lib/ossl-modules"'}, "MODULESDIR.* /var/empty"),
    ("4.1.1", {4: b'OPENSSLDIR: "/var/empty/../tmp"'}, "OPENSSLDIR.* /var/empty"),
    ("4.1.1", {8: b'MODULESDIR: "/var/empty/../tmp"'}, "MODULESDIR.* /var/empty"),
])
def test_build_openssl_checks_version_and_restores_wheel_load_paths(
    tmp_path, monkeypatch, pin, version_override, error,
):
    import ctypes
    import subprocess
    from types import SimpleNamespace

    swaps = load_module("native_swaps")
    source = tmp_path / "source"
    source.mkdir()
    built = tmp_path / "built"
    built.mkdir()
    originals = tmp_path / "site" / "cv2" / ".dylibs"
    originals.mkdir(parents=True)
    commands = []

    def build_command(command, *, check, cwd=None, env=None):
        assert check
        commands.append(command)
        if command[0] in ("./Configure", "make"):
            assert cwd == source
            assert env["MACOSX_DEPLOYMENT_TARGET"] == "15.0"
            assert env["CC"] == "clang"
        if command[0] == "make":
            for name in ("libssl.4.dylib", "libcrypto.4.dylib"):
                (cwd / name).write_bytes(b"dylib")

    def fake_otool(command, *, text):
        flag, path = command[3:]
        path = Path(path)
        location = "/DLC/cv2/.dylibs" if path.parent == originals else "/var/empty/lib"
        return otool_output(flag, path, minos="15.0", install_name=f"{location}/{path.name}",
                            dependency="/var/empty/lib/libcrypto.4.dylib")

    def get_version(selector):
        assert get_version.restype is ctypes.c_char_p
        values = {
            0: b"OpenSSL 4.1.1 15 Dec 2026",
            4: b'OPENSSLDIR: "/var/empty"',
            8: b'MODULESDIR: "/var/empty/lib/ossl-modules"',
        }
        return version_override.get(selector, values[selector])

    def load_crypto(path):
        assert Path(path) == source / "libcrypto.4.dylib"
        return SimpleNamespace(OpenSSL_version=get_version)

    monkeypatch.setattr(subprocess, "check_output", fake_otool)
    monkeypatch.setattr(subprocess, "run", build_command)
    monkeypatch.setattr(ctypes, "CDLL", load_crypto)
    if error:
        with pytest.raises(SystemExit, match=error):
            swaps.build_openssl(source, built, originals, pin)
        assert not list(built.iterdir())
        return
    swaps.build_openssl(source, built, originals, pin)
    assert commands == [
        ["./Configure", "darwin64-arm64-cc", "shared", "no-tests", "no-docs", "no-ssl3",
         "no-ssl3-method", "no-zlib", "--prefix=/var/empty", "--openssldir=/var/empty",
         "-Wl,-headerpad_max_install_names"],
        ["make", f"-j{swaps.os.cpu_count() or 1}", "build_libs"],
        ["install_name_tool", "-id", "/DLC/cv2/.dylibs/libcrypto.4.dylib", str(built / "libcrypto.4.dylib")],
        ["install_name_tool", "-id", "/DLC/cv2/.dylibs/libssl.4.dylib",
         "-change", "/var/empty/lib/libcrypto.4.dylib", "@loader_path/libcrypto.4.dylib",
         str(built / "libssl.4.dylib")],
    ]


def test_apply_swaps_builds_all_three_sources_and_writes_the_report(tmp_path, monkeypatch, capsys):
    import ctypes
    import subprocess
    import tarfile
    import zipfile
    from types import SimpleNamespace

    swaps = load_module("native_swaps")
    deps = json.loads((MAC / "deps.json").read_text())
    pins = {key: pin for key, pin in deps["sources"].items() if key not in ("colored_crate", "option_ext_crate")}   # the three swaps
    names = {
        "brotli": (
            "PIL/.dylibs/libbrotlicommon.1.2.0.dylib",
            "PIL/.dylibs/libbrotlidec.1.2.0.dylib",
        ),
        "openssl": ("cv2/.dylibs/libcrypto.4.dylib", "cv2/.dylibs/libssl.4.dylib"),
        "libjpeg_turbo": ("PIL/.dylibs/libjpeg.62.4.0.dylib",),
    }
    jpeg_bytes = b"libjpeg-turbo version 3.2.1 (build 20261027)"
    installed_hashes = {
        "PIL/.dylibs/libbrotlicommon.1.2.0.dylib": "3f4843c17f3cccc986279a4c9ac8a11dc3077c412fd856d1bad8231bf027a25f",
        "PIL/.dylibs/libbrotlidec.1.2.0.dylib": "351fa4a2f4faed4147dfead81a8b0f5500ada31db64f74c8368bc1ab894f0dd1",
        "cv2/.dylibs/libcrypto.4.dylib": "9c34ed55866f01900c8db318ed5715d3e65fdb238b833002410d23b246843bc3",
        "cv2/.dylibs/libssl.4.dylib": "bc8269e672d1700bf1238d0323166b8d9c39c952e7f4f5e3b0f2448e54dc6761",
        "PIL/.dylibs/libjpeg.62.4.0.dylib": "172444d18ef193c128e3f9f4323e9d22b0d824b8172a1389ecd048b279280629",
    }
    archives = tmp_path / "archives"
    archives.mkdir()
    site = tmp_path / "rt" / "venv" / "lib" / "python3.12" / "site-packages"
    report = tmp_path / "native-swaps.json"
    old = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    new = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    source_pins = {}
    files = {}
    for library, pin in pins.items():
        assert pin["targets"] == {name: installed_hashes[name] for name in names[library]}
        top = tmp_path / f"{library.replace('_', '-')}-{pin['version']}"
        top.mkdir()
        for relative in {"brotli": ("c/common/constants.c", "c/dec/decode.c"), "openssl": ("Configure",),
                         "libjpeg_turbo": ("CMakeLists.txt", "LICENSE.md", "README.ijg")}[library]:
            path = top / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{library} {relative}") if library == "libjpeg_turbo" else path.touch()
        archive = archives / pin["file"]
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(top, arcname=top.name)
        source_pins[library] = {**pin, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                                "targets": dict.fromkeys(names[library], old)}
        for name in names[library]:
            path = site / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"abc")
            files[path.name] = name
    cmake_wheel = archives / deps["tools"]["cmake"]["file"]
    with zipfile.ZipFile(cmake_wheel, "w") as wheel:
        info = zipfile.ZipInfo("cmake/data/bin/cmake")
        info.external_attr = 0o100755 << 16
        wheel.writestr(info, b"fake cmake")
    tools = {"cmake": {**deps["tools"]["cmake"], "sha256": hashlib.sha256(cmake_wheel.read_bytes()).hexdigest()}}
    for package, libraries in (("pillow-13.0.0", ("brotli", "libjpeg_turbo")), ("opencv_python-5.1.0.95", ("openssl",)),
                               ("opencv_python_headless-5.1.0.95", ("openssl",))):
        record = site / f"{package}.dist-info" / "RECORD"
        record.parent.mkdir()
        record.write_text("".join(f"{name},sha256=old,3\n" for library in libraries for name in names[library]))

    # Track the install names emitted by the compiler and edited by install_name_tool.
    linker_ids = {}
    ssl_dependency = "/var/empty/lib/libcrypto.4.dylib"
    decoder_dependency = None
    compilation = []
    cmake_runs = []
    pillow_runs = []

    def build_command(command, *, check, cwd=None, **kwargs):
        nonlocal decoder_dependency, ssl_dependency
        if command[0] == sys.executable:
            pillow_runs.append(command)
            return subprocess.CompletedProcess(
                command, 0, '{"pillow_reports_version": "3.2.0", "mean_differences": {"(b) baseline 4:2:0 JPEG": 0.5}}\n', "")
        assert check or command[:2] == ["codesign", "--verify"]
        if Path(command[0]).name == "cmake":
            cmake_runs.append(command)
            assert Path(command[0]).is_file() and os.access(command[0], os.X_OK)
            if "-B" in command:
                Path(command[command.index("-B") + 1]).mkdir()
            if "--build" in command:
                tree = Path(command[command.index("--build") + 1])
                (tree / "libjpeg.62.4.0.dylib").write_bytes(jpeg_bytes)
                compilation.append("libjpeg")
        elif command[0] == "clang":
            path = Path(command[command.index("-o") + 1])
            assert path.parent.is_dir()
            assert any(Path(arg).is_file() and arg.endswith(".c") for arg in command)
            linker_ids[path] = command[command.index("-install_name") + 1]
            if path.name.startswith("libbrotlidec"):
                decoder_dependency = linker_ids[Path(command[-1])]
            path.write_bytes(b"hello")
            compilation.append(path.name)
        elif command[0] == "make":
            for name in ("libssl.4.dylib", "libcrypto.4.dylib"):
                (cwd / name).write_bytes(b"hello")
            compilation.append("openssl")
        elif command[0] == "install_name_tool":
            path = Path(command[-1])
            linker_ids[path] = command[2]
            if "-change" in command:
                assert command[command.index("-change") + 1] == ssl_dependency
                ssl_dependency = command[command.index("-change") + 2]
        return subprocess.CompletedProcess(command, 0)

    def fake_otool(command, *, text, **kwargs):
        if command[0] == "cc":
            return "Apple clang version 21.0.0 (fixture)\nTarget: arm64-apple-darwin\n"
        if command[0] == "xcrun":
            return "27.2\n"
        if command[0] == "nm":
            return ("0000000000001000 T _jpeg_CreateCompress\n0000000000002000 t _jsimd_idct_neon\n"
                    if command[1] != "-gU" else "0000000000001000 T _jpeg_CreateCompress\n")
        flag, path = command[3:]
        path = Path(path)
        relative = files[path.name]
        package = relative.split("/")[0]
        id_default = f"/DLC/{relative}"
        if path.read_bytes() != b"abc" and path not in linker_ids:
            id_default = f"/var/empty/lib/{path.name}"
        dep = {
            "libbrotlidec.1.2.0.dylib": "@loader_path/libbrotlicommon.1.2.0.dylib",
            "libssl.4.dylib": "@loader_path/libcrypto.4.dylib",
        }.get(path.name)
        if path.read_bytes() != b"abc":
            if path.name.startswith("libbrotlidec"):
                dep = decoder_dependency
            if path.name.startswith("libssl"):
                dep = ssl_dependency
        output = otool_output(flag, path, minos="11.0" if package == "PIL" else "15.0",
                              install_name=linker_ids.get(path, id_default), dependency=dep)
        return output if dep is not None else "".join(line for line in output.splitlines(keepends=True)
                                                       if not line.startswith("\tNone "))

    monkeypatch.setattr(subprocess, "run", build_command)
    monkeypatch.setattr(subprocess, "check_output", fake_otool)

    def get_version(selector):
        return {
            0: b"OpenSSL 4.1.1",
            4: b'OPENSSLDIR: "/var/empty"',
            8: b'MODULESDIR: "/var/empty/lib/ossl-modules"',
        }[selector]

    monkeypatch.setattr(ctypes, "CDLL", lambda _: SimpleNamespace(OpenSSL_version=get_version))
    corrupted = {name: dict(pin) for name, pin in source_pins.items()}
    corrupted["openssl"]["sha256"] = "0" * 64
    with pytest.raises(SystemExit, match=r"openssl-4\.1\.1\.tar\.gz: sha256"):
        swaps.apply_swaps(site, archives, corrupted, report, tools)
    assert compilation == []
    assert not report.exists()
    with pytest.raises(SystemExit, match=r"libjpeg-turbo-3\.2\.1\.tar\.gz: sha256"):
        swaps.apply_swaps(site, archives, {**source_pins, "libjpeg_turbo": {**source_pins["libjpeg_turbo"], "sha256": "0" * 64}},
                          report, tools)
    with pytest.raises(SystemExit, match=r"cmake-4\.5\.1.*\.whl: sha256"):
        swaps.apply_swaps(site, archives, source_pins, report, {"cmake": {**tools["cmake"], "sha256": "0" * 64}})
    with pytest.raises(SystemExit, match="pinned cmake tool"):
        swaps.apply_swaps(site, archives, source_pins, report)
    wrong = site / "PIL/.dylibs/libjpeg.62.4.0.dylib"
    wrong.write_bytes(b"another wheel")
    with pytest.raises(SystemExit, match=r"PIL/\.dylibs/libjpeg\.62\.4\.0\.dylib: the wheel changed"):
        swaps.apply_swaps(site, archives, source_pins, report, tools)
    wrong.write_bytes(b"abc")
    assert compilation == []
    assert not report.exists()
    swaps.apply_swaps(site, archives, source_pins, report, tools)
    assert compilation == ["libbrotlicommon.1.2.0.dylib", "libbrotlidec.1.2.0.dylib", "openssl", "libjpeg"]
    # CMake ran from a temporary folder outside the runtime, and the folder is gone.
    folders = {Path(command[0]).parents[3] for command in cmake_runs}
    assert len(folders) == 1 and len(cmake_runs) == 2
    [folder] = folders
    assert not folder.exists()
    assert not folder.is_relative_to(site) and not any(site.rglob("cmake*"))
    data = json.loads(report.read_bytes())
    assert [entry["library"] for entry in data] == ["brotli", "openssl", "libjpeg-turbo"]
    assert data[0]["records"] == ["pillow-13.0.0.dist-info/RECORD"]
    assert data[2]["records"] == ["pillow-13.0.0.dist-info/RECORD"]
    assert data[2]["undo_when"] == "Pillow ships a wheel with libjpeg-turbo 3.2.1 or later"
    assert data[2]["version"] == "3.2.1" and data[2]["tag"] == "3.2.1"
    assert data[2]["commit"] == "7b4993786d856cbccabfc0ed2f923ba000e326cc"
    assert data[2]["version_string"] == "libjpeg-turbo version 3.2.1 (build 20261027)"
    assert data[2]["compatibility_version"] == "1.0.0" and data[2]["exports_added"] == []
    assert data[2]["neon_symbols"] == 1
    assert data[2]["build_tool"] == {
        "name": "cmake", "version": "4.5.1", "file": "cmake-4.5.1-py3-none-macosx_10_10_universal2.whl",
        "sha256": tools["cmake"]["sha256"],
    }
    assert data[2]["configure_options"] == REQUIRED_CONFIGURE_OPTIONS + [
        "-DCMAKE_SHARED_LINKER_FLAGS=-Wl,-headerpad_max_install_names", "-DBUILD=20261027"]
    assert data[2]["licence_files"] == {
        name: {"path": f"libjpeg-turbo-3.2.1/{name}",
               "sha256": hashlib.sha256(f"libjpeg_turbo {name}".encode()).hexdigest(),
               "copy": f"licences/libjpeg-turbo-3.2.1/{name}",
               "copy_sha256": hashlib.sha256(f"libjpeg_turbo {name}".encode()).hexdigest()}
        for name in ("LICENSE.md", "README.ijg")
    }
    for name in ("LICENSE.md", "README.ijg"):
        assert (tmp_path / "licences/libjpeg-turbo-3.2.1" / name).read_bytes() == f"libjpeg_turbo {name}".encode()
    assert not list((tmp_path / "rt").rglob("LICENSE.md")) and not list((tmp_path / "rt").rglob("README.ijg"))
    assert data[2]["compiler"] == "Apple clang version 21.0.0 (fixture)" and data[2]["sdk_version"] == "27.2"
    assert data[2]["build_environment"] == ["HOME", "PATH"]
    assert data[2]["rpaths_before"] == [] and data[2]["rpaths_after"] == []
    assert data[2]["pillow_reports_version"] == "3.2.0"
    assert data[2]["pillow_mean_differences"] == {"(b) baseline 4:2:0 JPEG": 0.5}
    assert "pillow_reports_version" not in data[0] and "build_tool" not in data[1]
    # The Pillow check ran once, after the libjpeg swap, in a fresh isolated interpreter.
    assert [command[:3] for command in pillow_runs] == [[sys.executable, "-I", "-B"]]
    assert pillow_runs[0][-4:] == [str(site), "PIL/.dylibs/libjpeg.62.4.0.dylib",
                                   hashlib.sha256(jpeg_bytes).hexdigest(), "2.0"]
    assert compilation[-1] == "libjpeg"
    assert data[1]["records"] == ["opencv_python-5.1.0.95.dist-info/RECORD",
                                  "opencv_python_headless-5.1.0.95.dist-info/RECORD"]
    assert data[1]["OPENSSLDIR"] == "/var/empty"
    assert data[1]["MODULESDIR"] == "/var/empty/lib/ossl-modules"
    assert data[1]["ca_store_note"] == (
        "no default CA store; nothing in the agent or the Mac driver uses OpenCV or FFmpeg for network access "
        "(vLLM fetches media with its own client)"
    )
    for entry in data:
        assert entry["release_signature"] == "none"
        assert set(entry["files"]) == set(names[entry["library"].replace("-", "_")])
        for name, record in entry["files"].items():
            assert record["old_sha256"] == old
            assert record["new_sha256"] == (hashlib.sha256(jpeg_bytes).hexdigest() if "libjpeg" in name else new)
            assert record["install_name"] == f"/DLC/{name}"
            assert record["dependencies_before"] == record["dependencies_after"]
    with capsys.disabled():
        print(f"FIXTURE NATIVE SWAPS {report.read_text().strip()}")


def test_libjpeg_turbo_and_cmake_pins_equal_the_reviewed_releases():
    deps = json.loads((MAC / "deps.json").read_text())
    assert deps["sources"]["libjpeg_turbo"] == {
        "file": "libjpeg-turbo-3.2.1.tar.gz",
        "asset": "libjpeg-turbo-3.2.1.tar.gz",
        "url": "https://github.com/libjpeg-turbo/libjpeg-turbo/releases/download/3.2.1/libjpeg-turbo-3.2.1.tar.gz",
        "sha256": "c27ad72a68da151177929aa969ae773a2da5ac2af9ce946079314fdac8cece7f",
        "version": "3.2.1",
        "tag": "3.2.1",
        "commit": "7b4993786d856cbccabfc0ed2f923ba000e326cc",
        "build": "20261027",
        "targets": {
            "PIL/.dylibs/libjpeg.62.4.0.dylib": "172444d18ef193c128e3f9f4323e9d22b0d824b8172a1389ecd048b279280629",
        },
        "undo_when": "Pillow ships a wheel with libjpeg-turbo 3.2.1 or later",
    }
    cmake = deps["tools"]["cmake"]
    assert set(deps["tools"]) == {"cmake"}
    assert cmake["file"] == cmake["asset"] == "cmake-4.5.1-py3-none-macosx_10_10_universal2.whl"
    assert cmake["url"] == (
        "https://files.pythonhosted.org/packages/f2/d5/aff5921cd3d6aaedac40498690de967c324445c031084f4f0f3bd7acfc77/"
        "cmake-4.5.1-py3-none-macosx_10_10_universal2.whl"
    )
    assert cmake["sha256"] == "0186dbbe478778bf84be5285ae3ed7efdf16cd7956aa10b150b52d3d3846c853"
    assert cmake["version"] == "4.5.1"
    assert cmake["binary"] == "cmake/data/bin/cmake"
    assert "tools" in deps["note"] and "CMake" in deps["note"]


def test_fetch_takes_the_tools_kind_like_the_others(tmp_path):
    fetcher = load_module("fetch_deps")
    source = tmp_path / "source"
    source.mkdir()
    (source / "cmake.whl").write_bytes(b"cmake")
    pins = {"wheels": [], "repository": "example/runtime", "release_tag": "archives", "sources": {},
            "tools": {"cmake": {"file": "cmake.whl", "asset": "cmake.whl", "sha256": hashlib.sha256(b"cmake").hexdigest()}}}
    dest = tmp_path / "dest"
    fetcher.fetch(dest, source=source, pins=pins)
    assert (dest / "cmake.whl").read_bytes() == b"cmake"
    (source / "cmake.whl").write_bytes(b"changed")
    (dest / "cmake.whl").unlink()
    with pytest.raises(SystemExit, match=r"cmake\.whl: sha256 .* refusing it"):
        fetcher.fetch(dest, source=source, pins=pins)
    assert not (dest / "cmake.whl").exists()


def test_libjpeg_target_with_another_sha256_is_refused_with_the_file_named(tmp_path):
    swaps = load_module("native_swaps")
    pin = json.loads((MAC / "deps.json").read_text())["sources"]["libjpeg_turbo"]
    name = "PIL/.dylibs/libjpeg.62.4.0.dylib"
    target = tmp_path / name
    target.parent.mkdir(parents=True)
    target.write_bytes(b"another Pillow wheel")
    with pytest.raises(SystemExit, match=r"PIL/\.dylibs/libjpeg\.62\.4\.0\.dylib: the wheel changed"):
        swaps.check_originals(tmp_path, pin["targets"])


def make_wheel(path, members):
    import zipfile

    with zipfile.ZipFile(path, "w") as wheel:
        for name, data, mode in members:
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            wheel.writestr(info, data)
    return {"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "binary": "cmake/data/bin/cmake"}


def test_cmake_wheel_unpacks_with_execute_bits_outside_the_runtime_and_is_deleted(tmp_path):
    swaps = load_module("native_swaps")
    pin = make_wheel(tmp_path / "cmake.whl", [
        ("cmake/data/bin/cmake", b"#!fake", 0o100755),
        ("cmake/data/share/cmake-4.5/Modules/Foo.cmake", b"set(A 1)", 0o100644),
        ("cmake-4.5.1.dist-info/METADATA", b"Name: cmake", 0o100644),
    ])
    site = tmp_path / "runtime" / "venv" / "site"
    site.mkdir(parents=True)
    work = tmp_path / "build"
    work.mkdir()
    with swaps.cmake_tool(tmp_path, pin, site, work) as cmake:
        folder = cmake.parents[3]
        assert cmake.name == "cmake" and os.access(cmake, os.X_OK)
        assert not os.access(folder / "cmake/data/share/cmake-4.5/Modules/Foo.cmake", os.X_OK)
        assert not (folder / "cmake-4.5.1.dist-info").exists()
        assert not folder.is_relative_to(tmp_path / "runtime")
    assert not folder.exists()
    assert list(work.iterdir()) == []
    assert list((tmp_path / "runtime").rglob("*")) == [tmp_path / "runtime/venv", site]


def test_cmake_folder_inside_the_runtime_is_refused(tmp_path):
    swaps = load_module("native_swaps")
    pin = make_wheel(tmp_path / "cmake.whl", [("cmake/data/bin/cmake", b"#!fake", 0o100755)])
    site = tmp_path / "runtime" / "site"
    site.mkdir(parents=True)
    with pytest.raises(SystemExit, match="outside the runtime"):
        with swaps.cmake_tool(tmp_path, pin, site, site):
            pytest.fail("CMake was unpacked inside the runtime")
    assert list(site.iterdir()) == []


def test_cmake_wheel_with_another_sha256_is_refused_before_unpacking(tmp_path):
    swaps = load_module("native_swaps")
    pin = make_wheel(tmp_path / "cmake.whl", [("cmake/data/bin/cmake", b"#!fake", 0o100755)])
    dest = tmp_path / "unpacked"
    with pytest.raises(SystemExit, match=r"cmake\.whl: sha256 .*refusing it"):
        swaps.unpack_cmake(tmp_path, {**pin, "sha256": "0" * 64}, dest)
    assert not dest.exists()


@pytest.mark.parametrize("member", [
    ("../outside", b"x", 0o100644),
    ("/abs/outside", b"x", 0o100644),
    ("cmake/data/bin/link", b"cmake", 0o120755),
], ids=["parent", "absolute", "symlink"])
def test_cmake_wheel_members_outside_the_folder_or_links_are_refused(tmp_path, member):
    swaps = load_module("native_swaps")
    pin = make_wheel(tmp_path / "cmake.whl", [("cmake/data/bin/cmake", b"#!fake", 0o100755), member])
    with pytest.raises(SystemExit):
        swaps.unpack_cmake(tmp_path, pin, tmp_path / "unpacked")
    assert not (tmp_path / "outside").exists()


JPEG_EXPORTS = ("_jpeg_CreateCompress", "_jpeg_CreateDecompress", "_jpeg_read_header")
JPEG_ID = "/DLC/PIL/.dylibs/libjpeg.62.4.0.dylib"
JPEG_VERSION_BYTES = b"\x00libjpeg-turbo version 3.2.1 (build 20261027)\x00"
JPEG_PIN = {"version": "3.2.1", "build": "20261027"}


def libjpeg_fixture(tmp_path, monkeypatch, *, compatibility="62.0.0", current="62.4.0", exports=JPEG_EXPORTS,
                    neon=("_jsimd_h2v2_merged_upsample_neon",), version_bytes=JPEG_VERSION_BYTES,
                    neon_kind="t", export_kind="T", sdk_fails=False, with_original=True):
    """A fake CMake runner and fake otool/nm/cc/xcrun output for building the libjpeg swap."""
    swaps = load_module("native_swaps")
    source = tmp_path / "libjpeg-turbo-3.2.1"
    source.mkdir()
    (source / "LICENSE.md").write_bytes(b"licence")
    (source / "README.ijg").write_bytes(b"readme")
    original = tmp_path / "site" / "PIL" / ".dylibs" / "libjpeg.62.4.0.dylib"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"original libjpeg-turbo version 3.2.0 (build 20261016)")
    built = tmp_path / "built"
    built.mkdir()
    sdk = tmp_path / "sdk"
    sdk.mkdir()
    (sdk / "SDKSettings.json").write_text('{"Version": "26.9"}')
    cmake = tmp_path / "cmake-tool" / "cmake"
    commands = []

    def run(command, *, check, env=None, cwd=None):
        assert check
        commands.append((command, env))
        if command[0] == str(cmake) and "-B" in command:
            Path(command[command.index("-B") + 1]).mkdir()
        if command[0] == str(cmake) and "--build" in command:
            (Path(command[command.index("--build") + 1]) / "libjpeg.62.4.0.dylib").write_bytes(version_bytes)

    def check_output(command, *, text, env=None, stderr=None):
        if command[0] == "cc":
            return "Apple clang version 21.0.0 (fixture)\nTarget: arm64-apple-darwin\n"
        if command[0] == "xcrun":
            if command[1] == "--show-sdk-version":
                if sdk_fails:
                    raise subprocess.CalledProcessError(1, command)
                return "27.2\n"
            return f"{sdk}\n"
        if command[0] == "nm":
            flags, path = command[1:-1], Path(command[-1])
            names = list(JPEG_EXPORTS) if path == original else list(exports)
            kind = "T" if path == original else export_kind
            lines = [f"0000000000001000 {kind} {name}" for name in names]
            if path != original and flags != ["-gU"]:
                lines += [f"0000000000009000 {neon_kind} {name}" for name in neon]
                lines.append("0000000000009100 t _jsimd_not_a_vector_function")
            return "\n".join(lines) + "\n"
        flag, path = command[3:]
        output = otool_output(flag, path, install_name=JPEG_ID if Path(path) == original else "@rpath/libjpeg.62.dylib",
                              dependency="/usr/lib/libSystem.B.dylib")
        numbers = ("62.0.0", "62.4.0") if Path(path) == original else (compatibility, current)
        output = output.replace("compatibility version 1.0.0, current version 1.2.0",
                                f"compatibility version {numbers[0]}, current version {numbers[1]}", 1)
        if flag == "-l" and Path(path) == original:
            output += "Load command 9\n          cmd LC_RPATH\n      cmdsize 48\n         path /ci/build/lib (offset 12)\n"
        return output

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "check_output", check_output)
    return swaps, source, built, original if with_original else None, cmake, commands


CMAKE_TOOL = {"version": "4.5.1", "file": "cmake-4.5.1.whl", "sha256": "a" * 64}
REQUIRED_CONFIGURE_OPTIONS = [
    "-DCMAKE_BUILD_TYPE=Release", "-DENABLE_SHARED=1", "-DENABLE_STATIC=0", "-DWITH_TURBOJPEG=0",
    "-DWITH_JPEG7=0", "-DWITH_JPEG8=0", "-DWITH_SIMD=1", "-DREQUIRE_SIMD=1",
    "-DCMAKE_OSX_ARCHITECTURES=arm64", "-DCMAKE_OSX_DEPLOYMENT_TARGET=11.0",
]
ALL_CONFIGURE_OPTIONS = [*REQUIRED_CONFIGURE_OPTIONS, "-DCMAKE_SHARED_LINKER_FLAGS=-Wl,-headerpad_max_install_names",
                         "-DBUILD=20261027"]


def test_build_libjpeg_turbo_configures_out_of_tree_with_every_option_and_keeps_the_identity(tmp_path, monkeypatch):
    swaps, source, built, original, cmake, commands = libjpeg_fixture(
        tmp_path, monkeypatch, exports=(*JPEG_EXPORTS, "_jpeg_new_function"),
    )
    details = swaps.build_libjpeg_turbo(source, built, original, cmake, JPEG_PIN, CMAKE_TOOL)
    tree = built.parent / "cmake-built"
    configure, build, identity = commands
    assert configure[0][:5] == [str(cmake), "-S", str(source), "-B", str(tree)]
    assert tree != source and not tree.is_relative_to(source)
    for option in REQUIRED_CONFIGURE_OPTIONS + ["-DBUILD=20261027"]:
        assert option in configure[0], option
    assert len(set(configure[0])) == len(configure[0])
    # A minimal environment: nothing is inherited but PATH and HOME.
    environment = {"PATH": f"{cmake.parent}:/usr/bin:/bin", "HOME": str(built.parent)}
    assert configure[1] == build[1] == identity[1] == environment
    assert build[0] == [str(cmake), "--build", str(tree), "--target", "jpeg", "--parallel", str(os.cpu_count() or 1)]
    assert identity[0] == ["install_name_tool", "-id", JPEG_ID, str(built / "libjpeg.62.4.0.dylib")]
    assert (built / "libjpeg.62.4.0.dylib").read_bytes() == JPEG_VERSION_BYTES
    assert details == {
        "compatibility_version": "62.0.0", "current_version": "62.4.0",
        "version_string": "libjpeg-turbo version 3.2.1 (build 20261027)",
        "exports_added": ["_jpeg_new_function"], "neon_symbols": 1,
        "build_tool": {"name": "cmake", "version": "4.5.1", "file": "cmake-4.5.1.whl", "sha256": "a" * 64},
        "configure_options": ALL_CONFIGURE_OPTIONS,
        "build_environment": ["HOME", "PATH"],
        "compiler": "Apple clang version 21.0.0 (fixture)",
        "sdk_version": "27.2", "sdk_version_source": "xcrun --show-sdk-version",
        "rpaths_before": ["/ci/build/lib"], "rpaths_after": [],
        "licence_files": {
            "LICENSE.md": {"path": "libjpeg-turbo-3.2.1/LICENSE.md", "sha256": hashlib.sha256(b"licence").hexdigest()},
            "README.ijg": {"path": "libjpeg-turbo-3.2.1/README.ijg", "sha256": hashlib.sha256(b"readme").hexdigest()},
        },
    }
    # The build copies no licence file anywhere.
    assert sorted(path.name for path in built.iterdir() if path.is_file()) == ["libjpeg.62.4.0.dylib"]


def test_build_libjpeg_turbo_reads_the_sdk_from_the_sdk_settings_when_xcrun_cannot_say(tmp_path, monkeypatch):
    swaps, source, built, original, cmake, _ = libjpeg_fixture(tmp_path, monkeypatch, sdk_fails=True)
    details = swaps.build_libjpeg_turbo(source, built, original, cmake, JPEG_PIN, CMAKE_TOOL)
    assert details["sdk_version"] == "26.9"
    assert details["sdk_version_source"] == "SDKSettings.json of xcrun --show-sdk-path"


@pytest.mark.parametrize(("change", "message"), [
    ({"compatibility": "63.0.0"}, r"libjpeg\.62\.4\.0\.dylib: compatibility version changed from '62\.0\.0' to '63\.0\.0'"),
    ({"current": "62.5.0"}, r"libjpeg\.62\.4\.0\.dylib: current version changed from '62\.4\.0' to '62\.5\.0'"),
    ({"exports": JPEG_EXPORTS[:-1]}, r"exports missing or changed in the new file: \['_jpeg_read_header \(T\)'\]"),
    ({"exports": (*JPEG_EXPORTS[:-1], "_jpeg_renamed")},
     r"exports missing or changed in the new file: \['_jpeg_read_header \(T\)'\]"),
    ({"export_kind": "S"}, r"exports missing or changed in the new file: \['_jpeg_CreateCompress \(T\)'"),
    ({"neon": ()}, r"libjpeg\.62\.4\.0\.dylib: the new file has no local jsimd_\*_neon symbol"),
    ({"neon_kind": "T"}, r"no local jsimd_\*_neon symbol"),
    ({"version_bytes": b"libjpeg-turbo version 3.2.0 (build 20261027)"},
     r"libjpeg\.62\.4\.0\.dylib: version string says libjpeg-turbo 3\.2\.0, expected 3\.2\.1"),
    ({"version_bytes": b"libjpeg-turbo version 3.2.10 (build 20261027)"}, r"says libjpeg-turbo 3\.2\.10"),
    ({"version_bytes": b"libjpeg-turbo version 3.2.1"}, r"says libjpeg-turbo none"),
    ({"version_bytes": b"no version string here"}, r"says libjpeg-turbo none"),
    ({"version_bytes": b"libjpeg-turbo version 3.2.1 (build 20261217)"},
     r"build string says 20261217, expected 20261027"),
], ids=["compatibility", "current", "export", "export-renamed", "export-type", "no-neon", "neon-not-local",
        "old-version", "longer-version", "no-build-anchor", "no-version", "other-build"])
def test_build_libjpeg_turbo_refuses_a_library_that_does_not_match(tmp_path, monkeypatch, change, message):
    swaps, source, built, original, cmake, _ = libjpeg_fixture(tmp_path, monkeypatch, **change)
    with pytest.raises(SystemExit, match=message):
        swaps.build_libjpeg_turbo(source, built, original, cmake, JPEG_PIN, CMAKE_TOOL)


@pytest.mark.parametrize("missing", ["LICENSE.md", "README.ijg"])
def test_build_libjpeg_turbo_refuses_an_archive_without_a_licence_file(tmp_path, monkeypatch, missing):
    swaps, source, built, original, cmake, commands = libjpeg_fixture(tmp_path, monkeypatch)
    (source / missing).unlink()
    with pytest.raises(SystemExit, match=rf"libjpeg-turbo-3\.2\.1: the archive has no {missing}"):
        swaps.build_libjpeg_turbo(source, built, original, cmake, JPEG_PIN, CMAKE_TOOL)
    assert commands == []


def test_licences_are_copied_byte_for_byte_outside_the_runtime_and_named_with_their_sha256(tmp_path):
    swaps = load_module("native_swaps")
    source = tmp_path / "libjpeg-turbo-3.2.1"
    source.mkdir()
    (source / "LICENSE.md").write_bytes(b"licence\r\n\x00")
    (source / "README.ijg").write_bytes(b"readme")
    licences = swaps.libjpeg_licence_files(source)
    out = tmp_path / "out" / "licences" / "libjpeg-turbo-3.2.1"
    out.parent.mkdir(parents=True)
    out.mkdir()
    (out / "stale").write_bytes(b"old")
    swaps.copy_licences(licences, source, out, tmp_path / "runtime")
    assert sorted(path.name for path in out.iterdir()) == ["LICENSE.md", "README.ijg"]
    assert (out / "LICENSE.md").read_bytes() == b"licence\r\n\x00"
    assert licences["LICENSE.md"] == {
        "path": "libjpeg-turbo-3.2.1/LICENSE.md", "sha256": hashlib.sha256(b"licence\r\n\x00").hexdigest(),
        "copy": "licences/libjpeg-turbo-3.2.1/LICENSE.md", "copy_sha256": hashlib.sha256(b"licence\r\n\x00").hexdigest(),
    }
    runtime = tmp_path / "runtime"
    with pytest.raises(SystemExit, match="licence copies must lie outside the runtime"):
        swaps.copy_licences(licences, source, runtime / "licences" / "x", runtime)
    assert not (runtime / "licences").exists()


def test_standalone_build_runs_the_same_function_outside_any_runtime_and_prints_the_sha256(tmp_path, monkeypatch):
    import tarfile
    import zipfile

    swaps = load_module("native_swaps")
    top = tmp_path / "libjpeg-turbo-3.2.1"
    top.mkdir()
    (top / "CMakeLists.txt").touch()
    archive = tmp_path / "libjpeg-turbo-3.2.1.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(top, arcname=top.name)
    wheel = tmp_path / "cmake.whl"
    with zipfile.ZipFile(wheel, "w") as zipped:
        info = zipfile.ZipInfo("cmake/data/bin/cmake")
        info.external_attr = 0o100755 << 16
        zipped.writestr(info, b"fake")
    pins = {
        "sources": {"libjpeg_turbo": {**JPEG_PIN, "file": archive.name, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}},
        "tools": {"cmake": {**CMAKE_TOOL, "file": wheel.name, "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                            "binary": "cmake/data/bin/cmake"}},
    }
    calls = []

    def fake_build(source, built, original, cmake, pin, tool):
        calls.append((source.name, original, cmake.name, pin, tool["version"]))
        (built / "libjpeg.62.4.0.dylib").write_bytes(b"the built file")
        return {}

    monkeypatch.setattr(swaps, "build_libjpeg_turbo", fake_build)
    out = tmp_path / "out"
    assert swaps.build_libjpeg_standalone(archive, wheel, out, pins) == hashlib.sha256(b"the built file").hexdigest()
    assert calls == [("libjpeg-turbo-3.2.1", None, "cmake", pins["sources"]["libjpeg_turbo"], "4.5.1")]
    assert [path.name for path in out.iterdir()] == ["libjpeg.62.4.0.dylib"]
    archive.write_bytes(b"changed")
    with pytest.raises(SystemExit, match=r"libjpeg-turbo-3\.2\.1\.tar\.gz: sha256"):
        swaps.build_libjpeg_standalone(archive, wheel, tmp_path / "out2", pins)


def test_the_standalone_command_is_registered_with_the_three_arguments():
    run = subprocess.run([sys.executable, "-I", "-B", str(MAC / "native_swaps.py"), "build-libjpeg", "--help"],
                         capture_output=True, text=True, check=False)
    assert run.returncode == 0
    assert "archive" in run.stdout and "cmake_wheel" in run.stdout and "out_dir" in run.stdout


def test_build_libjpeg_turbo_without_an_original_uses_the_recorded_identity(tmp_path, monkeypatch):
    swaps, source, built, _, cmake, commands = libjpeg_fixture(tmp_path, monkeypatch, with_original=False)
    details = swaps.build_libjpeg_turbo(source, built, None, cmake, JPEG_PIN, CMAKE_TOOL)
    assert commands[2][0] == ["install_name_tool", "-id", JPEG_ID, str(built / "libjpeg.62.4.0.dylib")]
    assert details["rpaths_before"] is None and details["exports_added"] == []


def pillow_runner(monkeypatch, swaps, *, returncode=0, stdout=None, stderr="", raises=None):
    calls = []
    reply = '{"pillow_reports_version": "3.2.0", "mean_differences": {"(b) grayscale JPEG": 0.3}}\n'

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if raises:
            raise raises
        return subprocess.CompletedProcess(command, returncode, reply if stdout is None else stdout, stderr)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


TARGET = "PIL/.dylibs/libjpeg.62.4.0.dylib"


def test_pillow_check_runs_isolated_with_a_minimal_environment_a_timeout_and_the_site_first(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    calls = pillow_runner(monkeypatch, swaps)
    assert swaps.check_pillow(tmp_path, TARGET, "f" * 64) == {
        "pillow_reports_version": "3.2.0", "mean_differences": {"(b) grayscale JPEG": 0.3}}
    [(command, kwargs)] = calls
    assert command[:3] == [sys.executable, "-I", "-B"] and command[3] == "-c"
    assert command[-4:] == [str(tmp_path), TARGET, "f" * 64, "2.0"]
    assert set(kwargs["env"]) == {"PATH", "HOME", "PYTHONDONTWRITEBYTECODE"}
    assert kwargs["env"]["PATH"] == "/usr/bin:/bin" and kwargs["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
    assert not Path(kwargs["env"]["HOME"]).is_relative_to(tmp_path)
    assert kwargs["timeout"] == 120
    script = command[4]
    assert "sys.path.insert(0, site)" in script
    for step in ("(a) loaded libjpeg image", "(b) baseline 4:2:0 JPEG", "(b) baseline 4:4:4 JPEG",
                 "(b) progressive 4:2:0 JPEG", "(b) progressive 4:4:4 JPEG", "(b) grayscale JPEG",
                 "(b) draft() at half size"):
        assert step in script


def test_pillow_check_reads_the_result_from_the_last_line_of_the_output(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    pillow_runner(monkeypatch, swaps, stdout='a noise line\n{"pillow_reports_version": "3.2.0", "mean_differences": {}}\n')
    assert swaps.check_pillow(tmp_path, TARGET, "f" * 64)["pillow_reports_version"] == "3.2.0"


@pytest.mark.parametrize("step", ["(a) loaded libjpeg image", "(b) baseline 4:2:0 JPEG", "(b) progressive 4:4:4 JPEG",
                                  "(b) grayscale JPEG", "(b) draft() at half size"])
def test_pillow_check_refuses_a_failed_step_and_names_it(tmp_path, monkeypatch, step):
    swaps = load_module("native_swaps")
    pillow_runner(monkeypatch, swaps, returncode=1, stderr=f"{step}: fixture failure\n")
    with pytest.raises(SystemExit, match=rf"Pillow check, step {re.escape(step)}: fixture failure"):
        swaps.check_pillow(tmp_path, TARGET, "f" * 64)


def test_pillow_check_refuses_output_without_a_result_and_a_timeout(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    pillow_runner(monkeypatch, swaps, stdout="")
    with pytest.raises(SystemExit, match="Pillow check, step report"):
        swaps.check_pillow(tmp_path, TARGET, "f" * 64)
    pillow_runner(monkeypatch, swaps, raises=subprocess.TimeoutExpired("python", 120))
    with pytest.raises(SystemExit, match=r"Pillow check, step timeout: no answer within 120 s"):
        swaps.check_pillow(tmp_path, TARGET, "f" * 64)


FAKE_IMAGE = """
FAULT = open(__file__.rsplit("/", 1)[0] + "/fault.txt").read().strip()
BOX = 4


def nearest(data, channels, size, new):
    (w, h), (nw, nh) = size, new
    out = bytearray()
    for y in range(nh):
        for x in range(nw):
            i = ((y * h // nh) * w + (x * w // nw)) * channels
            out += data[i:i + channels]
    return bytes(out)


class Img:
    def __init__(self, size, mode, data, loaded=True):
        self.size, self.mode, self.data, self.loaded = size, mode, data, loaded

    @property
    def channels(self):
        return 1 if self.mode == "L" else 3

    def tobytes(self):
        if not self.loaded:
            raise RuntimeError("image is not loaded")
        return self.data

    def load(self):
        self.loaded = True

    def convert(self, mode):
        if mode == self.mode:
            return self
        return Img(self.size, "L", bytes(sum(self.data[i:i + 3]) // 3 for i in range(0, len(self.data), 3)))

    def resize(self, size, resample=0):
        return Img(size, self.mode, nearest(self.data, self.channels, self.size, size))

    def save(self, fp, fmt, quality=0, subsampling=None, progressive=None):
        if FAULT == "baseline" and progressive is False:
            raise OSError("fixture encoder failure")
        if FAULT == "progressive" and progressive is True:
            raise OSError("fixture encoder failure")
        fp.write(f"{self.mode} {self.size[0]} {self.size[1]} ".encode() + self.data)

    def draft(self, mode, size):
        if FAULT == "nodraft":
            return
        self.data = nearest(self.data, self.channels, self.size, size)
        self.size = size


def frombytes(mode, size, data):
    return Img(size, mode, bytes(data))


def open(fp):
    mode, width, height, data = fp.read().split(b" ", 3)
    mode, width, height = mode.decode(), int(width), int(height)
    if FAULT == "gray" and mode == "L":
        mode = "RGB"
    if FAULT == "size":
        width = 1
    if FAULT == "flat":
        data = b"\\x80" * len(data)
    return Img((width, height), mode, data, loaded=False)
"""


def fake_pillow_site(tmp_path, *, fault="none", load="swapped"):
    import sysconfig

    library = Path(sysconfig.get_config_var("LIBDIR") or "") / (sysconfig.get_config_var("LDLIBRARY") or "-")
    if not library.is_file():
        pytest.skip("no Python shared library to stand in for libjpeg")
    site = tmp_path / "site"
    (site / "PIL" / ".dylibs").mkdir(parents=True)
    (site / "other").mkdir()
    shutil.copyfile(library, site / "PIL/.dylibs/libjpeg.62.4.0.dylib")
    shutil.copyfile(library, site / "other/libjpeg.62.4.0.dylib")
    shutil.copyfile(library, site / "other/libjpeg.8.dylib")
    loads = {"swapped": ["PIL/.dylibs/libjpeg.62.4.0.dylib"], "other": ["other/libjpeg.62.4.0.dylib"],
             "both": ["PIL/.dylibs/libjpeg.62.4.0.dylib", "other/libjpeg.62.4.0.dylib"],
             "second": ["PIL/.dylibs/libjpeg.62.4.0.dylib", "other/libjpeg.8.dylib"],
             "elsewhere": ["PIL/.dylibs/libjpeg.62.4.0.dylib"], "none": []}[load]
    loader = "import ctypes, os\nbase = os.path.dirname(os.path.dirname(__file__))\n" + "".join(
        f"ctypes.CDLL(os.path.join(base, {name!r}))\n" for name in loads)
    if load == "elsewhere":
        loader += "__file__ = '/nowhere/PIL/__init__.py'\n"
    (site / "PIL/__init__.py").write_text(loader)
    (site / "PIL/Image.py").write_text(FAKE_IMAGE)
    (site / "PIL/features.py").write_text("def version(name):\n    assert name == 'libjpeg_turbo'\n    return '3.2.0'\n")
    (site / "PIL/fault.txt").write_text(fault)
    return site


def listing(site):
    return sorted(path.relative_to(site).as_posix() for path in site.rglob("*"))


def site_sha256(site):
    return hashlib.sha256((site / TARGET).read_bytes()).hexdigest()


@needs_dyld
def test_the_pillow_check_script_passes_for_the_swapped_file_and_records_what_pillow_reports(tmp_path):
    swaps = load_module("native_swaps")
    site = fake_pillow_site(tmp_path)
    before = listing(site)
    result = swaps.check_pillow(site, TARGET, site_sha256(site))
    assert result["pillow_reports_version"] == "3.2.0"
    assert set(result["mean_differences"]) == {
        "(b) baseline 4:2:0 JPEG", "(b) baseline 4:4:4 JPEG", "(b) progressive 4:2:0 JPEG",
        "(b) progressive 4:4:4 JPEG", "(b) grayscale JPEG", "(b) draft() at half size"}
    assert set(result["mean_differences"].values()) == {0.0}
    assert listing(site) == before


@needs_dyld
@pytest.mark.parametrize(("load", "fault", "step", "message"), [
    ("none", "none", "(a) loaded libjpeg image", "expected only"),
    ("other", "none", "(a) loaded libjpeg image", "expected only"),
    ("both", "none", "(a) loaded libjpeg image", "expected only"),
    ("second", "none", "(a) loaded libjpeg image", "expected only"),
    ("elsewhere", "none", "load Pillow", "not from the site"),
    ("swapped", "baseline", "(b) baseline 4:2:0 JPEG", "fixture encoder failure"),
    ("swapped", "progressive", "(b) progressive 4:2:0 JPEG", "fixture encoder failure"),
    ("swapped", "gray", "(b) grayscale JPEG", "came back as RGB"),
    ("swapped", "size", "(b) baseline 4:2:0 JPEG", "came back as"),
    ("swapped", "flat", "(b) baseline 4:2:0 JPEG", "mean absolute pixel difference"),
    ("swapped", "nodraft", "(b) draft() at half size", "came back as"),
], ids=["no-image", "other-file", "two-images", "second-name", "pillow-elsewhere", "baseline", "progressive",
        "grayscale", "size", "flat-decode", "draft"])
def test_the_pillow_check_script_refuses_each_failure_and_names_the_step(tmp_path, load, fault, step, message):
    swaps = load_module("native_swaps")
    site = fake_pillow_site(tmp_path, fault=fault, load=load)
    before = listing(site)
    with pytest.raises(SystemExit, match=rf"Pillow check, step {re.escape(step)}: .*{message}"):
        swaps.check_pillow(site, TARGET, site_sha256(site))
    assert listing(site) == before


@needs_dyld
def test_the_pillow_check_refuses_the_old_file_because_its_sha256_is_not_the_swapped_files(tmp_path):
    """Run before the swap, the check sees the old bytes and must fail."""
    swaps = load_module("native_swaps")
    site = fake_pillow_site(tmp_path)
    new_sha256 = hashlib.sha256(b"the swapped file").hexdigest()
    with pytest.raises(SystemExit, match=r"Pillow check, step \(a\) loaded libjpeg image: sha256 .* is not the swapped file's"):
        swaps.check_pillow(site, TARGET, new_sha256)


def test_the_pillow_check_script_refuses_pillow_that_does_not_load_from_the_site(tmp_path):
    swaps = load_module("native_swaps")
    (tmp_path / "PIL").mkdir()
    (tmp_path / "PIL" / "__init__.py").write_text("")
    with pytest.raises(SystemExit, match="Pillow check, step load Pillow"):
        swaps.check_pillow(tmp_path, TARGET, "f" * 64)
    assert sorted(path.name for path in tmp_path.rglob("*")) == ["PIL", "__init__.py"]


def test_the_real_pillow_check_runs_on_a_copy_of_a_built_tree_and_writes_nothing():
    import tempfile

    runtime = os.environ.get("FADEN_MAC_RUNTIME_TREE")
    if not runtime:
        pytest.skip("set FADEN_MAC_RUNTIME_TREE to a built Mac runtime")
    tree = Path(runtime).resolve()
    python = tree / "venv/bin/python"
    site = next((tree / "venv/lib").glob("python3.*/site-packages"))
    swaps = load_module("native_swaps")
    with tempfile.TemporaryDirectory() as work:
        copy = Path(work) / "site"
        copy.mkdir()
        shutil.copytree(site / "PIL", copy / "PIL", symlinks=True)
        before = listing(copy)
        # The check runs with the interpreter that runs the swaps; the runtime's own stands in for it here.
        real_executable = swaps.sys.executable
        swaps.sys.executable = str(python)
        try:
            result = swaps.check_pillow(copy, TARGET, site_sha256(copy))
        finally:
            swaps.sys.executable = real_executable
        assert re.fullmatch(r"\d+\.\d+\.\d+", result["pillow_reports_version"])
        assert len(result["mean_differences"]) == 6
        assert max(result["mean_differences"].values()) <= swaps.PILLOW_MAX_MEAN_DIFFERENCE
        assert listing(copy) == before


def light_apply(tmp_path, monkeypatch, *, installed=None, hook=None, report_in_runtime=False):
    """apply_swaps with the three builds and the swap replaced by fakes, to test what it checks around them."""
    import tarfile
    import zipfile

    swaps = load_module("native_swaps")
    deps = json.loads((MAC / "deps.json").read_text())
    runtime = tmp_path / "rt"
    site = runtime / "venv/lib/python3.12/site-packages"
    archives = tmp_path / "archives"
    archives.mkdir()
    out = runtime / "out" if report_in_runtime else tmp_path / "out"
    out.mkdir(parents=True)
    report = out / "native-swaps.json"
    names = {"brotli": "PIL/.dylibs/libbrotli.dylib", "openssl": "cv2/.dylibs/libssl.dylib",
             "libjpeg_turbo": TARGET}
    pins = {}
    for library, target in names.items():
        pin = deps["sources"][library]
        top = tmp_path / f"{library.replace('_', '-')}-{pin['version']}"
        top.mkdir()
        for name in ("LICENSE.md", "README.ijg") if library == "libjpeg_turbo" else ("file",):
            (top / name).write_text(f"{library} {name}")
        archive = archives / pin["file"]
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(top, arcname=top.name)
        (site / target).parent.mkdir(parents=True, exist_ok=True)
        (site / target).write_bytes(b"old")
        pins[library] = {**pin, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
                         "targets": {target: hashlib.sha256(b"old").hexdigest()}}
    cmake_wheel = archives / deps["tools"]["cmake"]["file"]
    with zipfile.ZipFile(cmake_wheel, "w") as wheel:
        for member, mode in (("cmake/data/bin/cmake", 0o100755), ("cmake/data/share/cmake-4.5/a.cmake", 0o100644)):
            info = zipfile.ZipInfo(member)
            info.external_attr = mode << 16
            wheel.writestr(info, b"fixture")
    tools = {"cmake": {**deps["tools"]["cmake"], "sha256": hashlib.sha256(cmake_wheel.read_bytes()).hexdigest()}}
    new_bytes = b"x libjpeg-turbo version 3.2.1 (build 20261027)"
    events = []
    pillow_calls = []

    def fake_build_libjpeg(source, built, original, cmake, pin, tool):
        events.append("build")
        (built / "libjpeg.62.4.0.dylib").write_bytes(new_bytes)
        if hook:
            hook(runtime, site)
        return {"licence_files": swaps.libjpeg_licence_files(source)}

    def fake_install(site_, built, expected, library, pin, undo):
        target = next(iter(expected))
        if library == "libjpeg-turbo":
            events.append("install")
            sha = hashlib.sha256(new_bytes).hexdigest()
            (site_ / target).write_bytes(installed if installed is not None else new_bytes)
        else:
            sha = hashlib.sha256(library.encode()).hexdigest()
        return {"library": library, "files": {target: {"new_sha256": sha}}}

    def fake_pillow(site_, target, new_sha256):
        events.append("pillow")
        pillow_calls.append((hashlib.sha256((site_ / target).read_bytes()).hexdigest(), new_sha256))
        return {"pillow_reports_version": "3.2.0", "mean_differences": {}}

    monkeypatch.setattr(swaps, "build_brotli", lambda *a, **k: None)
    monkeypatch.setattr(swaps, "build_openssl", lambda *a, **k: {})
    monkeypatch.setattr(swaps, "build_libjpeg_turbo", fake_build_libjpeg)
    monkeypatch.setattr(swaps, "install_swap", fake_install)
    monkeypatch.setattr(swaps, "check_pillow", fake_pillow)
    return swaps, site, archives, pins, report, tools, events, pillow_calls, runtime


def test_apply_checks_the_installed_file_and_runs_the_pillow_check_after_the_swap_on_its_bytes(tmp_path, monkeypatch):
    swaps, site, archives, pins, report, tools, events, pillow_calls, _ = light_apply(tmp_path, monkeypatch)
    swaps.apply_swaps(site, archives, pins, report, tools)
    assert events == ["build", "install", "pillow"]
    [(installed_sha256, expected_sha256)] = pillow_calls
    assert installed_sha256 == expected_sha256 == hashlib.sha256(
        b"x libjpeg-turbo version 3.2.1 (build 20261027)").hexdigest()


@pytest.mark.parametrize(("installed", "message"), [
    (b"x libjpeg-turbo version 3.2.0 (build 20261016)", "the installed file says libjpeg-turbo 3.2.0, expected 3.2.1"),
    (b"x libjpeg-turbo version 3.2.1", "the installed file says libjpeg-turbo none"),
    (b"y libjpeg-turbo version 3.2.1 (build 20261027)", "installed file's sha256 is not the swapped file's"),
], ids=["old-version", "no-build-anchor", "other-bytes"])
def test_apply_refuses_an_installed_file_that_is_not_the_swapped_one(tmp_path, monkeypatch, installed, message):
    swaps, site, archives, pins, report, tools, events, _, _ = light_apply(tmp_path, monkeypatch, installed=installed)
    with pytest.raises(SystemExit, match=message):
        swaps.apply_swaps(site, archives, pins, report, tools)
    assert "pillow" not in events and not report.exists()


def test_apply_refuses_a_cmake_wheel_member_or_a_new_cmake_path_under_the_runtime(tmp_path, monkeypatch):
    def member(runtime, site):
        (runtime / "cmake/data/bin").mkdir(parents=True)
        (runtime / "cmake/data/bin/cmake").write_bytes(b"x")

    swaps, site, archives, pins, report, tools, *_ = light_apply(tmp_path, monkeypatch, hook=member)
    with pytest.raises(SystemExit, match="a file of the CMake wheel lies under the runtime"):
        swaps.apply_swaps(site, archives, pins, report, tools)
    assert not report.exists()


def test_apply_refuses_a_new_path_with_cmake_in_its_name_but_not_one_that_was_there_before(tmp_path, monkeypatch):
    def new_path(runtime, site):
        (site / "somepkg").mkdir()
        (site / "somepkg" / "My-CMake-Cache.txt").write_bytes(b"x")

    swaps, site, archives, pins, report, tools, *_ = light_apply(tmp_path, monkeypatch, hook=new_path)
    (site / "torch/share/cmake").mkdir(parents=True)
    (site / "torch/share/cmake/TorchConfig.cmake").write_bytes(b"already shipped")
    with pytest.raises(SystemExit, match=r"My-CMake-Cache\.txt: a new path with cmake in its name lies under the runtime"):
        swaps.apply_swaps(site, archives, pins, report, tools)
    assert not report.exists()


def test_apply_accepts_a_runtime_whose_only_cmake_paths_were_there_before(tmp_path, monkeypatch):
    swaps, site, archives, pins, report, tools, *_ = light_apply(tmp_path, monkeypatch)
    (site / "torch/share/cmake").mkdir(parents=True)
    (site / "torch/share/cmake/TorchConfig.cmake").write_bytes(b"already shipped")
    swaps.apply_swaps(site, archives, pins, report, tools)
    assert [entry["library"] for entry in json.loads(report.read_text())] == ["brotli", "openssl", "libjpeg-turbo"]
    assert (tmp_path / "out/licences/libjpeg-turbo-3.2.1/LICENSE.md").read_bytes() == b"libjpeg_turbo LICENSE.md"


def test_apply_refuses_licence_copies_that_would_lie_under_the_runtime(tmp_path, monkeypatch):
    swaps, site, archives, pins, report, tools, *_ = light_apply(tmp_path, monkeypatch, report_in_runtime=True)
    with pytest.raises(SystemExit, match="licence copies must lie outside the runtime"):
        swaps.apply_swaps(site, archives, pins, report, tools)
    assert not list((tmp_path / "rt").rglob("LICENSE.md"))


def test_cmake_wheel_setuid_and_setgid_bits_are_stripped(tmp_path):
    swaps = load_module("native_swaps")
    pin = make_wheel(tmp_path / "cmake.whl", [
        ("cmake/data/bin/cmake", b"#!fake", 0o104755), ("cmake/data/bin/other", b"#!fake", 0o102755)])
    cmake = swaps.unpack_cmake(tmp_path, pin, tmp_path / "unpacked")
    for path in (cmake, cmake.with_name("other")):
        assert path.stat().st_mode & 0o6000 == 0 and os.access(path, os.X_OK)


def test_a_cmake_binary_that_is_not_executable_is_refused(tmp_path):
    swaps = load_module("native_swaps")
    pin = make_wheel(tmp_path / "cmake.whl", [("cmake/data/bin/cmake", b"#!fake", 0o100644)])
    with pytest.raises(SystemExit, match=r"cmake/data/bin/cmake is not an executable file"):
        swaps.unpack_cmake(tmp_path, pin, tmp_path / "unpacked")


def test_inventory_names_the_swapped_pillow_libjpeg_turbo_and_checks_it_in_the_file():
    inventory = json.loads((MAC / "native-libraries.json").read_text())["libraries"]
    [pillow] = [item for item in inventory if item["name"] == "libjpeg-turbo" and item["shipped_by"] == "pillow"]
    assert pillow["version"] == "3.2.1"
    assert pillow["osv"]["tag"] == "3.2.1"
    assert pillow["osv"]["tag_commit"] == "7b4993786d856cbccabfc0ed2f923ba000e326cc"
    assert pillow["osv"]["marker_tag"] == "2.0.4" and pillow["osv"]["marker_id"] == "CVE-2020-13790"
    assert "3.2.1" in pillow["version_source"] and "3.2.0" not in pillow["version_source"]
    check = pillow["version_check"]
    assert check["file"] == "venv/lib/python3.12/site-packages/PIL/.dylibs/libjpeg.62.4.0.dylib"
    pattern = re.compile(check["pattern"].encode())
    assert pattern.groups == 1
    assert pattern.search(b"\x00libjpeg-turbo version 3.2.1 (build 20261217)\x00")[1] == b"3.2.1"
    assert pattern.search(b"libjpeg-turbo version 3.2.1")is None
    others = {item["version"] for item in inventory if item["name"] == "libjpeg-turbo" and item is not pillow}
    assert others == {"3.1.3", "3.1.2"}


def test_built_runtime_loads_the_swapped_libraries():
    runtime = os.environ.get("FADEN_MAC_RUNTIME_TREE")
    if not runtime:
        pytest.skip("set FADEN_MAC_RUNTIME_TREE to a built Mac runtime")
    tree = Path(runtime).resolve()
    python = tree / "venv/bin/python"
    assert python.is_file(), f"missing runtime interpreter: {python}"

    check_libraries = """
import ctypes
import re
import sys
import sysconfig
from pathlib import Path

tree = Path(sys.argv[1])
assert Path(sys.prefix).resolve() == tree / "venv", sys.prefix
site = Path(sysconfig.get_path("purelib")).resolve()
assert site.is_relative_to(tree), site
brotli = site / "PIL/.dylibs/libbrotlidec.1.2.0.dylib"
openssl = site / "cv2/.dylibs/libcrypto.4.dylib"
for library in (brotli, openssl):
    assert library.is_file(), f"missing swapped library: {library}"
decoder = ctypes.CDLL(str(brotli))
crypto = ctypes.CDLL(str(openssl))

decoder.BrotliDecoderVersion.argtypes = []
decoder.BrotliDecoderVersion.restype = ctypes.c_uint32
version = decoder.BrotliDecoderVersion()
assert version == 0x01002001, f"expected Brotli 1.2.1, got {version:#x}"
crypto.OpenSSL_version.argtypes = [ctypes.c_int]
crypto.OpenSSL_version.restype = ctypes.c_char_p
version = crypto.OpenSSL_version(0)
assert version.split()[:2] == [b"OpenSSL", b"4.1.1"], version

jpeg = site / "PIL/.dylibs/libjpeg.62.4.0.dylib"
found = re.search(rb"libjpeg-turbo version (\\d+\\.\\d+\\.\\d+) \\(build", jpeg.read_bytes())
assert found and found[1] == b"3.2.1", f"expected libjpeg-turbo 3.2.1 in {jpeg}, got {found and found[1]}"

import io
from PIL import Image, ImageFile
ImageFile.MAXBLOCK = 1 << 26
photo = Image.linear_gradient("L").resize((257, 131)).convert("RGB")
for options in (
    {"progressive": False, "subsampling": 2}, {"progressive": False, "subsampling": 0},
    {"progressive": True, "subsampling": 2}, {"progressive": True, "subsampling": 0},
):
    data = io.BytesIO()
    photo.save(data, "JPEG", quality=85, **options)
    again = Image.open(io.BytesIO(data.getvalue()))
    assert again.format == "JPEG" and again.size == photo.size and again.mode == "RGB", options
    assert again.info.get("progressive", 0) == (1 if options["progressive"] else 0), options
    again.load()
gray = io.BytesIO()
photo.convert("L").save(gray, "JPEG", quality=85)
again = Image.open(io.BytesIO(gray.getvalue()))
assert again.mode == "L" and again.size == photo.size
again.load()
draft = Image.open(io.BytesIO(data.getvalue()))
draft.draft("RGB", (photo.width // 2, photo.height // 2))
assert draft.size == (129, 66), draft.size
draft.load()

if sys.argv[2]:
    from PIL import ImageFont

    glyph = ImageFont.truetype(sys.argv[2], size=20).getmask("A")
    assert glyph.getbbox(), "Pillow did not render a visible glyph from the WOFF2 font"
"""
    try:
        run = subprocess.run(
            [str(python), "-I", "-B", "-c", check_libraries, str(tree), os.environ.get("FADEN_WOFF2_FONT", "")],
            capture_output=True, text=True, check=False,
        )
    except OSError as exc:
        pytest.skip(f"cannot run the Mac runtime interpreter: {exc}")
    assert run.returncode == 0, run.stderr
    assert not list(tree.rglob("vllm-rs"))
    load_module("native_swaps").check_tree(tree)


def test_built_runtime_reports_a_dylib_load_error_as_failure(tmp_path, monkeypatch):
    python = tmp_path / "venv/bin/python"
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setenv("FADEN_MAC_RUNTIME_TREE", str(tmp_path))

    def failed_load(command, **kwargs):
        assert command[0] == str(python)
        return subprocess.CompletedProcess(command, 77, "", "fixture dylib could not load")

    monkeypatch.setattr(subprocess, "run", failed_load)
    try:
        with pytest.raises(AssertionError, match="fixture dylib could not load"):
            test_built_runtime_loads_the_swapped_libraries()
    except pytest.skip.Exception as exc:
        pytest.fail(f"the library load error was skipped: {exc}")


def _clang_dylib(tmp_path, name, rpaths, archs=("arm64",)):
    """A small signed dylib with the given LC_RPATH entries in every slice (lipo joins two slices)."""
    source = tmp_path / "one.c"
    source.write_text("int one(void) { return 1; }\n")
    parts = []
    for arch in archs:
        part = tmp_path / f"{name}.{arch}"
        flags = [f"-Wl,-rpath,{rpath}" for rpath in rpaths]
        subprocess.run(["clang", "-arch", arch, "-dynamiclib", "-o", str(part), str(source), *flags], check=True)
        parts.append(str(part))
    target = tmp_path / name
    if len(parts) == 1:
        shutil.move(parts[0], target)
    else:
        subprocess.run(["lipo", "-create", *parts, "-output", str(target)], check=True)
    return target


def _tree_with_record(tmp_path):
    runtime = tmp_path / "runtime"
    site = runtime / "venv" / "lib" / "python3.12" / "site-packages"
    (site / "pkg").mkdir(parents=True)
    (site / "pkg-1.0.dist-info").mkdir()
    return runtime, site


OUTSIDE = ["/tmp/zmq/lib", "/Users/runner/micromamba/envs/build/lib", "/opt/homebrew/Cellar/gcc@13/13.4.0/lib/gcc/13"]


def _signature_verifies(path):
    return subprocess.run(["codesign", "--verify", str(path)], capture_output=True).returncode == 0


@needs_clang
def test_strip_rpaths_removes_the_outside_paths_and_keeps_the_rest(tmp_path):
    import base64

    swaps = load_module("native_swaps")
    runtime, site = _tree_with_record(tmp_path)
    kept = ["/usr/lib", "@loader_path/lib", "@loader_path/../lib", "/System/Library/Frameworks"]
    target = site / "pkg" / "ext.dylib"
    shutil.copyfile(_clang_dylib(tmp_path, "built", [OUTSIDE[0], kept[0], OUTSIDE[1], kept[1], OUTSIDE[2], *kept[2:]]), target)
    untouched = site / "pkg" / "plain.dylib"
    shutil.copyfile(_clang_dylib(tmp_path, "plain", kept), untouched)
    untouched_sha = hashlib.sha256(untouched.read_bytes()).hexdigest()
    (site / "pkg" / "notes.txt").write_text("not a Mach-O file\n")
    old_sha = hashlib.sha256(target.read_bytes()).hexdigest()
    other_sha = base64.urlsafe_b64encode(hashlib.sha256(untouched.read_bytes()).digest()).decode().rstrip("=")
    record = site / "pkg-1.0.dist-info" / "RECORD"
    record.write_text(
        f"pkg/ext.dylib,sha256={base64.urlsafe_b64encode(bytes.fromhex(old_sha)).decode().rstrip('=')},{target.stat().st_size}\n"
        f"pkg/plain.dylib,sha256={other_sha},{untouched.stat().st_size}\n"
        "pkg-1.0.dist-info/RECORD,,\n"
    )
    target.chmod(0o555)
    report = tmp_path / "out" / "native-swaps.json"
    report.parent.mkdir()
    report.write_text(json.dumps([{"library": "earlier"}]))

    swaps.strip_rpaths(runtime, report, site)

    assert swaps.dylib_rpaths(target) == kept
    assert swaps.dylib_rpaths(untouched) == kept
    assert hashlib.sha256(untouched.read_bytes()).hexdigest() == untouched_sha
    assert _signature_verifies(target)
    assert target.stat().st_mode & 0o777 == 0o555
    new_sha = hashlib.sha256(target.read_bytes()).hexdigest()
    assert new_sha != old_sha
    entries = json.loads(report.read_text())
    assert entries[0] == {"library": "earlier"} and len(entries) == 2
    [change] = entries[1]["files"].values()
    assert list(entries[1]["files"]) == ["venv/lib/python3.12/site-packages/pkg/ext.dylib"]
    assert change["rpaths_before"] == [OUTSIDE[0], kept[0], OUTSIDE[1], kept[1], OUTSIDE[2], *kept[2:]]
    assert change["rpaths_after"] == kept
    assert change["deleted"] == OUTSIDE
    assert (change["old_sha256"], change["new_sha256"]) == (old_sha, new_sha)
    assert entries[1]["records_updated"] == ["pkg-1.0.dist-info/RECORD"]
    encoded = base64.urlsafe_b64encode(bytes.fromhex(new_sha)).decode().rstrip("=")
    assert record.read_text() == (
        f"pkg/ext.dylib,sha256={encoded},{target.stat().st_size}\n"
        f"pkg/plain.dylib,sha256={other_sha},{untouched.stat().st_size}\n"
        "pkg-1.0.dist-info/RECORD,,\n"
    )
    swaps.check_tree(runtime)
    swaps.strip_rpaths(runtime, report, site)
    assert len(json.loads(report.read_text())) == 2


@needs_clang
def test_strip_rpaths_clears_both_slices_of_a_universal_file(tmp_path):
    swaps = load_module("native_swaps")
    runtime, site = _tree_with_record(tmp_path)
    target = site / "pkg" / "universal.dylib"
    shutil.copyfile(_clang_dylib(tmp_path, "uni", [OUTSIDE[0], "@loader_path/."], archs=("arm64", "x86_64")), target)
    assert swaps.dylib_rpaths(target) == [OUTSIDE[0], "@loader_path/.", OUTSIDE[0], "@loader_path/."]
    report = tmp_path / "native-swaps.json"

    swaps.strip_rpaths(runtime, report, site)

    assert swaps.dylib_rpaths(target) == ["@loader_path/.", "@loader_path/."]
    assert _signature_verifies(target)
    assert subprocess.check_output(["lipo", "-archs", str(target)], text=True).split() == ["x86_64", "arm64"]
    [entry] = json.loads(report.read_text())
    assert entry["files"]["venv/lib/python3.12/site-packages/pkg/universal.dylib"]["deleted"] == [OUTSIDE[0]] * 2
    swaps.check_tree(runtime)


@needs_clang
def test_check_tree_refuses_a_search_path_outside_the_bundle_and_the_system(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    ok = _clang_dylib(tmp_path, "ok", ["/usr/lib", "@loader_path/lib"])
    shutil.copyfile(ok, runtime / "ok.dylib")
    swaps.check_tree(runtime)
    bad = runtime / "sub" / "bad.dylib"
    bad.parent.mkdir()
    shutil.copyfile(_clang_dylib(tmp_path, "bad", ["/usr/lib", OUTSIDE[0]]), bad)
    with pytest.raises(SystemExit) as refusal:
        swaps.check_tree(runtime)
    assert f"{bad}: disallowed Mach-O library search path {OUTSIDE[0]}" in str(refusal.value)
    swaps.strip_rpaths(runtime, tmp_path / "native-swaps.json")
    swaps.check_tree(runtime)


@pytest.mark.parametrize("rpath, allowed", [
    ("/usr/lib", True), ("/usr/lib/system", True), ("/System/Library/Frameworks", True),
    ("@loader_path", True), ("@loader_path/../lib", True), ("@executable_path/../lib", True),
    ("/usr/libexec", False), ("/usr/lib/../../tmp", False), ("/Systemx", False), ("/tmp/zmq/lib", False),
    ("/opt/homebrew/lib", False), ("lib", False),
])
def test_search_path_rule(rpath, allowed):
    assert load_module("native_swaps").allowed_rpath(rpath) is allowed


@needs_clang
def test_strip_rpaths_command_runs_on_a_tree_given_on_the_command_line(tmp_path):
    runtime, site = _tree_with_record(tmp_path)
    target = site / "pkg" / "ext.dylib"
    shutil.copyfile(_clang_dylib(tmp_path, "built", [OUTSIDE[1]]), target)
    report = tmp_path / "native-swaps.json"
    subprocess.run([sys.executable, "-I", "-B", str(MAC / "native_swaps.py"), "strip-rpaths", str(runtime), str(report)],
                   check=True, capture_output=True)
    assert load_module("native_swaps").dylib_rpaths(target) == []
    subprocess.run([sys.executable, "-I", "-B", str(MAC / "native_swaps.py"), "check-tree", str(runtime)],
                   check=True, capture_output=True)
    [entry] = json.loads(report.read_text())
    assert list(entry["files"]) == ["venv/lib/python3.12/site-packages/pkg/ext.dylib"]


def _linked_dylib(tmp_path, name, install_name, how):
    """A dylib that loads a small library whose install name is *install_name*, with the load command kind *how*."""
    source = tmp_path / "one.c"
    source.write_text("int one(void) { return 1; }\n")
    library = tmp_path / f"lib{name}-dep.dylib"
    subprocess.run(["clang", "-arch", "arm64", "-dynamiclib", "-install_name", install_name, "-o", str(library), str(source)], check=True)
    flag = {"plain": [str(library)], "weak": [f"-Wl,-weak_library,{library}"],
            "reexport": [f"-Wl,-reexport_library,{library}"], "upward": [f"-Wl,-upward_library,{library}"]}[how]
    target = tmp_path / name
    subprocess.run(["clang", "-arch", "arm64", "-dynamiclib", "-o", str(target), str(tmp_path / "one.c"), *flag], check=True)
    return target


LOAD_KINDS = [("plain", "LC_LOAD_DYLIB"), ("weak", "LC_LOAD_WEAK_DYLIB"), ("reexport", "LC_REEXPORT_DYLIB"), ("upward", "LC_LOAD_UPWARD_DYLIB")]


@needs_clang
@pytest.mark.parametrize("how, command", LOAD_KINDS)
def test_check_tree_refuses_an_absolute_load_outside_the_system_for_each_kind_of_load_command(tmp_path, how, command):
    swaps = load_module("native_swaps")
    outside = f"/private/tmp/faden-load-{tmp_path.name}-{how}/libdep.dylib"
    fixture = _linked_dylib(tmp_path, f"outside-{how}", outside, how)
    assert command in swaps.otool("-l", fixture)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    shutil.copyfile(fixture, runtime / "loads.dylib")
    with pytest.raises(SystemExit) as refusal:
        swaps.check_tree(runtime)
    assert f"{runtime / 'loads.dylib'}: disallowed Mach-O dependency {outside}" in str(refusal.value)


@needs_clang
@pytest.mark.parametrize("how, command", LOAD_KINDS)
def test_check_tree_lets_an_at_rpath_load_pass_for_each_kind_of_load_command(tmp_path, how, command):
    swaps = load_module("native_swaps")
    fixture = _linked_dylib(tmp_path, f"inside-{how}", "@rpath/libdep.dylib", how)
    assert command in swaps.otool("-l", fixture)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    shutil.copyfile(fixture, runtime / "loads.dylib")
    swaps.check_tree(runtime)


def _clang_program(tmp_path, name, rpaths):
    source = tmp_path / "main.c"
    source.write_text("int main(void) { return 0; }\n")
    target = tmp_path / name
    subprocess.run(["clang", "-arch", "arm64", "-o", str(target), str(source), *[f"-Wl,-rpath,{r}" for r in rpaths]], check=True)
    return target


@needs_clang
def test_check_tree_lets_a_climbing_loader_path_that_stays_inside_the_runtime_pass(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    (runtime / "a" / "b").mkdir(parents=True)
    shutil.copyfile(_clang_dylib(tmp_path, "up", ["@loader_path/../..", "@loader_path/../../a/b/.."]), runtime / "a" / "b" / "up.dylib")
    swaps.check_tree(runtime)


@needs_clang
def test_check_tree_stops_a_climbing_loader_path_that_leaves_the_runtime(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    (runtime / "a" / "b").mkdir(parents=True)
    bad = runtime / "a" / "b" / "up.dylib"
    shutil.copyfile(_clang_dylib(tmp_path, "up", ["@loader_path/../../.."]), bad)
    with pytest.raises(SystemExit) as refusal:
        swaps.check_tree(runtime)
    assert f"{bad}: disallowed Mach-O library search path @loader_path/../../.." in str(refusal.value)


@pytest.mark.parametrize("name", ["@loader_path/lnk", "@loader_path/lnk/x.dylib", "@executable_path/lnk"])
def test_a_symlinked_folder_that_leads_out_is_caught_without_dots_in_a_search_path_and_in_a_load(tmp_path, name):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    (runtime / "a").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    (runtime / "a" / "lnk").symlink_to(tmp_path / "elsewhere")
    assert not swaps.relative_target_stays(name, runtime / "a" / "up.dylib", runtime)
    (runtime / "a" / "inside").mkdir()
    (runtime / "a" / "lnk2").symlink_to("inside")
    assert swaps.relative_target_stays(name.replace("lnk", "lnk2"), runtime / "a" / "up.dylib", runtime)


@needs_clang
def test_check_tree_stops_a_search_path_through_a_symlinked_folder_that_leads_out(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (tmp_path / "elsewhere").mkdir()
    shutil.copyfile(_clang_dylib(tmp_path, "viaLink", ["@loader_path/lnk"]), runtime / "up.dylib")
    swaps.check_tree(runtime)
    (runtime / "lnk").symlink_to("inside")
    (runtime / "inside").mkdir()
    swaps.check_tree(runtime)
    (runtime / "lnk").unlink()
    (runtime / "lnk").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(SystemExit):
        swaps.check_tree(runtime)


@needs_clang
def test_check_tree_stops_a_loader_path_load_that_climbs_out_of_the_runtime(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    (runtime / "a").mkdir(parents=True)
    bad = runtime / "a" / "loads.dylib"
    shutil.copyfile(_linked_dylib(tmp_path, "climb", "@loader_path/../../x/dep.dylib", "plain"), bad)
    with pytest.raises(SystemExit) as refusal:
        swaps.check_tree(runtime)
    assert f"{bad}: disallowed Mach-O dependency @loader_path/../../x/dep.dylib" in str(refusal.value)
    good = runtime / "a" / "ok.dylib"
    bad.unlink()
    shutil.copyfile(_linked_dylib(tmp_path, "stay", "@loader_path/../b/dep.dylib", "plain"), good)
    swaps.check_tree(runtime)


def test_check_tree_stops_a_symlink_with_an_absolute_target(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "bin" / "python").symlink_to("/usr/bin/true")
    with pytest.raises(SystemExit) as refusal:
        swaps.check_tree(runtime)
    assert "absolute target /usr/bin/true" in str(refusal.value)


def test_check_tree_stops_a_relative_symlink_that_leads_out_even_when_it_dangles(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "bin" / "python").symlink_to("../../nowhere/python")
    with pytest.raises(SystemExit) as refusal:
        swaps.check_tree(runtime)
    assert "leads out of the runtime" in str(refusal.value)


def test_check_tree_lets_relative_symlinks_that_stay_inside_pass_also_when_they_dangle(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    (runtime / "lib").mkdir()
    (runtime / "bin" / "python3.12").symlink_to("python")
    (runtime / "bin" / "python").symlink_to("../lib")
    (runtime / "bin" / "later").symlink_to("../lib/not-yet-there")
    swaps.check_tree(runtime)


@needs_clang
def test_check_tree_stops_an_executable_path_search_path_in_a_library(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    bad = runtime / "lib.dylib"
    shutil.copyfile(_clang_dylib(tmp_path, "lib", ["@executable_path/../lib"]), bad)
    with pytest.raises(SystemExit) as refusal:
        swaps.check_tree(runtime)
    assert f"{bad}: disallowed Mach-O library search path @executable_path/../lib" in str(refusal.value)


@needs_clang
def test_check_tree_lets_an_executable_path_search_path_pass_in_a_program_inside_the_runtime(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    shutil.copyfile(_clang_program(tmp_path, "prog", ["@executable_path/../lib"]), runtime / "bin" / "prog")
    swaps.check_tree(runtime)


@needs_clang
def test_check_tree_stops_an_executable_path_search_path_in_a_program_that_leaves_the_runtime(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    shutil.copyfile(_clang_program(tmp_path, "prog", ["@executable_path/../../lib"]), runtime / "bin" / "prog")
    with pytest.raises(SystemExit):
        swaps.check_tree(runtime)


def _linked_program(tmp_path, name, install_name):
    library = tmp_path / f"lib{name}-dep.dylib"
    (tmp_path / "one.c").write_text("int one(void) { return 1; }\n")
    subprocess.run(["clang", "-arch", "arm64", "-dynamiclib", "-install_name", install_name, "-o", str(library), str(tmp_path / "one.c")], check=True)
    (tmp_path / "main.c").write_text("int one(void);\nint main(void) { return one(); }\n")
    target = tmp_path / name
    subprocess.run(["clang", "-arch", "arm64", "-o", str(target), str(tmp_path / "main.c"), str(library)], check=True)
    return target


@needs_clang
def test_check_tree_stops_an_executable_path_load_in_a_library(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    bad = runtime / "bin" / "loads.dylib"
    shutil.copyfile(_linked_dylib(tmp_path, "exec-load", "@executable_path/../lib/dep.dylib", "plain"), bad)
    with pytest.raises(SystemExit) as refusal:
        swaps.check_tree(runtime)
    assert f"{bad}: disallowed Mach-O dependency @executable_path/../lib/dep.dylib" in str(refusal.value)


@needs_clang
def test_check_tree_lets_an_executable_path_load_pass_in_a_program_and_stops_one_that_leaves_the_runtime(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    (runtime / "bin").mkdir(parents=True)
    program = runtime / "bin" / "prog"
    shutil.copyfile(_linked_program(tmp_path, "stays", "@executable_path/../lib/dep.dylib"), program)
    swaps.check_tree(runtime)
    shutil.copyfile(_linked_program(tmp_path, "leaves", "@executable_path/../../x/dep.dylib"), program)
    with pytest.raises(SystemExit) as refusal:
        swaps.check_tree(runtime)
    assert "disallowed Mach-O dependency @executable_path/../../x/dep.dylib" in str(refusal.value)


@needs_clang
def test_check_tree_stops_an_rpath_load_with_dots_and_lets_one_without_pass(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    shutil.copyfile(_linked_dylib(tmp_path, "rp-ok", "@rpath/x.dylib", "plain"), runtime / "loads.dylib")
    swaps.check_tree(runtime)
    shutil.copyfile(_linked_dylib(tmp_path, "rp-dots", "@rpath/../x.dylib", "plain"), runtime / "loads.dylib")
    with pytest.raises(SystemExit) as refusal:
        swaps.check_tree(runtime)
    assert "disallowed Mach-O dependency @rpath/../x.dylib" in str(refusal.value)


# --- system search paths, DYLD environment, signing metadata ---

@pytest.mark.parametrize("rpath, allowed", [
    ("/System/Volumes/Data/Users/Shared/x", False), ("/System/Volumes/Data/private/tmp", False),
    ("/System/Volumes", False), ("/System", False), ("/System/Library2", False), ("/usr/libexec", False),
    ("/usr/lib2", False), ("/usr/lib/../local", False), ("/System/Library/../Volumes", False),
    ("/System//Library", False), ("/usr/lib/./swift", False), ("/usr/lib/", False),
    ("/System/Library", False), ("/System/Library/Caches/x", False), ("/System/Library/Assets/x", False),
    ("/System/Library/PreinstalledAssetsV2/x", False), ("/System/Library/Speech", False),
    ("/System/Library/CoreServices/CoreTypes.bundle/Contents/Library/x", False), ("/usr/local/lib", False),
    ("/usr/libexec/cups/x", False), ("/usr/share/snmp/x", False),
    ("/usr/lib", True), ("/usr/lib/swift", True), ("/System/Library/Frameworks", True),
    ("/System/Library/Frameworks/Foo.framework", True), ("/System/Library/PrivateFrameworks/X.framework", True),
])
def test_system_search_path_rule(rpath, allowed):
    assert load_module("native_swaps").allowed_rpath(rpath) is allowed


@pytest.mark.parametrize("name, allowed", [
    ("/System/Volumes/Data/private/tmp/x.dylib", False), ("/usr/libexec/x.dylib", False),
    ("/usr/lib2/x.dylib", False), ("/System/Library2/x.dylib", False), ("/usr/lib//x.dylib", False),
    ("/usr/lib/./x.dylib", False), ("/System/Library/../Volumes/x.dylib", False),
    ("/usr/lib/libSystem.B.dylib", True), ("/System/Library/Frameworks/A.framework/A", True),
    ("/System/Library/Caches/x.dylib", False), ("/System/Library/Assets/x.dylib", False),
    ("/System/Library/Foo/x.dylib", False), ("/System/Library/PrivateFrameworks/A.framework/A", True),
])
def test_system_load_rule(tmp_path, name, allowed):
    swaps = load_module("native_swaps")
    assert swaps.allowed_load(name, tmp_path / "x.dylib", tmp_path) is allowed


@needs_clang
def test_a_search_path_under_the_data_volume_is_refused_and_removed():
    import tempfile

    swaps = load_module("native_swaps")
    base = Path(tempfile.mkdtemp(dir="/private/tmp", prefix="faden-s6-"))
    try:
        outside = base / "outside"
        outside.mkdir()
        lib = base / "libx.dylib"
        (base / "x.c").write_text("int x(void) { return 1; }\n")
        subprocess.run(["clang", "-dynamiclib", "-install_name", "@rpath/libx.dylib", "-o", str(lib),
                        str(base / "x.c")], check=True)
        (base / "main.c").write_text("int x(void);\nint main(void) { return x(); }\n")
        runtime = base / "runtime"
        runtime.mkdir()
        data = f"/System/Volumes/Data{outside}"
        subprocess.run(["clang", "-o", str(runtime / "prog"), str(base / "main.c"), str(lib),
                        f"-Wl,-rpath,{data}"], check=True)
        assert "@rpath/libx.dylib" in subprocess.check_output(["otool", "-L", str(runtime / "prog")], text=True)
        with pytest.raises(SystemExit) as refusal:
            swaps.check_tree(runtime)
        assert f"disallowed Mach-O library search path {data}" in str(refusal.value)
        report = base / "native-swaps.json"
        swaps.strip_rpaths(runtime, report)
        assert swaps.dylib_rpaths(runtime / "prog") == []
        swaps.check_tree(runtime)
    finally:
        shutil.rmtree(base)


@needs_clang
def test_check_tree_refuses_a_dyld_environment_load_command(tmp_path):
    swaps = load_module("native_swaps")
    (tmp_path / "main.c").write_text("int main(void) { return 0; }\n")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    prog = runtime / "prog"
    subprocess.run(["clang", "-o", str(prog), str(tmp_path / "main.c"),
                    "-Wl,-dyld_env,DYLD_LIBRARY_PATH=/private/tmp/x"], check=True)
    assert "LC_DYLD_ENVIRONMENT" in subprocess.check_output(["otool", "-l", str(prog)], text=True)
    assert swaps.dyld_environments(prog) == ["DYLD_LIBRARY_PATH=/private/tmp/x"]
    with pytest.raises(SystemExit) as refusal:
        swaps.check_tree(runtime)
    assert f"{prog}: disallowed Mach-O load command LC_DYLD_ENVIRONMENT DYLD_LIBRARY_PATH=/private/tmp/x" in str(refusal.value)
    clean = tmp_path / "clean"
    clean.mkdir()
    subprocess.run(["clang", "-o", str(clean / "prog"), str(tmp_path / "main.c")], check=True)
    swaps.check_tree(clean)


def _signature_metadata(path):
    swaps = load_module("native_swaps")
    return swaps.signing_metadata(path)


@needs_clang
def test_strip_rpaths_keeps_entitlements_and_flags_and_reports_them(tmp_path):
    swaps = load_module("native_swaps")
    (tmp_path / "main.c").write_text("int main(void) { return 0; }\n")
    (tmp_path / "ent.plist").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0"><dict><key>com.apple.security.cs.disable-library-validation</key><true/></dict></plist>\n')
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    prog = runtime / "prog"
    subprocess.run(["clang", "-o", str(prog), str(tmp_path / "main.c"), f"-Wl,-rpath,{OUTSIDE[0]}"], check=True)
    subprocess.run(["codesign", "--force", "--sign", "-", "--options", "runtime",
                    "--entitlements", str(tmp_path / "ent.plist"), str(prog)], check=True, capture_output=True)
    before = _signature_metadata(prog)
    assert before["entitlements"] != "none"
    assert "runtime" in before["flags"]
    report = tmp_path / "native-swaps.json"
    swaps.strip_rpaths(runtime, report)
    assert swaps.dylib_rpaths(prog) == []
    assert swaps.signature_kept(before, _signature_metadata(prog))
    assert "runtime" in _signature_metadata(prog)["flags"]
    [entry] = json.loads(report.read_text())
    [item] = entry["files"].values()
    assert item["signature_before"] == before
    assert swaps.signature_kept(before, item["signature_after"])
    assert _signature_verifies(prog)


@needs_clang
def test_strip_rpaths_stops_when_the_signature_metadata_changes(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    (tmp_path / "main.c").write_text("int main(void) { return 0; }\n")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    subprocess.run(["clang", "-o", str(runtime / "prog"), str(tmp_path / "main.c"),
                    f"-Wl,-rpath,{OUTSIDE[0]}"], check=True)
    calls = iter([{"entitlements": "none", "flags": "0x2(adhoc)"}, {"entitlements": "none", "flags": "0x10002(adhoc,runtime)"}])
    monkeypatch.setattr(swaps, "signing_metadata", lambda path: next(calls))
    with pytest.raises(SystemExit, match="the signature changed"):
        swaps.strip_rpaths(runtime, tmp_path / "native-swaps.json")


@needs_clang
def test_the_reason_for_a_removed_relative_path_does_not_say_absolute(tmp_path):
    swaps = load_module("native_swaps")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    shutil.copyfile(_clang_dylib(tmp_path, "rel", ["lib", OUTSIDE[0]]), runtime / "rel.dylib")
    report = tmp_path / "native-swaps.json"
    swaps.strip_rpaths(runtime, report)
    [entry] = json.loads(report.read_text())
    [item] = entry["files"].values()
    assert item["reasons"]["lib"] == "relative, leads outside the bundle"
    assert item["reasons"][OUTSIDE[0]] == "absolute, outside the bundle and the system"
    assert "absolute" not in entry["reason"]
    assert "absolute" not in item["reasons"]["lib"]


def test_signature_kept_ignores_only_the_linker_signed_mark():
    swaps = load_module("native_swaps")
    linker = {"entitlements": "none", "flags": "0x20002(adhoc,linker-signed)"}
    assert swaps.signature_kept(linker, {"entitlements": "none", "flags": "0x2(adhoc)"})
    assert not swaps.signature_kept({"entitlements": "none", "flags": "0x10002(adhoc,runtime)"}, linker)
    assert not swaps.signature_kept(linker, {"entitlements": "abc", "flags": "0x2(adhoc)"})
    assert swaps.signature_kept({"entitlements": "none", "flags": "none"}, {"entitlements": "none", "flags": "0x2(adhoc)"})


# --- an unexpected layout of the load command listing is refused, not skipped ---

def _fake_mach_o(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "f").write_bytes(b"\xcf\xfa\xed\xfe" + b"\0" * 28)
    return runtime


def _with_listing(monkeypatch, swaps, listing):
    def fake(flag, path):
        if flag == "-L":
            return "f:\n\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1.0.0)\n"
        return listing + "          cmd LC_LOAD_DYLIB\n" if flag == "-l" else "f:\n"
    monkeypatch.setattr(swaps, "otool", fake)


def test_a_dyld_environment_command_in_an_unexpected_layout_is_refused(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    runtime = _fake_mach_o(tmp_path)
    _with_listing(monkeypatch, swaps, "f:\nLoad command 3\n     cmd LC_DYLD_ENVIRONMENT\n    cmdsize 48\n    value DYLD_X=/x (offset 12)\n")
    with pytest.raises(SystemExit, match="LC_DYLD_ENVIRONMENT value unreadable"):
        swaps.check_tree(runtime)


def test_an_rpath_command_whose_path_line_does_not_match_is_refused(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    runtime = _fake_mach_o(tmp_path)
    _with_listing(monkeypatch, swaps, "f:\nLoad command 3\n          cmd LC_RPATH\n      cmdsize 32\n        dir /tmp/x (offset 12)\n")
    with pytest.raises(SystemExit, match="could not read every LC_RPATH"):
        swaps.check_tree(runtime)
    with pytest.raises(SystemExit, match="could not read every LC_RPATH"):
        swaps.strip_rpaths(runtime, tmp_path / "native-swaps.json")


def test_a_dependency_command_the_library_listing_does_not_show_is_refused(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    runtime = _fake_mach_o(tmp_path)
    listing = "f:\n          cmd LC_LOAD_DYLIB\n      cmdsize 32\n         name /tmp/x/liby.dylib (offset 24)\n"
    monkeypatch.setattr(swaps, "otool", lambda flag, path: listing if flag == "-l" else "f:\n" if flag == "-L" else "f:\n")
    with pytest.raises(SystemExit, match="could not read every dependency load command"):
        swaps.check_tree(runtime)


@pytest.mark.parametrize("value", ["/usr/lib (offset 12) /x", "/usr/lib\t/x", "/usr/lib\x1b[0m"])
def test_an_rpath_value_that_a_listing_line_could_not_carry_whole_is_refused(tmp_path, monkeypatch, value):
    swaps = load_module("native_swaps")
    runtime = _fake_mach_o(tmp_path)
    _with_listing(monkeypatch, swaps, f"f:\n          cmd LC_RPATH\n      cmdsize 32\n         path {value} (offset 12)\n")
    with pytest.raises(SystemExit, match="control character or the text '\\(offset'"):
        swaps.check_tree(runtime)
    with pytest.raises(SystemExit, match="control character or the text '\\(offset'"):
        swaps.strip_rpaths(runtime, tmp_path / "native-swaps.json")


def test_an_rpath_path_is_read_up_to_the_last_offset_of_its_line(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    _with_listing(monkeypatch, swaps, "f:\n          cmd LC_RPATH\n      cmdsize 32\n         path /usr/lib (offset 12) /x (offset 12)\n")
    with pytest.raises(SystemExit, match="control character or the text"):
        swaps.dylib_rpaths(tmp_path / "f")


def test_a_dyld_environment_value_with_a_control_character_is_still_refused(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    runtime = _fake_mach_o(tmp_path)
    _with_listing(monkeypatch, swaps, "f:\n          cmd LC_DYLD_ENVIRONMENT\n      cmdsize 32\n         name DYLD_X=/x\x1b (offset 12)\n")
    with pytest.raises(SystemExit, match="LC_DYLD_ENVIRONMENT value unreadable"):
        swaps.check_tree(runtime)


def test_a_dependency_name_with_a_control_character_is_refused(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    runtime = _fake_mach_o(tmp_path)
    monkeypatch.setattr(swaps, "otool", lambda flag, path: (
        "f:\n\t/usr/lib/a\tb.dylib (compatibility version 1.0.0, current version 1.0.0)\n" if flag == "-L" else "f:\n"))
    with pytest.raises(SystemExit, match="control character"):
        swaps.check_tree(runtime)


def test_the_firmlink_list_is_read_from_the_system_file_and_has_a_fixed_fallback(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    listing = tmp_path / "firmlinks"
    listing.write_text("/Users\tUsers\n/usr/lib/extra\tx\n")
    monkeypatch.setattr(swaps, "FIRMLINKS_FILE", listing)
    assert swaps.firmlinks() == ("/Users", "/usr/lib/extra")
    assert not swaps.allowed_rpath("/usr/lib/extra/x")
    monkeypatch.setattr(swaps, "FIRMLINKS_FILE", tmp_path / "missing")
    assert swaps.firmlinks() == swaps.FIRMLINKS_FALLBACK
    assert not swaps.allowed_rpath("/System/Library/Caches/x") and swaps.allowed_rpath("/usr/lib/extra/x")


def test_an_unknown_load_command_kind_is_refused(tmp_path, monkeypatch):
    swaps = load_module("native_swaps")
    runtime = _fake_mach_o(tmp_path)
    for kind in ("LC_SUB_FRAMEWORK", "LC_FILESET_ENTRY", "LC_ID_DYLINKER", "0x80000099"):
        _with_listing(monkeypatch, swaps, f"f:\n          cmd LC_SYMTAB\n      cmdsize 24\n          cmd {kind}\n      cmdsize 32\n")
        with pytest.raises(SystemExit, match=f"{runtime}/f: disallowed Mach-O load command {kind}"):
            swaps.check_tree(runtime)


@pytest.mark.parametrize("name, refused", [("/usr/lib/dyld", False), ("/tmp/dyld", True), ("/usr/lib/dyld2", True)])
def test_the_dynamic_linker_must_be_dyld(tmp_path, monkeypatch, name, refused):
    swaps = load_module("native_swaps")
    runtime = _fake_mach_o(tmp_path)
    _with_listing(monkeypatch, swaps, f"f:\n          cmd LC_LOAD_DYLINKER\n      cmdsize 32\n         name {name} (offset 12)\n")
    if refused:
        with pytest.raises(SystemExit, match="disallowed Mach-O dynamic linker"):
            swaps.check_tree(runtime)
    else:
        assert swaps.load_command_problem(runtime / "f") is None
