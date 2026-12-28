"""Brotli 1.2.1 in Pillow's wheel: every image that installs Pillow swaps it in, from one pinned source."""

from __future__ import annotations

import csv
import importlib.util
import io
import json
import re
import sys
from importlib import metadata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

if not (ROOT / "shared" / "base" / "pillow_brotli").exists():  # the CLI's own sdist has no services
    pytest.skip("not a checkout of the whole repository", allow_module_level=True)

BASE = ROOT / "shared" / "base" / "pillow_brotli"
RUNTIME = ROOT / "runtime-image" / "pillow_brotli"
spec = importlib.util.spec_from_file_location("swap_pillow_brotli", BASE / "swap_pillow_brotli.py")
assert spec and spec.loader
swap = importlib.util.module_from_spec(spec)
sys.modules.setdefault("swap_pillow_brotli", swap)
spec.loader.exec_module(swap)

ADD = re.compile(r"^ADD --checksum=sha256:([0-9a-f]{64}) \\\s*\n\s*(\S+) (\S+)$", re.M)
SERVICES = ("backend", "gateway")
RUNTIMES = ("Dockerfile.x86_64", "Dockerfile.gb10-vllm")


def _files(folder: Path) -> list[str]:
    """The folder's file names, without the bytecode Python may write beside a module it loaded."""
    return sorted(path.name for path in folder.iterdir() if path.name != "__pycache__")


def _text(path: Path) -> str:
    return path.read_bytes().decode("utf-8").replace("\r\n", "\n")


def test_the_runtime_images_carry_the_same_files_as_the_base() -> None:
    names = _files(BASE)
    assert names == ["README.md", "faden-test.woff2", "swap_pillow_brotli.py"]
    assert _files(RUNTIME) == names
    for name in names:
        if name.endswith(".woff2"):
            assert (RUNTIME / name).read_bytes() == (BASE / name).read_bytes()
        else:
            assert _text(RUNTIME / name) == _text(BASE / name), name


def test_the_test_font_is_a_woff2_font() -> None:
    assert (BASE / "faden-test.woff2").read_bytes()[:4] == b"wOF2"


def test_the_pin_is_the_mac_runtime_s() -> None:
    mac = json.loads((ROOT / "runtime-image" / "mac" / "deps.json").read_text(encoding="utf-8"))["sources"][
        "brotli"
    ]
    assert {key: mac[key] for key in ("version", "tag", "commit", "url", "sha256")} == {
        key: swap.PIN[key] for key in ("version", "tag", "commit", "url", "sha256")
    }
    assert mac["file"] == swap.ARCHIVE


@pytest.mark.parametrize(
    "dockerfile",
    ["shared/base/Dockerfile", "runtime-image/Dockerfile.x86_64", "runtime-image/Dockerfile.gb10-vllm"],
)
def test_each_image_adds_the_pinned_archive(dockerfile: str) -> None:
    adds = ADD.findall(_text(ROOT / dockerfile))
    assert len(adds) == 1
    sha256, url, target = adds[0]
    assert (sha256, url) == (swap.PIN["sha256"], swap.PIN["url"])
    assert target.endswith(f"/{swap.ARCHIVE}")


def _stage(text: str, name: str) -> str:
    start = text.index(f" AS {name}\n")
    following = text.find("\nFROM ", start)
    return text[start : following if following != -1 else len(text)]


@pytest.mark.parametrize("service", SERVICES)
def test_each_service_with_pillow_swaps_after_its_last_install(service: str) -> None:
    assert 'name = "pillow"' in (ROOT / service / "uv.lock").read_text(encoding="utf-8")
    prod = _stage(_text(ROOT / service / "Dockerfile"), "prod")
    step = "python /usr/local/share/faden/pillow-brotli/swap_pillow_brotli.py"
    assert prod.count(step) == 1
    assert prod.rindex("uv sync") < prod.index(step) < prod.index("\nCMD ")


def test_the_services_without_the_swap_have_no_pillow() -> None:
    for service in ("mcp", "pii", "skills"):
        assert 'name = "pillow"' not in (ROOT / service / "uv.lock").read_text(encoding="utf-8"), service
    assert not re.search(r"^pillow==", _text(ROOT / "shared" / "base" / "requirements.txt"), re.M | re.I)


@pytest.mark.parametrize("dockerfile", RUNTIMES)
def test_each_runtime_swaps_after_its_last_pip_install(dockerfile: str) -> None:
    text = _text(ROOT / "runtime-image" / dockerfile)
    step = "RUN python3 /opt/llm-port/build/pillow-brotli/swap_pillow_brotli.py"
    assert text.count(step) == 1
    assert text.rindex("pip install") < text.index(step)
    assert "assert v >= (26, 0, 1)" in text[text.index(step) :]
    # x86_64 holds it to 26.0.1 through its constraints; GB10 names the version itself.
    pyarrow = {"Dockerfile.x86_64": '"pyarrow>=26.0.1"', "Dockerfile.gb10-vllm": '"pyarrow==26.0.1"'}
    assert pyarrow[dockerfile] in text


def test_the_x86_64_runtime_is_held_to_the_certified_versions() -> None:
    text = _text(ROOT / "runtime-image" / "Dockerfile.x86_64")
    assert text.count("-c /opt/llm-port/build/constraints.txt") == len(("main install", "metrics stack"))
    assert "COPY constraints-x86_64-vllm0.31.0.txt /opt/llm-port/build/constraints.txt" in text
    lines = [
        line
        for line in _text(ROOT / "runtime-image" / "constraints-x86_64-vllm0.31.0.txt").splitlines()
        if line and not line.startswith("#")
    ]
    pins = dict(line.split("==", 1) for line in lines)
    assert len(pins) == len(lines)
    assert pins["pyarrow"] == "26.0.1"
    assert pins["pillow"] == "13.0.0"
    assert pins["vllm"] == "0.31.0"
    assert not {"pip", "setuptools", "llm_port_ray_runtime", "llm-port-ray-runtime"} & set(pins)


def test_the_x86_64_runtime_installs_the_system_updates_of_its_build() -> None:
    text = _text(ROOT / "runtime-image" / "Dockerfile.x86_64")
    assert re.search(r"^ARG SYSTEM_UPDATE=$", text, re.M)
    assert "apt-get upgrade -y" in text
    tool = _text(ROOT / "runtime-image" / "rebuild_runtime_image.py")
    assert '"--build-arg", f"SYSTEM_UPDATE=' in tool


def test_the_gb10_runtime_takes_only_ubuntu_s_libbrotli1_fix() -> None:
    text = _text(ROOT / "runtime-image" / "Dockerfile.gb10-vllm")
    assert "apt-get install -y --no-install-recommends --only-upgrade libbrotli1" in text
    assert "ge 1.1.0-2ubuntu0.1" in text
    assert "apt-get upgrade" not in text


def test_the_swap_stops_once_pillow_ships_the_fix() -> None:
    # BrotliDecoderVersion() is 0xMMMNNNPPP: 1.2.0 and 1.2.1.
    assert swap.REPLACED == (1 << 24) | (2 << 12)
    assert swap.FIXED == swap.REPLACED + 1
    assert swap.UNDO_WHEN == "Pillow ships a wheel with Brotli 1.2.1 or later"


def _shape(**changes: object) -> dict:
    shape = {
        "SONAME": ["libbrotlidec-7e5462ba.so.1.2.0"],
        "NEEDED": ["libm.so.6", "libbrotlicommon-53534446.so.1.2.0", "libc.so.6"],
        "RPATH": ["$ORIGIN"],
        "RUNPATH": [],
        "machine": "Advanced Micro Devices X86-64",
        "symbols": ["BrotliDecoderDecompress", "BrotliDecoderVersion"],
    }
    return {**shape, **changes}


def test_the_shape_check_wants_the_same_links_and_symbols() -> None:
    swap.check_shape(
        _shape(), _shape(symbols=["BrotliDecoderDecompress", "BrotliDecoderVersion", "Extra"]), "dec"
    )
    swap.check_shape(
        _shape(), _shape(NEEDED=["libc.so.6", "libm.so.6", "libbrotlicommon-53534446.so.1.2.0"]), "dec"
    )
    for changed, message in (
        ({"SONAME": ["libbrotlidec.so.1"]}, "SONAME"),
        ({"RPATH": []}, "RPATH"),
        ({"NEEDED": ["libc.so.6"]}, "NEEDED"),
        ({"machine": "AArch64"}, "machine"),
        ({"symbols": ["BrotliDecoderVersion"]}, "does not export"),
    ):
        with pytest.raises(SystemExit, match=message):
            swap.check_shape(_shape(), _shape(**changed), "dec")


def test_the_shape_check_takes_the_loader_only_for_the_stack_guard_on_aarch64() -> None:
    arm = {"machine": "AArch64"}
    guarded = ["__stack_chk_fail", "__stack_chk_guard", "free", "malloc"]
    with_loader = ["libbrotlicommon-53534446.so.1.2.0", "libm.so.6", "libc.so.6", "ld-linux-aarch64.so.1"]
    swap.check_shape(_shape(**arm), _shape(**arm, NEEDED=with_loader, imports=guarded), "dec")
    for changes in (
        {**arm, "NEEDED": with_loader, "imports": ["free", "malloc"]},  # no guard: nothing explains the loader
        {"NEEDED": with_loader, "imports": guarded},  # another machine
        {**arm, "NEEDED": [*with_loader, "libz.so.1"], "imports": guarded},  # one more entry
        {**arm, "NEEDED": ["libc.so.6", "ld-linux-aarch64.so.1"], "imports": guarded},  # one entry missing
    ):
        before = _shape(**arm) if changes.get("machine") else _shape()
        with pytest.raises(SystemExit, match="NEEDED"):
            swap.check_shape(before, _shape(**changes), "dec")


def test_the_record_gets_the_new_hash_and_size(tmp_path: Path) -> None:
    info = tmp_path / "pillow-13.0.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: pillow\nVersion: 13.0.0\n", encoding="utf-8")
    rows = [
        ["PIL/__init__.py", "sha256=abc", "10"],
        ["pillow.libs/libbrotlidec-7e5462ba.so.1.2.0", "sha256=old", "1"],
        ["pillow-13.0.0.dist-info/RECORD", "", ""],
    ]
    text = io.StringIO(newline="")
    csv.writer(text, lineterminator="\n").writerows(rows)
    (info / "RECORD").write_text(text.getvalue(), encoding="utf-8")
    dist = metadata.PathDistribution(info)
    swap.update_record(dist, {"pillow.libs/libbrotlidec-7e5462ba.so.1.2.0": ("00" * 31 + "ff", 1234)})
    got = list(csv.reader(io.StringIO((info / "RECORD").read_text(encoding="utf-8"))))
    assert got[0] == rows[0] and got[2] == rows[2]
    assert got[1] == [
        "pillow.libs/libbrotlidec-7e5462ba.so.1.2.0",
        "sha256=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAP8",
        "1234",
    ]
    with pytest.raises(SystemExit, match="RECORD lacks"):
        swap.update_record(dist, {"pillow.libs/libbrotlicommon-53534446.so.1.2.0": ("00" * 32, 1)})


def test_the_sbom_names_brotli_as_a_component_of_its_own() -> None:
    files = {
        "pillow.libs/libbrotlidec-7e5462ba.so.1.2.0": {},
        "pillow.libs/libbrotlicommon-53534446.so.1.2.0": {},
    }
    report = {"source": swap.PIN, "pillow": "13.0.0", "licence": {"spdx": "MIT"}, "undo_when": swap.UNDO_WHEN}
    document = swap.sbom({**report, "files": files}, Path("/usr/lib/python3/site-packages"))
    assert (document["bomFormat"], document["specVersion"]) == ("CycloneDX", "1.6")
    (component,) = document["components"]
    assert (component["name"], component["version"]) == ("brotli", "1.2.1")
    assert component["licenses"] == [{"license": {"id": "MIT"}}]
    assert component["purl"].startswith(
        "pkg:generic/brotli@1.2.1?checksum=sha256:" + swap.PIN["sha256"] + "&"
    )
    assert (
        "vcs_url=git%2Bhttps:%2F%2Fgithub.com%2Fgoogle%2Fbrotli%40" + swap.PIN["commit"] in component["purl"]
    )
    (distribution,) = [ref for ref in component["externalReferences"] if ref["type"] == "distribution"]
    assert distribution["hashes"] == [{"alg": "SHA-256", "content": swap.PIN["sha256"]}]
    assert [where["location"] for where in component["evidence"]["occurrences"]] == [
        "/usr/lib/python3/site-packages/" + name for name in files
    ]


def test_the_release_sbom_reads_the_images_cyclonedx_files() -> None:
    text = _text(ROOT / ".github" / "workflows" / "sbom-release.yml")
    scans = [line for line in text.splitlines() if '"$SYFT" "registry:' in line]
    assert len(scans) == len(("services", "runtimes"))
    assert all('--select-catalogers "+sbom-cataloger"' in line for line in scans)


def test_the_gb10_runtime_lets_only_pyarrow_move_past_its_base() -> None:
    text = _text(ROOT / "runtime-image" / "Dockerfile.gb10-vllm")
    assert "RUN pip list --format=freeze | grep -v '^pyarrow==' > base-packages.txt" in text
    # ...and only to the release it was tested with, so a rebuild cannot pick up a newer one.
    assert '"pyarrow==26.0.1"' in text
    assert not re.search(r'"pyarrow(>|~|!|\s*")', text)


def test_the_base_image_can_build_the_swap() -> None:
    """The base's gcc needs the C library's headers and link files; the services build Brotli with it."""
    text = _text(ROOT / "shared" / "base" / "Dockerfile")
    assert re.search(r"apt-get install -y --no-install-recommends \\\n\s+gcc \\\n\s+libc6-dev \\\n", text)


READELF_V = """
Version symbols section '.gnu.version' contains 40 entries:
  000:   0 (*local*)       2 (GLIBC_2.2.5)   3 (GLIBC_2.14)    1 (*global*)
Version needs section '.gnu.version_r' contains 1 entry:
  0x0000: Version: 1  File: libc.so.6  Cnt: 3
  0x0010:   Name: GLIBC_2.3.4  Flags: none  Version: 4
  0x0020:   Name: GLIBC_2.14  Flags: none  Version: 3
  0x0030:   Name: GLIBC_2.2.5  Flags: none  Version: 2
"""


@pytest.mark.parametrize(("output", "floor"), [(READELF_V, "2.14"), ("No version information found.\n", "")])
def test_the_glibc_floor_is_the_highest_version_a_file_needs(
    monkeypatch: pytest.MonkeyPatch, output: str, floor: str
) -> None:
    monkeypatch.setattr(swap, "run", lambda *command: output)
    assert swap.glibc_floor(Path("libbrotlidec.so")) == floor


def test_the_record_holds_the_old_and_new_glibc_floor() -> None:
    text = (BASE / "swap_pillow_brotli.py").read_text(encoding="utf-8")
    assert '"old_glibc_floor": before[part]["glibc"], "new_glibc_floor": after[part]["glibc"]' in text
    assert '"glibc_floor_note": GLIBC_NOTE' in text
    assert "image's own C library" in swap.GLIBC_NOTE


NM_UNDEFINED = """                 w __cxa_finalize@GLIBC_2.17
                 w __gmon_start__
                 U __stack_chk_fail@GLIBC_2.17
                 U __stack_chk_guard@GLIBC_2.17
                 U free
                 U BrotliSharedDictionaryCreateInstance
"""


def test_the_shape_lists_imports_without_their_symbol_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(*command: str) -> str:
        if command[:3] == ("nm", "-D", "--undefined-only"):
            return NM_UNDEFINED
        if command[:2] == ("readelf", "-h"):
            return "  Machine:                           AArch64\n"
        return ""

    monkeypatch.setattr(swap, "run", run)
    shape = swap.shape(Path("libbrotlidec.so"))
    assert shape["machine"] == "AArch64"
    assert shape["imports"] == [
        "BrotliSharedDictionaryCreateInstance", "__cxa_finalize", "__gmon_start__", "__stack_chk_fail",
        "__stack_chk_guard", "free",
    ]


def test_the_record_holds_the_new_files_needed_entries() -> None:
    text = (BASE / "swap_pillow_brotli.py").read_text(encoding="utf-8")
    assert '"new_needed": after[part]["NEEDED"]' in text
