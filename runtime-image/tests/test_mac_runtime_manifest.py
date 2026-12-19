"""``RUNTIME-MANIFEST.json`` is checked against every patch set the build applied.

The tree is the one the build leaves: the watermark set, then the vllm and vllm-metal "text and images
only" sets, the last of which changes ``vllm_metal/platform.py`` again. The fixtures are small made-up
files with the same shape; no wheel and no vLLM are needed.

    python -m pytest runtime-image/tests/test_mac_runtime_manifest.py
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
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


manifests = _load("runtime_manifest")
minter = _load("mint_manifest")

SMOKE = {
    "python": "3.12.12", "vllm": "0.35.0+cpu", "vllm_metal": "0.35.0", "mlx": "0.32.5",
    "mlx_lm": "0.32.3.dev12+g4cfc64784", "torch": "2.16.0.dev20261130", "transformers": "5.25.1",
    "metal_available": True, "rlimit_nofile_before": [256, 1024], "rlimit_nofile_after": [2048, 1024],
    "watermark_kernel": "ran: keyed draws repeat",
}
CALL = (SMOKE, "freeze", "python/bin/python3.12", "27.0")
MODALITIES = "text-and-images-only"

# One file only the watermark set changes, one the metal inputs set changes after it, one each for the
# vllm and the metal inputs sets.
CONTENT = {
    "wm/only.py": ("a\n", "a watermark\n"),                  # (official, after the watermark set)
    "wm/platform.py": ("p\n", "p watermark\n"),
    "v/model.py": ("v\n", "v inputs\n"),
    "m/extra.py": (None, "m inputs\n"),
    "t/dynamic.py": ("t\n", "t refused\n"),                # the transformers set
}
PLATFORM_LAST = "p watermark inputs\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Stack:
    """A tree, its three records and the folder of the inputs sets, all consistent."""

    def __init__(self, tmp_path: Path) -> None:
        self.site = tmp_path / "site"
        self.patches = tmp_path / "patches"
        self.patches.mkdir()
        for name, text in (("wm/only.py", "a watermark\n"), ("wm/platform.py", PLATFORM_LAST),
                           ("v/model.py", "v inputs\n"), ("m/extra.py", "m inputs\n"),
                           ("t/dynamic.py", "t refused\n")):
            (self.site / name).parent.mkdir(parents=True, exist_ok=True)
            (self.site / name).write_text(text)
        self.watermark = self._record("vllm_metal_text_watermark", "vllm-metal", "w", {
            "wm/only.py": _sha("a watermark\n"), "wm/platform.py": _sha("p watermark\n"),
        }, {"text_watermark": "gumbel/philox4x32-10-v1"})
        self.inputs = [
            self._record("vllm_text_and_images_only", "vllm", "v", {"v/model.py": _sha("v inputs\n")}, {"input_modalities": MODALITIES}),
            self._record("vllm_metal_text_and_images_only", "vllm-metal", "m", {
                "wm/platform.py": _sha(PLATFORM_LAST), "m/extra.py": _sha("m inputs\n"),
            }, {"input_modalities": MODALITIES}),
        ]
        self.code = [self._record("transformers_no_repository_code", "transformers", "t", {"t/dynamic.py": _sha("t refused\n")},
                                  {"repository_code": "refused"})]
        self._write_set("t", "transformers_no_repository_code", [], {"t/dynamic.py": (_sha("t\n"), _sha("t refused\n"))})
        self._write_set("v", "vllm_text_and_images_only", [], {"v/model.py": (_sha("v\n"), _sha("v inputs\n"))})
        self._write_set("m", "vllm_metal_text_and_images_only", ["vllm_metal_text_watermark"], {
            "wm/platform.py": (_sha("p watermark\n"), _sha(PLATFORM_LAST)), "m/extra.py": (None, _sha("m inputs\n")),
        })

    @staticmethod
    def _record(name: str, package: str, stem: str, files: dict, capabilities: dict) -> dict:
        return {
            "name": name, "package": package, "wheel": f"{package}-{stem}.whl", "wheel_sha256": stem * 64 if len(stem) == 1 else stem,
            "patch": f"{stem}.patch", "patch_sha256": hashlib.sha256(stem.encode()).hexdigest(), "files": files,
            "capabilities": capabilities,
        }

    def _write_set(self, stem: str, name: str, requires: list[str], files: dict) -> None:
        (self.patches / f"{stem}.json").write_text(json.dumps({
            "name": name, "requires": requires, "files": {f: {"before": b, "after": a} for f, (b, a) in files.items()},
        }))

    def edit_set(self, stem: str, edit) -> None:
        path = self.patches / f"{stem}.json"
        data = json.loads(path.read_text())
        edit(data)
        path.write_text(json.dumps(data))

    def check(self, **overrides) -> dict:
        arguments = {"site": self.site, "patch_record": self.watermark, "inputs_records": self.inputs, "inputs_patches": self.patches,
                     "code_records": self.code, "code_patches": self.patches}
        arguments.update(overrides)
        return manifests.check_records(arguments["site"], arguments["patch_record"], arguments["inputs_records"], arguments["inputs_patches"],
                                       arguments["code_records"], arguments["code_patches"])

    def build(self, **overrides) -> dict:
        arguments = {"site": self.site, "patch_record": self.watermark, "inputs_records": self.inputs, "inputs_patches": self.patches,
                     "code_records": self.code, "code_patches": self.patches}
        arguments.update(overrides)
        return manifests.build(*CALL, **arguments)


@pytest.fixture()
def stack(tmp_path: Path) -> Stack:
    return Stack(tmp_path)


# ── passes on the stacked tree ───────────────────────────────────────────


def test_a_tree_that_matches_the_stacked_records_passes_with_the_last_value_of_each_file(stack: Stack) -> None:
    expected = stack.check()
    assert expected == {
        "wm/only.py": _sha("a watermark\n"),
        "wm/platform.py": _sha(PLATFORM_LAST),  # the metal inputs set's value, not the watermark set's
        "v/model.py": _sha("v inputs\n"),
        "m/extra.py": _sha("m inputs\n"),
        "t/dynamic.py": _sha("t refused\n"),
    }
    assert stack.build()["input_modalities"] == MODALITIES


def test_a_file_a_later_set_changes_is_not_checked_against_the_earlier_value(stack: Stack) -> None:
    (stack.site / "wm/platform.py").write_text("p watermark\n")  # the watermark set's result: stale after the inputs set
    with pytest.raises(SystemExit, match=r"wm/platform\.py: sha256 .*, expected " + _sha(PLATFORM_LAST)):
        stack.check()


# ── a file changed after the last set ───────────────────────────────────


@pytest.mark.parametrize("name", ["wm/only.py", "wm/platform.py", "v/model.py", "m/extra.py"])
def test_a_file_changed_after_the_last_set_fails_the_manifest(stack: Stack, name: str) -> None:
    (stack.site / name).write_text("changed after the patches\n")
    with pytest.raises(SystemExit, match=rf"changed after the patches were checked:\n  {re.escape(name)}: sha256"):
        stack.build()


@pytest.mark.parametrize("name", ["wm/only.py", "v/model.py"])
def test_a_file_of_a_record_that_is_gone_from_the_tree_fails_the_manifest(stack: Stack, name: str) -> None:
    (stack.site / name).unlink()
    with pytest.raises(SystemExit, match=rf"{re.escape(name)}: sha256 missing"):
        stack.build()


# ── the chain between sets ───────────────────────────────────────────────


def test_a_later_set_made_for_another_file_than_the_earlier_set_leaves_breaks_the_chain(stack: Stack) -> None:
    def edit(data: dict) -> None:
        data["files"]["wm/platform.py"]["before"] = _sha("p\n")  # the official file, as if the watermark set was not applied

    stack.edit_set("m", edit)
    with pytest.raises(SystemExit) as caught:
        stack.build()
    message = str(caught.value)
    assert "broken patch chain for wm/platform.py" in message
    assert "vllm_metal_text_and_images_only" in message and "vllm_metal_text_watermark" in message
    assert _sha("p\n") in message and _sha("p watermark\n") in message


def test_a_later_set_that_does_not_require_the_earlier_one_breaks_the_chain(stack: Stack) -> None:
    stack.edit_set("m", lambda data: data.update(requires=[]))
    with pytest.raises(SystemExit) as caught:
        stack.build()
    message = str(caught.value)
    assert "broken patch chain for wm/platform.py" in message
    assert "vllm_metal_text_and_images_only" in message and "vllm_metal_text_watermark" in message
    assert "does not require" in message


def test_a_set_that_requires_another_set_than_the_one_before_it_breaks_the_chain(stack: Stack) -> None:
    stack.edit_set("m", lambda data: data.update(requires=["vllm_text_and_images_only"]))
    with pytest.raises(SystemExit, match="broken patch chain for wm/platform.py"):
        stack.check()


def test_an_inputs_record_without_its_patch_set_in_the_folder_fails(stack: Stack) -> None:
    (stack.patches / "m.json").unlink()
    with pytest.raises(SystemExit, match=r"vllm_metal_text_and_images_only: its patch set m\.json is not in patches/"):
        stack.build()


def test_a_patch_set_of_another_name_than_its_record_fails(stack: Stack) -> None:
    stack.edit_set("v", lambda data: data.update(name="something_else"))
    with pytest.raises(SystemExit, match="is the set 'something_else', not 'vllm_text_and_images_only'"):
        stack.build()


# ── missing, empty or incomplete records ─────────────────────────────────


@pytest.mark.parametrize("inputs", [None, [], {}])
def test_a_missing_or_empty_inputs_record_fails_the_manifest(stack: Stack, inputs) -> None:
    with pytest.raises(SystemExit, match="no inputs patch record"):
        stack.build(inputs_records=inputs)


def test_an_inputs_record_that_is_not_a_list_fails_the_manifest(stack: Stack) -> None:
    with pytest.raises(SystemExit, match="not a list"):
        stack.build(inputs_records=dict(stack.inputs[0]))


@pytest.mark.parametrize("key", ["name", "wheel", "wheel_sha256", "patch", "patch_sha256", "files", "capabilities"])
@pytest.mark.parametrize("which", [0, 1])
def test_an_incomplete_inputs_record_fails_the_manifest(stack: Stack, which: int, key: str) -> None:
    records = copy.deepcopy(stack.inputs)
    del records[which][key]
    with pytest.raises(SystemExit, match=rf"incomplete \(.*{key}.*\)"):
        stack.build(inputs_records=records)
    records = copy.deepcopy(stack.inputs)
    records[which][key] = {} if key in ("files", "capabilities") else ""
    with pytest.raises(SystemExit, match="incomplete"):
        stack.build(inputs_records=records)


@pytest.mark.parametrize("which", [0, 1])
def test_one_inputs_set_left_out_fails_the_manifest(stack: Stack, which: int) -> None:
    with pytest.raises(SystemExit, match="expected one each for"):
        stack.build(inputs_records=[stack.inputs[1 - which]])


def test_the_inputs_records_in_the_wrong_order_fail_the_manifest(stack: Stack) -> None:
    with pytest.raises(SystemExit, match="in that order"):
        stack.build(inputs_records=list(reversed(stack.inputs)))


def test_without_the_watermark_record_or_the_site_there_is_no_manifest(stack: Stack) -> None:
    with pytest.raises(SystemExit, match="no vllm-metal patch record"):
        stack.build(patch_record=None)
    with pytest.raises(SystemExit, match="no site-packages"):
        stack.build(site=None)


@pytest.mark.parametrize("value", [None, "text-only", "text-image-and-video", ""])
def test_an_inputs_record_without_the_input_limit_fails_the_manifest(stack: Stack, value) -> None:
    records = copy.deepcopy(stack.inputs)
    if value is None:
        records[1]["capabilities"] = {"something_else": "x"}
    else:
        records[1]["capabilities"] = {"input_modalities": value} if value else {"input_modalities": "", "other": "x"}
    with pytest.raises(SystemExit, match="does not claim input_modalities 'text-and-images-only'"):
        stack.build(inputs_records=records)


# ── what the manifest writes ─────────────────────────────────────────────


def test_the_patch_entries_and_the_limit_come_only_from_the_records(stack: Stack) -> None:
    manifest = stack.build()
    for record in [stack.watermark, *stack.inputs, *stack.code]:
        assert manifest["patches"][record["name"]] == {k: record[k] for k in ("wheel", "wheel_sha256", "patch", "patch_sha256")}
    assert set(manifest["patches"]) == {"mlx_lm_fd_cap_raise_only", "vllm_metal_text_watermark",
                                        "vllm_text_and_images_only", "vllm_metal_text_and_images_only",
                                        "transformers_no_repository_code"}
    assert manifest["input_modalities"] == MODALITIES
    # `capabilities` keeps only the watermark; the limit is not in it.
    assert manifest["capabilities"] == {"text_watermark": "gumbel/philox4x32-10-v1"}


def test_the_entrypoint_is_what_the_node_agent_starts(stack: Stack) -> None:
    # agent/faden_agent/native/worker.py runs "<venv>/bin/vllm serve".
    assert stack.build()["entrypoint"] == ["venv/bin/vllm", "serve"]
    assert manifests.build(*CALL)["entrypoint"] == ["venv/bin/vllm", "serve"]


def test_the_limit_is_the_records_value_not_a_literal_default(stack: Stack) -> None:
    manifest = stack.build()
    assert manifest["input_modalities"] == stack.inputs[0]["capabilities"]["input_modalities"]
    # In the code the value is a literal in one place only: the constant the check compares with. The
    # manifest key takes the record's value.
    import ast

    tree = ast.parse((MAC / "runtime_manifest.py").read_text(encoding="utf-8"))
    literals = [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == MODALITIES]
    assert len(literals) == 1
    build = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "build")
    assert MODALITIES not in ast.unparse(build).replace(ast.get_docstring(build) or "", "")


def test_without_any_record_the_manifest_names_no_patch_limit_or_capability() -> None:
    manifest = manifests.build(*CALL)
    assert "input_modalities" not in manifest and "capabilities" not in manifest
    assert manifest["patches"] == {"mlx_lm_fd_cap_raise_only": True}


# ── the command line ─────────────────────────────────────────────────────


def _cli(stack: Stack, tmp_path: Path, *options: str) -> subprocess.CompletedProcess:
    (tmp_path / "smoke.json").write_text(json.dumps(SMOKE))
    (tmp_path / "freeze.txt").write_text("freeze")
    (tmp_path / "vllm-metal-patch.json").write_text(json.dumps(stack.watermark))
    (tmp_path / "inputs-patch.json").write_text(json.dumps(stack.inputs))
    (tmp_path / "code-patch.json").write_text(json.dumps(stack.code))
    return subprocess.run(
        [sys.executable, "-I", "-B", str(MAC / "runtime_manifest.py"), str(tmp_path / "out.json"), str(tmp_path / "smoke.json"),
         str(tmp_path / "freeze.txt"), "python/bin/python3.12", "27.0", *options],
        capture_output=True, text=True, check=False,
    )


def test_the_command_needs_the_site_and_both_records(stack: Stack, tmp_path: Path) -> None:
    full = ["--site", str(stack.site), "--vllm-metal-patch", str(tmp_path / "vllm-metal-patch.json"),
            "--inputs-patch", str(tmp_path / "inputs-patch.json"), "--code-patch", str(tmp_path / "code-patch.json")]
    # The shipped patches folder has no sets for these made-up records.
    shipped = _cli(stack, tmp_path, *full)
    assert shipped.returncode != 0 and "no manifest" in shipped.stderr
    for drop in ("--site", "--vllm-metal-patch", "--inputs-patch", "--code-patch"):
        options = list(full)
        index = options.index(drop)
        del options[index:index + 2]
        result = _cli(stack, tmp_path, *options)
        assert result.returncode == 2 and drop in result.stderr, (drop, result.stderr)
        assert not (tmp_path / "out.json").exists()


def test_the_build_script_passes_both_records_to_the_manifest() -> None:
    script = (MAC / "build_mac_runtime.sh").read_text(encoding="utf-8")
    call = script[script.index('runtime_manifest.py"'):].split("\n\n", 1)[0]
    assert '--site "$SITE"' in call
    assert '--vllm-metal-patch "$OUT/vllm-metal-patch.json"' in call
    assert '--inputs-patch "$OUT/inputs-patch.json"' in call
    assert '--code-patch "$OUT/code-patch.json"' in call
    # Both records are written before the manifest step.
    assert script.index('apply-inputs "$SITE" "$OUT/inputs-patch.json"') < script.index('runtime_manifest.py"')


# ── the shipped sets satisfy the chain check ─────────────────────────────


def test_the_shipped_inputs_sets_chain_onto_the_watermark_set() -> None:
    patcher = _load("vllm_metal_patch")
    watermark = patcher.select(json.loads((MAC / "deps.json").read_text()))
    vllm, metal = patcher.select_inputs(json.loads((MAC / "deps.json").read_text()))
    shared = set(watermark["files"]) & set(metal["files"])
    assert shared == {"vllm_metal/platform.py"}
    assert metal["requires"] == [watermark["name"]]
    assert metal["files"]["vllm_metal/platform.py"]["before"] == watermark["files"]["vllm_metal/platform.py"]["after"]
    # Records as `apply` writes them (files: path -> after) pass the chain part of the check.
    records = [{"name": s["name"], "package": s["package"], "files": {f: v["after"] for f, v in s["files"].items()}} for s in (watermark, vllm, metal)]
    assert records[2]["files"]["vllm_metal/platform.py"] != records[0]["files"]["vllm_metal/platform.py"]


# ── mint_manifest.py is unchanged by the new fields ──────────────────────


def _minted(tmp_path: Path, runtime: dict) -> dict:
    (tmp_path / "digests.json").write_text(json.dumps({
        "image": "r:t", "manifest_digest": "sha256:" + "1" * 64, "config_digest": "sha256:" + "2" * 64,
        "layer_digest": "sha256:" + "3" * 64, "size_bytes": 10, "unpacked_size_bytes": 40,
    }))
    (tmp_path / "RUNTIME-MANIFEST.json").write_text(json.dumps(runtime))
    (tmp_path / "smoke.json").write_text(json.dumps(SMOKE))
    entry = minter.mint(tmp_path, status="uncertified", channel="preview")
    entry["certification"]["timestamp"] = "fixed"
    return entry


def test_the_catalogue_entry_is_the_same_with_the_input_limit_in_the_manifest_and_names_no_new_capability(stack: Stack, tmp_path: Path) -> None:
    manifest = stack.build()
    assert "input_modalities" in manifest
    entry = _minted(tmp_path, manifest)
    without = _minted(tmp_path, {k: v for k, v in manifest.items() if k != "input_modalities"})
    assert entry == without
    assert "input_modalities" not in json.dumps(entry)
    # The backend's RuntimeCapabilities forbids unknown keys: only the watermark reaches it.
    assert entry["runtime_capabilities"] == {"text_watermark": True}
    # The new patch entries travel as records like the watermark's, with the same four fields.
    records = entry["native"]["patches"]["records"]
    assert set(records) == {"vllm_metal_text_watermark", "vllm_text_and_images_only", "vllm_metal_text_and_images_only",
                            "transformers_no_repository_code"}
    assert all(set(r) == {"wheel", "wheel_sha256", "patch", "patch_sha256"} for r in records.values())
