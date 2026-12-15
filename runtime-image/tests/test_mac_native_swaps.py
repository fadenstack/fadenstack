"""Offline checks for the dependency pins and native Mac runtime build."""
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"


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
    assert set(deps["sources"]) == {"brotli", "openssl"}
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
    pins = {"wheels": [wheel], "python": python, "sources": {"brotli": brotli, "openssl": openssl}}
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
    }
    assert set((stage / "SHA256SUMS").read_text().splitlines()) == {
        f"{entry['sha256']}  {entry['asset']}" for entry in (wheel, python, brotli, openssl)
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
        'native_swaps.py" check-tree "$RT"',
        'patch_mlx_lm_rlimit.py" "$SITE"',
        'vllm_metal_patch.py" apply "$SITE" "$OUT/vllm-metal-patch.json"',
        'vllm_metal_patch.py" apply-inputs "$SITE" "$OUT/inputs-patch.json"',
        'smoke_inputs.py" --site "$SITE" --record "$OUT/inputs-patch.json"',
        """SMOKE="$("$RT/venv/bin/python" -I - <<'PY'""",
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
        }
        with pytest.raises(tarfile.FilterError):
            swaps.apply_swaps(site, tmp_path, sources, report)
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
                if flag == "-L" else ""
            )
        assert path == fat
        result = ""
        second_path = forbidden or "@loader_path/libok.dylib"
        for arch, dependencies in (
            ("x86_64", ("/System/Library/example", "@executable_path/libok.dylib")),
            ("arm64", (second_path, "@rpath/libok.dylib")),
        ):
            result += f"{file} (architecture {arch}):\n"
            identity = "/DLC/vendor/libextension.dylib"
            if flag == "-D":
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


def test_apply_swaps_builds_both_sources_and_writes_the_report(tmp_path, monkeypatch, capsys):
    import ctypes
    import subprocess
    import tarfile
    from types import SimpleNamespace

    swaps = load_module("native_swaps")
    pins = json.loads((MAC / "deps.json").read_text())["sources"]
    names = {
        "brotli": (
            "PIL/.dylibs/libbrotlicommon.1.2.0.dylib",
            "PIL/.dylibs/libbrotlidec.1.2.0.dylib",
        ),
        "openssl": ("cv2/.dylibs/libcrypto.4.dylib", "cv2/.dylibs/libssl.4.dylib"),
    }
    installed_hashes = {
        "PIL/.dylibs/libbrotlicommon.1.2.0.dylib": "3f4843c17f3cccc986279a4c9ac8a11dc3077c412fd856d1bad8231bf027a25f",
        "PIL/.dylibs/libbrotlidec.1.2.0.dylib": "351fa4a2f4faed4147dfead81a8b0f5500ada31db64f74c8368bc1ab894f0dd1",
        "cv2/.dylibs/libcrypto.4.dylib": "9c34ed55866f01900c8db318ed5715d3e65fdb238b833002410d23b246843bc3",
        "cv2/.dylibs/libssl.4.dylib": "bc8269e672d1700bf1238d0323166b8d9c39c952e7f4f5e3b0f2448e54dc6761",
    }
    archives = tmp_path / "archives"
    archives.mkdir()
    site = tmp_path / "site"
    report = tmp_path / "native-swaps.json"
    old = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    new = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    source_pins = {}
    files = {}
    for library, pin in pins.items():
        assert pin["targets"] == {name: installed_hashes[name] for name in names[library]}
        top = tmp_path / f"{library}-{pin['version']}"
        top.mkdir()
        for relative in ("c/common/constants.c", "c/dec/decode.c") if library == "brotli" else ("Configure",):
            path = top / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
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
    for package, library in (("pillow-13.0.0", "brotli"), ("opencv_python-5.1.0.95", "openssl"),
                             ("opencv_python_headless-5.1.0.95", "openssl")):
        record = site / f"{package}.dist-info" / "RECORD"
        record.parent.mkdir()
        record.write_text("".join(f"{name},sha256=old,3\n" for name in names[library]))

    # Track the install names emitted by the compiler and edited by install_name_tool.
    linker_ids = {}
    ssl_dependency = "/var/empty/lib/libcrypto.4.dylib"
    decoder_dependency = None
    compilation = []

    def build_command(command, *, check, cwd=None, **kwargs):
        nonlocal decoder_dependency, ssl_dependency
        assert check or command[:2] == ["codesign", "--verify"]
        if command[0] == "clang":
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

    def fake_otool(command, *, text):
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
        swaps.apply_swaps(site, archives, corrupted, report)
    assert compilation == []
    assert not report.exists()
    swaps.apply_swaps(site, archives, source_pins, report)
    assert compilation == ["libbrotlicommon.1.2.0.dylib", "libbrotlidec.1.2.0.dylib", "openssl"]
    data = json.loads(report.read_bytes())
    assert [entry["library"] for entry in data] == ["brotli", "openssl"]
    assert data[0]["records"] == ["pillow-13.0.0.dist-info/RECORD"]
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
        assert set(entry["files"]) == set(names[entry["library"]])
        for name, record in entry["files"].items():
            assert record["old_sha256"] == old
            assert record["new_sha256"] == new
            assert record["install_name"] == f"/DLC/{name}"
            assert record["dependencies_before"] == record["dependencies_after"]
    with capsys.disabled():
        print(f"FIXTURE NATIVE SWAPS {report.read_text().strip()}")


def test_built_runtime_loads_the_swapped_libraries():
    runtime = os.environ.get("FADEN_MAC_RUNTIME_TREE")
    if not runtime:
        pytest.skip("set FADEN_MAC_RUNTIME_TREE to a built Mac runtime")
    tree = Path(runtime).resolve()
    python = tree / "venv/bin/python"
    assert python.is_file(), f"missing runtime interpreter: {python}"

    check_libraries = """
import ctypes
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
