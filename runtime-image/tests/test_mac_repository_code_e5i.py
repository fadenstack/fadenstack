"""The transformers patch set: the Mac runtime never loads code from a model repository or a model folder.

Covers the set in ``mac/patches/code/`` and the tool's checks for it (``vllm_metal_patch.py``: drift against the
lock, anchor check, ``patch -p1 -F0``, result check). The refusal itself is run by ``smoke_inputs.py`` on a built tree
(see ``test_mac_preview_inputs.py`` for its stand-in tree). No wheel and no network are needed.

    python -m pytest runtime-image/tests/test_mac_repository_code_e5i.py
"""

from __future__ import annotations

import difflib
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
sys.path.insert(0, str(MAC))
CODE = MAC / "patches" / "code"
FILE = "transformers/dynamic_module_utils.py"
needs_patch_tool = pytest.mark.skipif(shutil.which("patch") is None, reason="needs the patch tool")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, MAC / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


patcher = _load("vllm_metal_patch")
LOCK = (MAC / "requirements-lock.txt").read_text(encoding="utf-8")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _shipped() -> dict:
    return json.loads((CODE / "transformers-5.25.1-no-repository-code.json").read_text(encoding="utf-8"))


# ── the shipped set ──────────────────────────────────────────────────────


def test_the_shipped_set_is_complete_and_made_for_the_pinned_wheel() -> None:
    (chosen,) = patcher.select_code(LOCK)
    assert chosen == _shipped()
    assert patcher.set_problems(chosen, CODE) == []
    assert chosen["package"] == "transformers" and chosen["capabilities"] == {"repository_code": "refused"}
    assert list(chosen["files"]) == [FILE] and chosen["files"][FILE]["before"] is not None


def test_the_shipped_patch_changes_one_file_and_refuses_without_a_condition() -> None:
    text = (CODE / "transformers-5.25.1-no-repository-code.patch").read_text(encoding="utf-8")
    assert patcher.touched_files(text) == {FILE: False}
    added = [line[1:] for line in text.splitlines() if line.startswith("+") and not line.startswith("+++")]
    # Each of the three functions starts with the call; nothing reads the environment or an argument.
    assert sum(line.strip() == "_refuse_repository_code()" for line in added) == 3
    code = "\n".join(line for line in added if not line.lstrip().startswith("#"))
    for forbidden in ("environ", "getenv", "trust_remote_code", "sys.argv", "if "):
        assert forbidden not in code, forbidden
    assert "Changed by Emagin8 UG" in text and "ASVS" not in text


def test_the_shipped_patch_is_what_the_set_records() -> None:
    patch = CODE / "transformers-5.25.1-no-repository-code.patch"
    assert patcher.sha256(patch) == _shipped()["patch_sha256"]


# ── drift against the lock ───────────────────────────────────────────────


def test_a_lock_that_pins_another_version_is_drift() -> None:
    other = LOCK.replace("transformers==5.25.1", "transformers==5.26.0")
    with pytest.raises(SystemExit, match="drift: requirements-lock.txt pins transformers 5.26.0"):
        patcher.select_code(other)


def test_a_lock_that_does_not_list_the_wheel_hash_is_drift() -> None:
    wheel = _shipped()["wheel_sha256"]
    with pytest.raises(SystemExit, match="drift: requirements-lock.txt pins transformers 5.25.1"):
        patcher.select_code(LOCK.replace(wheel, "0" * 64))


def test_a_lock_without_the_package_or_with_it_twice_fails() -> None:
    block = re.search(r"^transformers==5\.25\.1 .*?(?=^\S)", LOCK, flags=re.S | re.M).group(0)
    with pytest.raises(SystemExit, match="exactly once"):
        patcher.select_code(LOCK.replace(block, ""))
    with pytest.raises(SystemExit, match="exactly once"):
        patcher.select_code(LOCK + "\n" + block)


def test_a_set_with_a_changed_patch_file_is_incomplete(tmp_path: Path) -> None:
    folder = tmp_path / "code"
    shutil.copytree(CODE, folder)
    with (folder / "transformers-5.25.1-no-repository-code.patch").open("a", encoding="utf-8") as fh:
        fh.write("\n")
    with pytest.raises(SystemExit, match="incomplete"):
        patcher.select_code(LOCK, folder)


# ── anchor check, patch, result check ────────────────────────────────────

OFFICIAL = "def get_cached_module_file(name):\n    return name\n"
PATCHED = "def get_cached_module_file(name):\n    raise RuntimeError('refused')\n    return name\n"


def _made_set(tmp_path: Path, *, before: str | None = None, after: str | None = None) -> tuple[Path, dict, Path]:
    folder = tmp_path / "sets"
    folder.mkdir()
    diff = "".join(difflib.unified_diff(OFFICIAL.splitlines(True), PATCHED.splitlines(True), f"a/{FILE}", f"b/{FILE}"))
    (folder / "t.patch").write_text(f"diff --git a/{FILE} b/{FILE}\n{diff}", encoding="utf-8")
    patch_set = {
        "name": "transformers_no_repository_code", "package": "transformers", "version": "5.25.1", "wheel": "t.whl",
        "wheel_sha256": "a" * 64, "patch": "t.patch", "patch_sha256": patcher.sha256(folder / "t.patch"), "requires": [],
        "capabilities": {"repository_code": "refused"},
        "files": {FILE: {"before": before or _sha(OFFICIAL), "after": after or _sha(PATCHED)}},
    }
    site = tmp_path / "site"
    (site / FILE).parent.mkdir(parents=True)
    return site, patch_set, folder


@needs_patch_tool
def test_the_patch_applies_to_the_official_file_and_the_record_names_the_result(tmp_path: Path) -> None:
    site, patch_set, folder = _made_set(tmp_path)
    (site / FILE).write_text(OFFICIAL)
    record = patcher.apply(site, patch_set, folder)
    assert (site / FILE).read_text() == PATCHED
    assert record["name"] == "transformers_no_repository_code" and record["files"] == {FILE: _sha(PATCHED)}
    assert record["capabilities"] == {"repository_code": "refused"}


@needs_patch_tool
def test_a_file_that_is_not_the_official_one_fails_the_build_before_anything_changes(tmp_path: Path) -> None:
    site, patch_set, folder = _made_set(tmp_path)
    (site / FILE).write_text(OFFICIAL + "# changed\n")
    with pytest.raises(SystemExit, match="refusing to patch transformers"):
        patcher.apply(site, patch_set, folder)
    assert (site / FILE).read_text() == OFFICIAL + "# changed\n"


@needs_patch_tool
def test_a_wrong_sha256_after_patching_fails_the_build(tmp_path: Path) -> None:
    site, patch_set, folder = _made_set(tmp_path, after="0" * 64)
    (site / FILE).write_text(OFFICIAL)
    with pytest.raises(SystemExit, match="was patched, but not into the expected files"):
        patcher.apply(site, patch_set, folder)


@needs_patch_tool
def test_fuzz_is_not_accepted(tmp_path: Path) -> None:
    site, patch_set, folder = _made_set(tmp_path)
    # The anchor passes (the set records this file's hash as "before"), but the patch no longer fits it.
    drifted = "# a new first line\n" + OFFICIAL.replace("return name", "return  name")
    patch_set["files"][FILE]["before"] = _sha(drifted)
    (site / FILE).write_text(drifted)
    with pytest.raises(SystemExit, match="patch .*failed"):
        patcher.apply(site, patch_set, folder)
    assert (site / FILE).read_text() == drifted


# ── the build script ─────────────────────────────────────────────────────


def test_the_build_applies_the_transformers_set_before_the_smoke_and_the_manifest() -> None:
    script = (MAC / "build_mac_runtime.sh").read_text(encoding="utf-8")
    apply = script.index('apply-code "$SITE" "$OUT/code-patch.json"')
    assert script.index('apply-inputs "$SITE" "$OUT/inputs-patch.json"') < apply
    assert apply < script.index('smoke_inputs.py" --site') < script.index('runtime_manifest.py"')
    assert '--code-record "$OUT/code-patch.json"' in script
    assert '--code-patch "$OUT/code-patch.json"' in script
    assert '"$OUT/code-patch.json" "$OUT/native-swaps.json"' in script  # a stale record is removed first


# ── the guard, run on transformers' own file ─────────────────────────────

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "transformers-5.25.1"
MARKER_NAME = "folder-code-ran"

#: Runs in a fresh interpreter (``python -I``): imports ``transformers.dynamic_module_utils`` from the stub
#: package in ``argv[1]``, calls the three functions on the model folder ``argv[2]`` and prints what each did.
_RUNNER = r"""
import json, os, sys
sys.path.insert(0, sys.argv[1])
from transformers import dynamic_module_utils as dmu

folder, calls = sys.argv[2], {}


def attempt(label, call):
    try:
        call()
        calls[label] = {"raised": None}
    except BaseException as exc:
        calls[label] = {"raised": type(exc).__name__, "text": str(exc)}


tok_py = os.path.join(folder, "tok.py")
attempt("get_class_from_dynamic_module", lambda: dmu.get_class_from_dynamic_module("tok.T", folder))
attempt("get_cached_module_file", lambda: dmu.get_cached_module_file(folder, "tok.py"))
attempt("get_class_in_module", lambda: dmu.get_class_in_module("T", tok_py))
# Other arguments do not change the answer.
attempt("get_class_from_dynamic_module (other arguments)", lambda: dmu.get_class_from_dynamic_module(
    "org/model--cfg.C", "org/model", revision="main", code_revision="abc", local_files_only=True, force_download=True))
attempt("get_cached_module_file (other arguments)", lambda: dmu.get_cached_module_file(
    "/does/not/exist", "nothing.py", local_files_only=True, force_download=True, token="x", repo_type="model"))
attempt("get_class_in_module (other arguments)", lambda: dmu.get_class_in_module("C", "cfg.py", force_reload=True))
# The outer function must refuse on its own, not only through the two it calls (those are replaced here).
dmu.get_cached_module_file = lambda *args, **kwargs: "tok.py"
dmu.get_class_in_module = lambda *args, **kwargs: object
attempt("get_class_from_dynamic_module (own guard)", lambda: dmu.get_class_from_dynamic_module("tok.T", folder))
print(json.dumps({"refusal": getattr(dmu, "REPOSITORY_CODE_REFUSAL", None), "calls": calls}))
"""

_STUBS = {
    "transformers/__init__.py": "",
    "transformers/utils/__init__.py": (
        "import logging as _logging, os\n"
        "HF_MODULES_CACHE = os.environ['STUB_MODULES_CACHE']\n"
        "TRANSFORMERS_DYNAMIC_MODULE_NAME = 'transformers_modules'\n"
        "def cached_file(path, filename, **kwargs):\n"
        "    return os.path.join(str(path), filename)\n"
        "def extract_commit_hash(resolved_file, commit_hash):\n"
        "    return commit_hash\n"
        "class logging:\n"
        "    get_logger = staticmethod(_logging.getLogger)\n"
    ),
    "transformers/utils/import_utils.py": "class VersionComparison: pass\ndef split_package_version(spec): return spec\n",
}
_IMPORTS_A_MARKER = f"import os\nopen(os.environ['STUB_MARKER'], 'w').write('ran')\nclass {{name}}: pass\n"


def _model_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "config.json").write_text(json.dumps({"model_type": "bert", "auto_map": {"AutoConfig": "cfg.C"}}))
    (folder / "tokenizer_config.json").write_text(json.dumps({"auto_map": {"AutoTokenizer": ["tok.T", None]}}))
    (folder / "cfg.py").write_text(_IMPORTS_A_MARKER.format(name="C"))
    (folder / "tok.py").write_text(_IMPORTS_A_MARKER.format(name="T"))
    return folder


def _run_under_stubs(tmp_path: Path, module_file: Path) -> tuple[dict, Path]:
    """Import *module_file* as ``transformers.dynamic_module_utils`` in a fresh interpreter and make the calls."""
    stubs = tmp_path / "stubs"
    for name, text in _STUBS.items():
        (stubs / name).parent.mkdir(parents=True, exist_ok=True)
        (stubs / name).write_text(text)
    shutil.copyfile(module_file, stubs / FILE)
    marker = tmp_path / MARKER_NAME
    env = {
        "PATH": "/usr/bin:/bin", "STUB_MARKER": str(marker), "STUB_MODULES_CACHE": str(tmp_path / "modules"),
        "HF_HUB_OFFLINE": "1",
    }
    (tmp_path / "modules").mkdir()
    run = subprocess.run(
        [sys.executable, "-I", "-c", _RUNNER, str(stubs), str(_model_folder(tmp_path))],
        capture_output=True, text=True, check=False, env=env, cwd=tmp_path, timeout=60,
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout), marker


def test_the_fixture_is_the_official_file_and_its_origin_is_recorded() -> None:
    fixture = FIXTURES / "dynamic_module_utils.py"
    before = _shipped()["files"][FILE]["before"]
    assert patcher.sha256(fixture) == before
    assert before in (FIXTURES / "ORIGIN.md").read_text(encoding="utf-8")
    assert fixture.read_text(encoding="utf-8").startswith("# Copyright") and "Apache License" in fixture.read_text(encoding="utf-8")


@needs_patch_tool
def test_the_shipped_set_applies_to_the_official_file_and_the_folders_code_is_not_run(tmp_path: Path) -> None:
    """ASVS 5.0 V1.3.2 (L1: the application avoids dynamic code execution): the three functions that load code from
    a model repository or folder refuse, and the folder's modules are never imported."""
    site = tmp_path / "site"
    (site / FILE).parent.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "dynamic_module_utils.py", site / FILE)
    record = patcher.apply(site, _shipped(), CODE)
    assert patcher.sha256(site / FILE) == _shipped()["files"][FILE]["after"] == record["files"][FILE]

    result, marker = _run_under_stubs(tmp_path, site / FILE)
    assert result["refusal"] == "Running a model repository's own code is not offered on a Mac."
    assert len(result["calls"]) == 7
    for label, outcome in result["calls"].items():
        assert outcome["raised"] == "RepositoryCodeRefused", label
        assert outcome["text"] == result["refusal"], label
    assert not marker.exists()


def test_control_the_unpatched_file_reaches_the_folders_code(tmp_path: Path) -> None:
    """The same calls on the official file run the folder's module, so the test above can see a guard that does nothing."""
    result, marker = _run_under_stubs(tmp_path, FIXTURES / "dynamic_module_utils.py")
    assert result["refusal"] is None
    assert marker.read_text() == "ran"
    assert "RepositoryCodeRefused" not in {c["raised"] for c in result["calls"].values()}
