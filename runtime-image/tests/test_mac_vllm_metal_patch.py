"""The vllm-metal text-watermark patch: drift check, anchor check, result check and capability.

Pure Python plus the ``patch`` tool, no Mac needed::

    python -m pytest runtime-image/tests/test_mac_vllm_metal_patch.py

``FADEN_VLLM_METAL_WHEEL=<official wheel>`` also runs the shipped patch against that wheel.
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
sys.path.insert(0, str(MAC))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, MAC / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


patcher = _load("vllm_metal_patch")
manifests = _load("runtime_manifest")
minter = _load("mint_manifest")

needs_patch_tool = pytest.mark.skipif(shutil.which("patch") is None, reason="needs the patch tool")


def _pins() -> dict:
    return json.loads((MAC / "deps.json").read_text())


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── the shipped set and the drift check ──────────────────────────────────


def test_the_shipped_pin_has_its_complete_patch_set() -> None:
    patch_set = patcher.select(_pins())
    wheel = patcher.pinned_wheel(_pins())
    assert (patch_set["version"], patch_set["wheel_sha256"], patch_set["wheel"]) == (
        wheel["version"], wheel["sha256"], wheel["file"],
    )
    assert patcher.set_problems(patch_set) == []
    assert patch_set["capabilities"] == {"text_watermark": "gumbel/philox4x32-10-v1"}


def test_the_pinned_vllm_metal_is_the_official_release_wheel() -> None:
    wheel = patcher.pinned_wheel(_pins())
    assert wheel["source"] == {
        "kind": "url",
        "url": f"https://github.com/vllm-project/vllm-metal/releases/download/v{wheel['version']}/{wheel['file']}",
    }


@pytest.mark.parametrize(("field", "value"), [("version", "0.36.0"), ("sha256", "0" * 64)])
def test_a_new_vllm_metal_pin_without_its_patch_set_fails_the_drift_check(field: str, value: str) -> None:
    pins = _pins()
    patcher.pinned_wheel(pins)[field] = value
    with pytest.raises(SystemExit, match="drift: deps.json pins vllm-metal"):
        patcher.select(pins)


def _copy_patches(tmp_path: Path) -> Path:
    shutil.copytree(MAC / "patches", tmp_path / "patches")
    return tmp_path / "patches"


def _set_path(patches: Path) -> Path:
    (path,) = [p for p in patches.glob("*.json") if json.loads(p.read_text()).get("package") == "vllm-metal"]
    return path


def test_a_changed_patch_file_fails_the_drift_check(tmp_path: Path) -> None:
    patches = _copy_patches(tmp_path)
    patch = patches / patcher.select(_pins())["patch"]
    patch.write_text(patch.read_text() + "\n")
    with pytest.raises(SystemExit, match="incomplete(.|\n)*sha256"):
        patcher.select(_pins(), patches)


def test_a_file_the_patch_touches_without_an_anchor_fails_the_drift_check(tmp_path: Path) -> None:
    patches = _copy_patches(tmp_path)
    path = _set_path(patches)
    patch_set = json.loads(path.read_text())
    del patch_set["files"]["vllm_metal/platform.py"]
    path.write_text(json.dumps(patch_set))
    with pytest.raises(SystemExit, match="touches vllm_metal/platform.py, which has no anchor"):
        patcher.select(_pins(), patches)


def test_an_added_file_with_an_anchor_fails_the_drift_check(tmp_path: Path) -> None:
    patches = _copy_patches(tmp_path)
    path = _set_path(patches)
    patch_set = json.loads(path.read_text())
    patch_set["files"]["vllm_metal/v1/watermark.py"]["before"] = "1" * 64
    path.write_text(json.dumps(patch_set))
    with pytest.raises(SystemExit, match="adds it, so its 'before' must be null"):
        patcher.select(_pins(), patches)


def test_the_drift_check_command_passes_on_the_shipped_pin(capsys: pytest.CaptureFixture[str]) -> None:
    patcher.main(["check"])
    assert "ok  vllm-metal" in capsys.readouterr().out


def _patch_sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: list[str] = []
    for line in text.splitlines():
        if line.startswith("diff --git "):
            current = sections.setdefault(line.split(" b/", 1)[1], [])
        current.append(line)
    return sections


def test_every_file_the_patch_changes_or_adds_carries_a_change_note() -> None:
    """Apache-2.0 section 4(b): each changed file states that, when and how it was changed."""
    patch_set = patcher.select(_pins())
    sections = _patch_sections((MAC / "patches" / patch_set["patch"]).read_text(encoding="utf-8"))
    assert set(sections) == set(patch_set["files"])
    note = re.compile(r"^\+# (Changed|Added) by Emagin8 UG \(haftungsbeschränkt\), \d{1,2}( and \d{1,2})? Dec 2026")
    for name, lines in sections.items():
        assert any(note.match(line) for line in lines), name


def test_the_template_agrees_with_the_patched_kernel_module() -> None:
    """The patch's watermark_kernel.py is the template with the generated helpers and body filled in."""
    patch_set = patcher.select(_pins())
    section = _patch_sections((MAC / "patches" / patch_set["patch"]).read_text(encoding="utf-8"))[
        "vllm_metal/v1/watermark_kernel.py"
    ]
    module = "\n".join(line[1:] for line in section if line.startswith("+") and not line.startswith("+++")) + "\n"
    template = (MAC / "patches" / "watermark_kernel.py.in").read_text(encoding="utf-8")
    head, rest = template.split("@@HELPERS@@")
    middle, tail = rest.split("@@BODY@@")
    assert module.startswith(head) and module.endswith(tail)
    assert middle in module[len(head):]


@pytest.mark.skipif(not os.environ.get("FADEN_VLLM_METAL_WHEEL"), reason="set FADEN_VLLM_METAL_WHEEL to the official wheel")
@needs_patch_tool
def test_the_shipped_patch_applies_to_the_official_wheel() -> None:
    record = patcher.check_wheel(Path(os.environ["FADEN_VLLM_METAL_WHEEL"]), patcher.select(_pins()))
    assert record["capabilities"] == {"text_watermark": "gumbel/philox4x32-10-v1"}


# ── anchor check, patch, result check (a small made-up package) ──────────

OFFICIAL = "def answer():\n    return 41\n\n\ndef other():\n    return 0\n"
PATCHED = "# Changed by Emagin8 UG (haftungsbeschränkt), 13 Dec 2026: answer is right.\n" + OFFICIAL.replace("41", "42")
ADDED = "VALUE = 1\n"


def _diff(name: str, old: str | None, new: str) -> str:
    lines = list(difflib.unified_diff(
        [] if old is None else old.splitlines(keepends=True), new.splitlines(keepends=True),
        "/dev/null" if old is None else f"a/{name}", f"b/{name}",
    ))
    header = f"diff --git a/{name} b/{name}\n" + ("new file mode 100644\n" if old is None else "")
    return header + "".join(lines)


def _synthetic(tmp_path: Path) -> tuple[Path, Path, dict]:
    """A site with the 'official' files, a patches folder with its set, and the pins naming the wheel."""
    site = tmp_path / "site"
    (site / "pkg" / "__pycache__").mkdir(parents=True)
    (site / "pkg" / "mod.py").write_text(OFFICIAL)
    (site / "pkg" / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"stale")
    patches = tmp_path / "patches"
    patches.mkdir()
    patch = _diff("pkg/mod.py", OFFICIAL, PATCHED) + _diff("pkg/new.py", None, ADDED)
    (patches / "p.patch").write_text(patch)
    wheel = tmp_path / "pkg-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("pkg/mod.py", OFFICIAL)
    patch_set = {
        "name": "vllm_metal_text_watermark", "package": "vllm-metal", "version": "1.0", "wheel": wheel.name,
        "wheel_sha256": _sha(wheel.read_bytes()), "patch": "p.patch", "patch_sha256": _sha(patch.encode()),
        "capabilities": {"text_watermark": "gumbel/philox4x32-10-v1"},
        "files": {
            "pkg/mod.py": {"before": _sha(OFFICIAL.encode()), "after": _sha(PATCHED.encode())},
            "pkg/new.py": {"before": None, "after": _sha(ADDED.encode())},
        },
    }
    (patches / "p.json").write_text(json.dumps(patch_set))
    pins = {"wheels": [{"name": "vllm-metal", "version": "1.0", "file": wheel.name, "sha256": patch_set["wheel_sha256"]}]}
    return site, patches, pins


@needs_patch_tool
def test_the_patch_applies_onto_the_official_files_and_records_both_sha256(tmp_path: Path) -> None:
    site, patches, pins = _synthetic(tmp_path)
    patch_set = patcher.select(pins, patches)
    record = patcher.apply(site, patch_set, patches)
    assert (site / "pkg" / "mod.py").read_text() == PATCHED
    assert (site / "pkg" / "new.py").read_text() == ADDED
    assert not list((site / "pkg" / "__pycache__").glob("mod.*.pyc"))
    assert not list(site.rglob("*.orig")) and not list(site.rglob("*.rej"))
    assert (record["wheel_sha256"], record["patch_sha256"]) == (patch_set["wheel_sha256"], patch_set["patch_sha256"])
    assert record["capabilities"] == {"text_watermark": "gumbel/philox4x32-10-v1"}


@needs_patch_tool
def test_a_drifted_file_is_refused_and_nothing_is_patched(tmp_path: Path) -> None:
    site, patches, pins = _synthetic(tmp_path)
    drifted = OFFICIAL.replace("return 0", "return 0  # upstream moved")
    (site / "pkg" / "mod.py").write_text(drifted)
    with pytest.raises(SystemExit, match=r"refusing to patch vllm-metal(.|\n)*pkg/mod.py: sha256 [0-9a-f]{64}, the official"):
        patcher.apply(site, patcher.select(pins, patches), patches)
    assert (site / "pkg" / "mod.py").read_text() == drifted
    assert not (site / "pkg" / "new.py").exists()


@needs_patch_tool
def test_a_file_the_patch_adds_must_not_exist_yet(tmp_path: Path) -> None:
    site, patches, pins = _synthetic(tmp_path)
    (site / "pkg" / "new.py").write_text("VALUE = 2\n")
    with pytest.raises(SystemExit, match="pkg/new.py already exists"):
        patcher.apply(site, patcher.select(pins, patches), patches)
    assert (site / "pkg" / "mod.py").read_text() == OFFICIAL


@needs_patch_tool
def test_a_result_that_is_not_the_recorded_file_is_refused(tmp_path: Path) -> None:
    site, patches, pins = _synthetic(tmp_path)
    patch_set = copy.deepcopy(patcher.select(pins, patches))
    patch_set["files"]["pkg/mod.py"]["after"] = "2" * 64
    with pytest.raises(SystemExit, match="not into the expected files(.|\n)*pkg/mod.py"):
        patcher.apply(site, patch_set, patches)


@needs_patch_tool
def test_the_wheel_check_patches_the_wheel_files_in_a_temporary_folder(tmp_path: Path) -> None:
    _site, patches, pins = _synthetic(tmp_path)
    patch_set = patcher.select(pins, patches)
    wheel = tmp_path / patch_set["wheel"]
    assert patcher.check_wheel(wheel, patch_set, patches)["files"] == {k: v["after"] for k, v in patch_set["files"].items()}
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("pkg/mod.py", OFFICIAL + "\n")
    with pytest.raises(SystemExit, match="sha256"):
        patcher.check_wheel(wheel, patch_set, patches)


def test_a_patch_that_deletes_or_renames_a_file_is_not_accepted() -> None:
    text = "diff --git a/x.py b/y.py\n--- a/x.py\n+++ b/y.py\n@@ -1 +1 @@\n-a\n+b\n"
    with pytest.raises(SystemExit, match="only edits and additions"):
        patcher.touched_files(text)


def test_a_removed_line_that_looks_like_a_header_is_not_a_file() -> None:
    text = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n"
        "--- a/elsewhere.py\n+++ b/elsewhere.py\n"
    )
    assert patcher.touched_files(text) == {"x.py": False}


# ── RUNTIME-MANIFEST: the capability only from a checked patch ──────────

SMOKE = {
    "python": "3.12.12", "vllm": "0.35.0+cpu", "vllm_metal": "0.35.0", "mlx": "0.32.5",
    "mlx_lm": "0.32.3.dev12+g4cfc64784", "torch": "2.16.0.dev20261130", "transformers": "5.25.1",
    "metal_available": True, "rlimit_nofile_before": [256, 1024], "rlimit_nofile_after": [2048, 1024],
    "watermark_kernel": "ran: keyed draws repeat",
}


def test_without_a_patch_record_the_manifest_names_no_capability() -> None:
    manifest = manifests.build(SMOKE, "freeze", "python/bin/python3.12", "27.0")
    assert "capabilities" not in manifest
    assert manifest["patches"] == {"mlx_lm_fd_cap_raise_only": True}
    assert manifest["target"]["min_os_version"] == "27.0"


@needs_patch_tool
def test_a_checked_patch_gives_the_capability_and_both_sha256(tmp_path: Path) -> None:
    site, patches, pins = _synthetic(tmp_path)
    patch_set = patcher.select(pins, patches)
    record = patcher.apply(site, patch_set, patches)
    manifest = manifests.build(SMOKE, "freeze", "python/bin/python3.12", "27.0", site=site, patch_record=record, **_inputs_stack(tmp_path, site))
    assert manifest["capabilities"] == {"text_watermark": "gumbel/philox4x32-10-v1"}
    assert manifest["patches"]["vllm_metal_text_watermark"] == {
        "wheel": patch_set["wheel"], "wheel_sha256": patch_set["wheel_sha256"],
        "patch": "p.patch", "patch_sha256": patch_set["patch_sha256"],
    }
    assert manifest["patches"]["mlx_lm_fd_cap_raise_only"] is True


@needs_patch_tool
def test_a_record_whose_files_changed_since_the_check_gives_no_manifest(tmp_path: Path) -> None:
    site, patches, pins = _synthetic(tmp_path)
    record = patcher.apply(site, patcher.select(pins, patches), patches)
    stack = _inputs_stack(tmp_path, site)
    (site / "pkg" / "mod.py").write_text(OFFICIAL)
    with pytest.raises(SystemExit, match="changed after the patches were checked"):
        manifests.build(SMOKE, "freeze", "python/bin/python3.12", "27.0", site=site, patch_record=record, **stack)


def test_a_record_without_its_sha256_gives_no_capability(tmp_path: Path) -> None:
    record = {"name": "vllm_metal_text_watermark", "files": {}, "capabilities": {"text_watermark": "x"}}
    with pytest.raises(SystemExit, match="incomplete"):
        manifests.build(SMOKE, "freeze", "python/bin/python3.12", "27.0", site=tmp_path, patch_record=record)


def _inputs_stack(tmp_path: Path, site: Path) -> dict:
    """Two inputs records (vllm, vllm-metal) and the transformers record for files of their own under *site*, with their sets in a
    folder: the keyword arguments ``build`` takes besides the watermark record."""
    folder = tmp_path / "inputs-sets"
    folder.mkdir(exist_ok=True)
    records = []
    for package, name in (("vllm", "vllm_text_and_images_only"), ("vllm-metal", "vllm_metal_text_and_images_only")):
        text = f"# {name}\n"
        (site / f"{name}.py").write_text(text)
        files = {f"{name}.py": _sha(text.encode())}
        record = {
            "name": name, "package": package, "wheel": f"{package}.whl", "wheel_sha256": "a" * 64, "patch": f"{name}.patch",
            "patch_sha256": "b" * 64, "files": files, "capabilities": {"input_modalities": "text-and-images-only"},
        }
        (folder / f"{name}.json").write_text(json.dumps({
            "name": name, "requires": [], "files": {f: {"before": None, "after": a} for f, a in files.items()},
        }))
        records.append(record)
    text = "# transformers_no_repository_code\n"
    (site / "transformers_no_repository_code.py").write_text(text)
    files = {"transformers_no_repository_code.py": _sha(text.encode())}
    code = {
        "name": "transformers_no_repository_code", "package": "transformers", "wheel": "transformers.whl", "wheel_sha256": "a" * 64,
        "patch": "transformers_no_repository_code.patch", "patch_sha256": "b" * 64, "files": files,
        "capabilities": {"repository_code": "refused"},
    }
    (folder / "transformers_no_repository_code.json").write_text(json.dumps({
        "name": "transformers_no_repository_code", "requires": [], "files": {f: {"before": None, "after": a} for f, a in files.items()},
    }))
    return {"inputs_records": records, "inputs_patches": folder, "code_records": [code], "code_patches": folder}


def _minted(tmp_path: Path, runtime: dict) -> dict:
    (tmp_path / "digests.json").write_text(json.dumps({
        "image": "r:t", "manifest_digest": "sha256:" + "1" * 64, "config_digest": "sha256:" + "2" * 64,
        "layer_digest": "sha256:" + "3" * 64, "size_bytes": 10, "unpacked_size_bytes": 40,
    }))
    (tmp_path / "RUNTIME-MANIFEST.json").write_text(json.dumps(runtime))
    (tmp_path / "smoke.json").write_text(json.dumps(SMOKE))
    return minter.mint(tmp_path, status="uncertified", channel="preview")


@needs_patch_tool
def test_the_catalogue_entry_carries_the_capability_only_when_the_build_had_it(tmp_path: Path) -> None:
    site, patches, pins = _synthetic(tmp_path)
    record = patcher.apply(site, patcher.select(pins, patches), patches)
    patched = manifests.build(SMOKE, "freeze", "python/bin/python3.12", "27.0", site=site, patch_record=record, **_inputs_stack(tmp_path, site))
    entry = _minted(tmp_path, patched)
    assert entry["runtime_capabilities"] == {"text_watermark": True}
    assert entry["native"]["patches"]["records"]["vllm_metal_text_watermark"]["patch_sha256"] == record["patch_sha256"]
    assert entry["target_hardware"]["min_os"] == "macOS 27"
    assert entry["target_hardware"]["min_os_version"] == "27.0"
    assert any(c["name"] == "vllm-metal text watermark patch" and c["status"] == "PASS" for c in entry["certification"]["checks"])

    plain = _minted(tmp_path, manifests.build(SMOKE, "freeze", "python/bin/python3.12", "27.0"))
    assert "runtime_capabilities" not in plain
    assert not any("watermark" in c["name"] for c in plain["certification"]["checks"])


# ── the build script ─────────────────────────────────────────────────────

SCRIPT = (MAC / "build_mac_runtime.sh").read_text()


def test_the_build_patches_vllm_metal_after_the_lock_check_and_before_the_smoke() -> None:
    lock, apply, smoke = (SCRIPT.index(s) for s in ('echo "== lock check"', 'vllm_metal_patch.py" apply', 'echo "== smoke"'))
    assert lock < apply < smoke
    assert SCRIPT.index('vllm_metal_patch.py" check') < SCRIPT.index('echo "== install from the lock"')
    assert "--vllm-metal-patch" in SCRIPT
    # The capability's value lives in the patch set, never in the script.
    assert "philox4x32" not in SCRIPT


def test_the_build_targets_macos_27_and_packs_without_bytecode() -> None:
    assert 'MIN_MACOS="27.0"' in SCRIPT
    assert '"$PY_REL" "$MIN_MACOS"' in SCRIPT
    assert "--python-platform aarch64-apple-darwin" in SCRIPT
    assert 'MACOSX_DEPLOYMENT_TARGET="$MIN_MACOS"' in SCRIPT
    after_cleanup = SCRIPT[SCRIPT.index("find \"$RT\" -name '__pycache__'"):]
    runs = [line for line in after_cleanup.splitlines() if 'venv/bin/python"' in line]
    assert len(runs) >= 3 and all(" -I -B " in line for line in runs), runs
    assert "oci_pack.py" in next(line for line in runs if "oci_pack.py" in line)
    assert "-name '*.pyc'" in after_cleanup
