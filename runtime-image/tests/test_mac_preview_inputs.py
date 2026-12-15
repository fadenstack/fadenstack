"""The Mac preview runtime accepts text and images only.

Covers the two patch sets in ``mac/patches/inputs/`` (vLLM and vLLM-Metal), the build's
remove step, ``smoke_inputs.py`` and the build script's order. Pure Python plus the ``patch``
tool; the official wheels are read from ``inputs/E4c/wheels`` next to the repository (or from
``FADEN_E4C_WHEELS``) and the tests that need them are skipped when they are absent.

    python -m pytest runtime-image/tests/test_mac_preview_inputs.py
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import types
import zipfile
from pathlib import Path

import pytest

MAC = Path(__file__).resolve().parents[1] / "mac"
INPUTS = MAC / "patches" / "inputs"
sys.path.insert(0, str(MAC))

TEXT = "This engine accepts text and images only."
STT_TEXT = "This engine accepts text and images only; speech-to-text models are not served."

WHEELS = Path(os.environ.get("FADEN_E4C_WHEELS", MAC.parents[2] / "inputs" / "E4c" / "wheels"))
needs_wheels = pytest.mark.skipif(not WHEELS.is_dir(), reason="the official wheels (inputs/E4c/wheels or FADEN_E4C_WHEELS) are absent")
needs_patch_tool = pytest.mark.skipif(shutil.which("patch") is None, reason="needs the patch tool")


def _load(name: str, path: Path | None = None):
    spec = importlib.util.spec_from_file_location(name, path or MAC / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


patcher = _load("vllm_metal_patch")
swaps = _load("native_swaps")
smoke = _load("smoke_inputs")


def _pins() -> dict:
    return json.loads((MAC / "deps.json").read_text())


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _wheel(prefix: str) -> Path:
    found = sorted(WHEELS.glob(f"{prefix}*.whl"))
    assert len(found) == 1, found
    return found[0]


def _member(prefix: str, name: str) -> bytes:
    with zipfile.ZipFile(_wheel(prefix)) as archive:
        return archive.read(name)


def _extract(wheel: Path, patch_set: dict, site: Path) -> None:
    with zipfile.ZipFile(wheel) as archive:
        for name, want in patch_set["files"].items():
            if want["before"] is not None:
                (site / name).parent.mkdir(parents=True, exist_ok=True)
                (site / name).write_bytes(archive.read(name))


def _sets() -> tuple[dict, dict, dict]:
    watermark = patcher.select(_pins())
    vllm, metal = patcher.select_inputs(_pins())
    return watermark, vllm, metal


@pytest.fixture(scope="module")
def vllm_site(tmp_path_factory) -> Path:
    """The official vLLM files the set touches, patched by the repository's own tool."""
    if not WHEELS.is_dir():
        pytest.skip("the official wheels are absent")
    site = tmp_path_factory.mktemp("vllm")
    _, vllm, _ = _sets()
    _extract(_wheel("vllm-0.35.0"), vllm, site)
    patcher.apply(site, vllm, INPUTS)
    return site


@pytest.fixture(scope="module")
def metal_site(tmp_path_factory) -> Path:
    if not WHEELS.is_dir():
        pytest.skip("the official wheels are absent")
    site = tmp_path_factory.mktemp("metal")
    watermark, _, metal = _sets()
    _extract(_wheel("vllm_metal-0.35.0"), watermark, site)
    patcher.apply(site, watermark)
    patcher.apply(site, metal, INPUTS)
    return site


def _tree(site: Path, name: str) -> ast.Module:
    return ast.parse((site / name).read_text(encoding="utf-8"))


def _function(tree: ast.Module, qualified: str) -> ast.FunctionDef:
    scope: list[ast.stmt] = tree.body
    node = None
    for part in qualified.split("."):
        node = next(n for n in scope if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == part)
        scope = node.body
    return node


def _bare(function: ast.FunctionDef) -> ast.FunctionDef:
    """A copy that can be compiled alone: no decorators, annotations or default expressions."""
    function = copy.deepcopy(function)
    function.decorator_list = []
    function.returns = None
    function.name = "call"
    a = function.args
    for arg in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg):
        if arg is not None:
            arg.annotation = None
    a.defaults = [ast.Constant(None) for _ in a.defaults]
    a.kw_defaults = [None if d is None else ast.Constant(None) for d in a.kw_defaults]
    return function


def _body_after_docstring(function: ast.FunctionDef) -> list[ast.stmt]:
    body = function.body
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant):
        return body[1:]
    return body


def _starts_with_refusal(function: ast.FunctionDef) -> bool:
    body = _body_after_docstring(function)
    return bool(body) and ast.unparse(body[0]) == "refuse_media()"


# Every refusal point of the vLLM set: file, function.
WALL_PARSER = [("vllm/renderers/chat_utils/item_tracker.py", "BaseMultiModalItemTracker._validate_add")]
WALL_ENGINE = [("vllm/v1/engine/input_processor.py", "InputProcessor._validate_model_input")]
WALL_TOKEN_ROUTE = [("vllm/entrypoints/scale_out/token_in_token_out/serving.py", "ServingTokens.build_engine_input")]


def _loader_points() -> list[tuple[str, str]]:
    path = {
        "vllm.multimodal.media.audio": "vllm/multimodal/media/audio.py",
        "vllm.multimodal.media.video": "vllm/multimodal/media/video.py",
        "vllm.multimodal.media.image": "vllm/multimodal/media/image.py",
        "vllm.multimodal.video_decoders": "vllm/multimodal/video_decoders/__init__.py",
        "vllm.multimodal.video_decoders.opencv": "vllm/multimodal/video_decoders/opencv.py",
        "vllm.multimodal.video_decoders.torchcodec": "vllm/multimodal/video_decoders/torchcodec.py",
        "vllm.multimodal.video_decoders.pynvvideocodec": "vllm/multimodal/video_decoders/pynvvideocodec.py",
        "vllm.multimodal.video_decoders.deepstream": "vllm/multimodal/video_decoders/deepstream.py",
    }
    return [(path[module], qualified) for module, qualified in smoke.REFUSING]


# ── the shipped sets: drift check, anchors, results ──────────────────────


def test_the_pinned_wheels_have_their_inputs_sets_and_the_metal_set_follows_the_watermark_set() -> None:
    watermark, vllm, metal = _sets()
    pins = _pins()
    for patch_set, package in ((vllm, "vllm"), (metal, "vllm-metal")):
        wheel = patcher.pinned_wheel(pins, package)
        assert (patch_set["package"], patch_set["version"], patch_set["wheel_sha256"], patch_set["wheel"]) == (
            package, wheel["version"], wheel["sha256"], wheel["file"],
        )
        assert patch_set["capabilities"] == {"input_modalities": "text-and-images-only"}
        assert patcher.set_problems(patch_set, INPUTS) == []
    assert vllm.get("requires", []) == []
    assert metal["requires"] == [watermark["name"]]
    assert metal["files"]["vllm_metal/platform.py"]["before"] == watermark["files"]["vllm_metal/platform.py"]["after"]


def test_the_inputs_sets_live_beside_the_watermark_set_and_do_not_disturb_its_selection() -> None:
    assert {p.name for p in INPUTS.glob("*.json")} == {
        "vllm-0.35.0-text-and-images-only.json", "vllm-metal-0.35.0-text-and-images-only.json",
    }
    assert patcher.select(_pins())["name"] == "vllm_metal_text_watermark"


def test_a_new_wheel_without_its_inputs_set_is_a_drift_error() -> None:
    pins = copy.deepcopy(_pins())
    for wheel in pins["wheels"]:
        if wheel["name"] == "vllm":
            wheel["sha256"] = "0" * 64
    with pytest.raises(SystemExit, match="drift: deps.json pins vllm 0.35.0"):
        patcher.select_inputs(pins)


def test_a_metal_set_made_for_the_official_file_instead_of_the_watermarked_file_is_refused(tmp_path) -> None:
    folder = tmp_path / "inputs"
    shutil.copytree(INPUTS, folder)
    path = folder / "vllm-metal-0.35.0-text-and-images-only.json"
    patch_set = json.loads(path.read_text())
    patch_set["files"]["vllm_metal/platform.py"]["before"] = "1" * 64
    path.write_text(json.dumps(patch_set))
    with pytest.raises(SystemExit, match="changes that file first"):
        patcher.select_inputs(_pins(), folder)


@needs_wheels
@needs_patch_tool
def test_both_sets_apply_to_the_official_wheels_without_fuzz_and_reach_the_recorded_results() -> None:
    watermark, vllm, metal = _sets()
    record = patcher.check_wheel(_wheel("vllm-0.35.0"), vllm, INPUTS)
    assert record["files"] == {name: want["after"] for name, want in vllm["files"].items()}
    record = patcher.check_wheel(_wheel("vllm_metal-0.35.0"), metal, INPUTS, before=((watermark, patcher.PATCHES),))
    assert record["files"] == {"vllm_metal/platform.py": metal["files"]["vllm_metal/platform.py"]["after"]}


@needs_wheels
@needs_patch_tool
def test_the_vllm_set_touches_the_files_the_brief_names(vllm_site) -> None:
    _, vllm, _ = _sets()
    named = {
        "vllm/renderers/chat_utils/item_tracker.py", "vllm/v1/engine/input_processor.py",
        "vllm/entrypoints/scale_out/token_in_token_out/serving.py",
        "vllm/entrypoints/serve/utils/api_utils.py", "vllm/entrypoints/scale_out/token_in_token_out/logprobs_render.py",
        "vllm/entrypoints/launchers/run_batch.py", "vllm/distributed/kv_transfer/kv_connector/v1/hf3fs/hf3fs_metadata_server.py",
        "vllm/multimodal/text_and_images_only.py", "vllm/utils/compact_json.py", "vllm/multimodal/image.py",
    }
    assert named <= set(vllm["files"])
    assert {n for n, w in vllm["files"].items() if w["before"] is None} == {
        "vllm/multimodal/text_and_images_only.py", "vllm/utils/compact_json.py",
    }


@needs_wheels
@needs_patch_tool
@pytest.mark.parametrize("which", ["changed file", "missing file", "patch tampered", "result differs"])
def test_the_apply_step_refuses_what_it_was_not_made_for(tmp_path, which) -> None:
    _, vllm, _ = _sets()
    _extract(_wheel("vllm-0.35.0"), vllm, tmp_path)
    folder = INPUTS
    target = tmp_path / "vllm/v1/engine/input_processor.py"
    if which == "changed file":
        target.write_bytes(target.read_bytes() + b"# edited\n")
        match = "not those of the official"
    elif which == "missing file":
        target.unlink()
        match = "not those of the official"
    elif which == "patch tampered":
        folder = tmp_path / "copy"
        shutil.copytree(INPUTS, folder)
        patch = folder / vllm["patch"]
        patch.write_bytes(patch.read_bytes().replace(b"refuse_modalities_but_image(", b"refuse_modalities_but_imag(", 1))
        match = "not the patch the set records"
    else:
        vllm = copy.deepcopy(vllm)
        vllm["files"]["vllm/v1/engine/input_processor.py"]["after"] = "2" * 64
        match = "not into the expected files"
    with pytest.raises(SystemExit, match=match):
        patcher.apply(tmp_path, vllm, folder)
    if which in ("changed file", "missing file", "patch tampered"):
        assert not (tmp_path / "vllm/multimodal/text_and_images_only.py").exists()


@needs_wheels
@needs_patch_tool
def test_the_apply_inputs_command_writes_one_record_for_each_set(tmp_path) -> None:
    watermark, vllm, metal = _sets()
    for wheel, patch_set in ((_wheel("vllm-0.35.0"), vllm), (_wheel("vllm_metal-0.35.0"), watermark)):
        _extract(wheel, patch_set, tmp_path)
    patcher.apply(tmp_path, watermark)
    records = patcher.apply_inputs(tmp_path, [vllm, metal])
    assert [r["name"] for r in records] == ["vllm_text_and_images_only", "vllm_metal_text_and_images_only"]
    assert [r["package"] for r in records] == ["vllm", "vllm-metal"]
    for record, patch_set in zip(records, (vllm, metal)):
        assert record["patch_sha256"] == patch_set["patch_sha256"] == _sha((INPUTS / patch_set["patch"]).read_bytes())
        assert patcher.result_problems(tmp_path, record["files"]) == []


# ── Apache-2.0 change notes ──────────────────────────────────────────────


NOTE = re.compile(r"^\+# (Changed|Added) by Emagin8 UG \(haftungsbeschränkt\), \d{1,2}( and \d{1,2})? Dec 2026", re.M)


@pytest.mark.parametrize("patch", sorted(p.name for p in INPUTS.glob("*.patch")))
def test_every_file_a_patch_changes_or_adds_carries_a_change_note(patch) -> None:
    text = (INPUTS / patch).read_text(encoding="utf-8")
    blocks = re.split(r"(?m)^(?=diff --git )", text)[1:]
    assert blocks
    for block in blocks:
        name = block.splitlines()[0].split(" b/")[-1]
        verb = "Added" if "--- /dev/null" in block else "Changed"
        assert re.search(rf"^\+# {verb} by Emagin8 UG \(haftungsbeschränkt\), \d{{1,2}}( and \d{{1,2}})? Dec 2026", block, re.M), name
        assert NOTE.search(block), name


# ── the fixed text and the pure refusal module ──────────────────────────


@pytest.fixture(scope="module")
def refusals(vllm_site, tmp_path_factory):
    """The shipped refusal module, loaded over the official ``vllm.exceptions``."""
    names = ("vllm", "vllm.multimodal", "vllm.exceptions", "vllm.multimodal.text_and_images_only")
    saved = {n: sys.modules.get(n) for n in names}
    for name in names[:2]:
        module = types.ModuleType(name)
        module.__path__ = []
        sys.modules[name] = module
    try:
        exceptions = tmp_path_factory.mktemp("exceptions") / "exceptions.py"
        exceptions.write_bytes(_member("vllm-0.35.0", "vllm/exceptions.py"))
        _load("vllm.exceptions", exceptions)
        yield _load("vllm.multimodal.text_and_images_only", vllm_site / "vllm/multimodal/text_and_images_only.py")
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def test_the_refusal_is_a_400_validation_error_and_a_value_error_with_the_fixed_text(refusals) -> None:
    exceptions = sys.modules.get("vllm.exceptions") or refusals.VLLMValidationError.__module__
    assert refusals.REFUSAL_TEXT == TEXT
    error = refusals.TextAndImagesOnlyError()
    assert str(error) == TEXT
    assert isinstance(error, refusals.VLLMValidationError) and isinstance(error, ValueError)
    assert error.parameter is None and error.value is None
    with pytest.raises(refusals.TextAndImagesOnlyError, match=re.escape(TEXT)):
        refusals.refuse_media()
    assert exceptions


@pytest.mark.parametrize("modalities", [["audio"], ["video"], ["vision_chunk"], ["image", "video"], ["audio_embeds"], ["image_embeds"], [""]])
def test_only_the_image_modality_passes_the_modality_wall(refusals, modalities) -> None:
    with pytest.raises(refusals.TextAndImagesOnlyError):
        refusals.refuse_modalities_but_image({m: 1 for m in modalities})
    with pytest.raises(refusals.TextAndImagesOnlyError):
        refusals.refuse_modalities_but_image({"image": 1}, [], modalities)


def test_images_and_empty_inputs_pass_the_modality_wall(refusals) -> None:
    refusals.refuse_modalities_but_image({"image": []}, {"image": ["h"]}, {"image": [object()]})
    refusals.refuse_modalities_but_image({}, {}, {})


def test_jpeg2000_is_refused_with_the_fixed_text_and_a_png_is_not(refusals) -> None:
    for data in (smoke.JP2, smoke.J2K, bytearray(smoke.JP2), memoryview(smoke.J2K)[:]):
        with pytest.raises(refusals.TextAndImagesOnlyError, match=re.escape(TEXT)):
            refusals.refuse_jpeg2000(data)
    refusals.refuse_jpeg2000(smoke.PNG)
    refusals.refuse_jpeg2000(b"")
    refusals.refuse_jpeg2000(b"\xff\xd8\xff\xe0" + b"\0" * 20)


def test_the_embedded_images_are_what_they_claim_to_be() -> None:
    PIL = pytest.importorskip("PIL.Image")
    for data, fmt in ((smoke.JP2, "JPEG2000"), (smoke.J2K, "JPEG2000"), (smoke.PNG, "PNG")):
        image = PIL.open(io.BytesIO(data))
        assert image.format == fmt


@needs_wheels
def test_the_refusal_module_and_every_refusing_branch_read_no_environment_flag_or_request_field(vllm_site) -> None:
    module = (vllm_site / "vllm/multimodal/text_and_images_only.py").read_text(encoding="utf-8")
    assert not re.search(r"\b(os|sys|envs|environ|getenv|argparse|argv)\b", module.split('"""', 2)[2])
    # What the patches add in the files that refuse is only the call, never a condition on a setting.
    for name in ("item_tracker", "input_processor", "serving"):
        patch = (INPUTS / "vllm-0.35.0-text-and-images-only.patch").read_text(encoding="utf-8")
        block = next(b for b in re.split(r"(?m)^(?=diff --git )", patch)[1:] if f"/{name}.py " in b.splitlines()[0])
        added = [l[1:] for l in block.splitlines() if l.startswith("+") and not l.startswith("+++") and not l.lstrip("+").lstrip().startswith("#")]
        assert not [l for l in added if re.search(r"environ|envs\.|getenv|\bos\.|self\.|args\.|config|flag", l)], (name, added)
    # The conditions that guard a refusal.
    guards = {
        "vllm/renderers/chat_utils/item_tracker.py": "modality != 'image'",
        "vllm/entrypoints/scale_out/token_in_token_out/serving.py": "features is not None",
    }
    for path, condition in guards.items():
        ifs = [n for n in ast.walk(_tree(vllm_site, path)) if isinstance(n, ast.If) and ast.unparse(n.body[0]) == "refuse_media()"]
        assert [ast.unparse(n.test) for n in ifs] == [condition], path


# ── the three walls ───────────────────────────────────────────────────────


@needs_wheels
def test_the_chat_parser_refuses_every_modality_but_image_before_anything_is_fetched(vllm_site) -> None:
    ((path, qualified),) = WALL_PARSER
    function = _function(_tree(vllm_site, path), qualified)
    ((first_if, *_),) = [[n for n in _body_after_docstring(function) if isinstance(n, ast.If)]]
    # "prompt_embeds" returns first (text embeddings only, no media); then the whitelist.
    assert ast.unparse(first_if.test) == "modality == 'prompt_embeds'"
    guard = _body_after_docstring(function)[1]
    assert ast.unparse(guard) == "if modality != 'image':\n    refuse_media()"


@needs_wheels
def test_the_chat_parser_wall_raises_the_fixed_text_for_audio_video_and_every_embeds_form(vllm_site, refusals) -> None:
    ((path, qualified),) = WALL_PARSER
    function = _bare(_function(_tree(vllm_site, path), qualified))
    namespace = {"refuse_media": refusals.refuse_media}
    exec(compile(ast.fix_missing_locations(ast.Module([function], [])), path, "exec"), namespace)
    validate = namespace["call"]
    for modality in ("audio", "video", "audio_embeds", "video_embeds", "image_embeds", "vision_chunk", "anything"):
        with pytest.raises(refusals.TextAndImagesOnlyError, match=re.escape(TEXT)):
            validate(types.SimpleNamespace(), modality)
    assert validate(types.SimpleNamespace(), "prompt_embeds") is None
    # An image goes on to the ordinary checks: whatever they do with this stand-in, it is not a refusal.
    try:
        validate(types.SimpleNamespace(), "image")
    except refusals.TextAndImagesOnlyError:
        pytest.fail("an image was refused")
    except Exception:  # noqa: BLE001
        pass


@needs_wheels
def test_the_engine_input_layer_checks_the_placeholders_hashes_and_kwargs_of_a_multimodal_input(vllm_site) -> None:
    ((path, qualified),) = WALL_ENGINE
    function = _function(_tree(vllm_site, path), qualified)
    calls = [n for n in ast.walk(function) if isinstance(n, ast.Call) and ast.unparse(n.func) == "refuse_modalities_but_image"]
    assert [[ast.unparse(a) for a in c.args] for c in calls] == [
        ["prompt_input['mm_placeholders']", "prompt_input['mm_hashes']", "prompt_input['mm_kwargs']"]
    ]
    # Every request reaches it: process_inputs validates the encoder and decoder inputs through it.
    source = (vllm_site / path).read_text(encoding="utf-8")
    assert source.count("self._validate_model_input(") >= 1
    assert "_validate_model_inputs" in source


@needs_wheels
def test_the_token_route_refuses_features_before_it_reads_them(vllm_site) -> None:
    ((path, qualified),) = WALL_TOKEN_ROUTE
    function = _function(_tree(vllm_site, path), qualified)
    body = function.body
    uses = [i for i, n in enumerate(body) if "features" in ast.unparse(n) and not ast.unparse(n).startswith("features = request.features")]
    guard = next(i for i, n in enumerate(body) if isinstance(n, ast.If) and ast.unparse(n.test) == "features is not None")
    assert ast.unparse(body[guard].body[0]) == "refuse_media()"
    assert uses[0] == guard


@needs_wheels
def test_every_loader_and_decoder_refuses_first_and_the_smoke_list_names_exactly_those(vllm_site) -> None:
    refusing = set()
    for path in ("vllm/multimodal/media/audio.py", "vllm/multimodal/media/video.py", "vllm/multimodal/media/image.py") + tuple(
        f"vllm/multimodal/video_decoders/{n}.py" for n in ("__init__", "opencv", "torchcodec", "pynvvideocodec", "deepstream")
    ):
        def visit(body, prefix=""):
            for node in body:
                if isinstance(node, ast.ClassDef):
                    visit(node.body, prefix + node.name + ".")
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _starts_with_refusal(node):
                    refusing.add((path, prefix + node.name))

        visit(_tree(vllm_site, path).body)
    assert refusing == set(_loader_points())
    # The ones the brief names, whatever the smoke list says.
    names = {q for _, q in refusing}
    assert {"load_audio", "load_audio_pyav", "load_audio_soundfile", "load_audio_torchcodec", "decode_video", "decode_opencv",
            "decode_torchcodec", "decode_pynvvideocodec", "decode_deepstream", "VideoMediaIO.load_bytes", "AudioMediaIO.load_bytes",
            "OpenCVVideoBackendMixin.open_video_capture", "OpenCVVideoBackendMixin.demux_count_frames"} <= names


@needs_wheels
def test_each_refusing_loader_raises_the_fixed_text_whatever_it_is_given(vllm_site, refusals) -> None:
    for path, qualified in _loader_points():
        function = _bare(_function(_tree(vllm_site, path), qualified))
        namespace = {"refuse_media": refusals.refuse_media}
        exec(compile(ast.fix_missing_locations(ast.Module([function], [])), path, "exec"), namespace)
        with pytest.raises(refusals.TextAndImagesOnlyError, match=re.escape(TEXT)):
            smoke._placeholder_call(namespace["call"])


@needs_wheels
def test_the_image_loader_checks_jpeg2000_before_it_opens_the_image(vllm_site) -> None:
    source = (vllm_site / "vllm/multimodal/media/image.py").read_text(encoding="utf-8")
    assert "refuse_jpeg2000" in source
    tree = _tree(vllm_site, "vllm/multimodal/media/image.py")
    function = _function(tree, "ImageMediaIO.load_bytes")
    text = ast.unparse(function)
    assert text.index("refuse_jpeg2000") < text.index("open_image")


@needs_wheels
def test_the_jpeg2000_format_leaves_the_allowlist_and_the_other_formats_stay(vllm_site) -> None:
    tree = _tree(vllm_site, "vllm/multimodal/image.py")
    assigned = [n for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign)) and "ALLOWED_IMAGE_FORMATS" in ast.unparse(n)]
    formats = ast.literal_eval(assigned[0].value) if not isinstance(assigned[0].value, ast.Call) else None
    if formats is None:
        formats = ast.literal_eval(assigned[0].value.args[0])
    assert "JPEG2000" not in formats
    assert len(formats) == 35
    assert {"PNG", "JPEG", "WEBP", "GIF", "TIFF", "AVIF", "BMP"} <= set(formats)


@needs_wheels
def test_the_image_backend_is_pillow_only(vllm_site) -> None:
    source = (vllm_site / "vllm/multimodal/media/image.py").read_text(encoding="utf-8")
    assert 'if backend == "torchcodec":' in source
    assert 'has_torchcodec_image_decoding()' not in source.split('if backend == "torchcodec":')[0].splitlines()[-1]


@needs_wheels
def test_the_six_media_embeds_parsers_refuse_even_without_the_embeds_flag(vllm_site) -> None:
    tree = _tree(vllm_site, "vllm/renderers/chat_utils/content_parser.py")
    parsers = [
        f for c in ast.walk(tree) if isinstance(c, ast.ClassDef) and c.name in ("MultiModalContentParser", "AsyncMultiModalContentParser")
        for f in c.body
        if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and re.fullmatch(r"parse_\w*_embeds", f.name)
    ]
    refusing = [p for p in parsers if p.name != "parse_prompt_embeds"]
    assert {p.name for p in refusing} == {"parse_audio_embeds", "parse_image_embeds", "parse_video_embeds"}
    assert len(refusing) == 6  # each in the synchronous and the asynchronous parser
    assert all(_starts_with_refusal(p) for p in refusing)
    assert not any(_starts_with_refusal(p) for p in parsers if p.name == "parse_prompt_embeds")


@needs_wheels
def test_speech_to_text_error_wrapping_keeps_the_text_because_the_refusal_is_a_value_error(vllm_site) -> None:
    # speech_to_text/base/serving.py re-raises ValueError and turns any other error into a different message.
    with zipfile.ZipFile(_wheel("vllm-0.35.0")) as wheel:
        serving = wheel.read("vllm/entrypoints/speech_to_text/base/serving.py").decode()
    assert re.search(r"except ValueError:\s+raise", serving)


# ── orjson is replaced by the standard json module ───────────────────────


ORJSON_FILES = [
    "vllm/entrypoints/serve/utils/api_utils.py",
    "vllm/entrypoints/scale_out/token_in_token_out/logprobs_render.py",
    "vllm/entrypoints/launchers/run_batch.py",
    "vllm/distributed/kv_transfer/kv_connector/v1/hf3fs/hf3fs_metadata_server.py",
]


@needs_wheels
@pytest.mark.parametrize("name", ORJSON_FILES)
def test_the_four_files_no_longer_import_or_use_orjson(vllm_site, name) -> None:
    tree = _tree(vllm_site, name)
    assert not [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) and "orjson" in ast.unparse(n)]
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Name) and "orjson" in n.id.lower()]
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and "orjson" in n.attr.lower()]


@needs_wheels
def test_no_patched_vllm_file_imports_orjson(vllm_site) -> None:
    _, vllm, _ = _sets()
    for name in vllm["files"]:
        assert not re.search(r"^\s*(import|from)\s+orjson", (vllm_site / name).read_text(encoding="utf-8"), re.M), name


@pytest.fixture(scope="module")
def compact_json(vllm_site):
    return _load("compact_json_under_test", vllm_site / "vllm/utils/compact_json.py")


class _Dtype:
    def __init__(self, kind: str, itemsize: int) -> None:
        self.kind, self.itemsize = kind, itemsize


class _Number:
    """A stand-in for a NumPy scalar or array: what the encoder reads is dtype and tolist()."""

    def __init__(self, data, kind: str, itemsize: int) -> None:
        self._data, self.dtype = data, _Dtype(kind, itemsize)

    def tolist(self):
        return self._data

    def item(self):
        return self._data


def test_compact_json_writes_what_orjson_wrote_for_plain_values(compact_json) -> None:
    dumps = compact_json.dumps_bytes
    assert dumps({"a": 1, "b": [1.5, None, True], "c": "x"}) == b'{"a":1,"b":[1.5,null,true],"c":"x"}'
    assert dumps("héllo ☃") == '"héllo ☃"'.encode()
    assert dumps({1: "a", 2: {3: 4}}) == b'{"1":"a","2":{"3":4}}'
    assert dumps([float("nan"), float("inf"), -float("inf"), 0.1]) == b"[null,null,null,0.1]"
    assert dumps((1, 2)) == b"[1,2]"
    assert dumps("line\n\"quote\"") == b'"line\\n\\"quote\\""'


def test_compact_json_writes_enums_uuids_dates_and_dataclasses_like_orjson(compact_json) -> None:
    import dataclasses
    import datetime
    import enum
    import uuid

    class Color(enum.Enum):
        RED = "red"

    @dataclasses.dataclass
    class Point:
        x: int
        y: float

    identity = uuid.UUID("12345678-1234-5678-1234-567812345678")
    assert compact_json.dumps_bytes(
        {"c": Color.RED, "u": identity, "d": datetime.datetime(2026, 12, 15, 1, 2, 3), "p": Point(1, 2.5), Color.RED: 1}
    ) == b'{"c":"red","u":"12345678-1234-5678-1234-567812345678","d":"2026-12-15T01:02:03","p":{"x":1,"y":2.5},"red":1}'


def test_compact_json_writes_numpy_numbers_as_orjson_with_serialize_numpy(compact_json) -> None:
    dumps = compact_json.dumps_bytes
    assert dumps(_Number([1, 2, 3], "i", 8)) == b"[1,2,3]"
    assert dumps(_Number([[0.5, 0.25]], "f", 8)) == b"[[0.5,0.25]]"
    # A float32 is written as its shortest text, as orjson does, not as the double it widens to.
    widened = _Number([0.10000000149011612, 3.4028234663852886e38], "f", 4)
    assert dumps(widened) == b"[0.1,3.4028235e+38]"
    assert dumps(_Number([float("nan"), 1.0], "f", 4)) == b"[null,1.0]"
    assert dumps({"v": _Number(7, "i", 8)}) == b'{"v":7}'
    assert dumps({_Number(7, "i", 8): 1}) == b'{"7":1}'
    assert dumps(_Number(0.5, "f", 2)) == b"0.5"


def test_compact_json_refuses_what_json_cannot_hold(compact_json) -> None:
    with pytest.raises(TypeError):
        compact_json.dumps_bytes({"a": object()})


@needs_wheels
def test_the_logprobs_render_values_are_written_as_a_compact_list(vllm_site) -> None:
    source = (vllm_site / "vllm/entrypoints/scale_out/token_in_token_out/logprobs_render.py").read_text(encoding="utf-8")
    assert 'json.dumps(values.ravel().tolist(), separators=(",", ":")).encode()' in source
    # `values` is a float64 array here, so the list holds Python floats and the bytes split on commas.
    values = [-0.5, -1.25, -9999.0, 3.0]
    encoded = json.dumps(values, separators=(",", ":")).encode()
    assert encoded[1:-1].split(b",") == [b"-0.5", b"-1.25", b"-9999.0", b"3.0"]


# ── the vllm-metal set ───────────────────────────────────────────────────


@needs_wheels
def test_a_speech_to_text_model_is_refused_at_start_up_with_the_fixed_text(metal_site) -> None:
    tree = _tree(metal_site, "vllm_metal/platform.py")
    function = _function(tree, "MetalPlatform.check_and_update_config")
    raises = [n for n in ast.walk(function) if isinstance(n, ast.Raise) and STT_TEXT == _join(n)]
    assert len(raises) == 1
    assert "NotImplementedError" in ast.unparse(raises[0])
    source = (metal_site / "vllm_metal/platform.py").read_text(encoding="utf-8")
    assert source.index("serves_stt_model = ") < source.index(STT_TEXT.split(";")[0])
    # The refusal is under the one condition "serves_stt_model", nothing read from the environment.
    guard = next(n for n in ast.walk(function) if isinstance(n, ast.If) and any(r in ast.walk(n) for r in raises))
    assert ast.unparse(guard.test) == "serves_stt_model"


def _join(raise_node: ast.Raise) -> str:
    call = raise_node.exc
    return "".join(c.value for c in ast.walk(call) if isinstance(c, ast.Constant) and isinstance(c.value, str))


@needs_wheels
def test_audio_and_video_limits_are_zero_for_every_model_and_one_line_is_logged(metal_site) -> None:
    source = (metal_site / "vllm_metal/platform.py").read_text(encoding="utf-8")
    assert "video=VideoDummyOptions(count=0), audio=AudioDummyOptions(count=0)" in source
    assert "model_config.multimodal_config.enable_mm_embeds = False" in source
    assert source.count("This engine accepts text and images only: audio and video limits are 0.") == 1


@needs_wheels
def test_the_metal_platform_still_carries_the_watermark_patch(metal_site) -> None:
    watermark, _, metal = _sets()
    assert (metal_site / "vllm_metal/watermark_kernel.py").is_file() if "vllm_metal/watermark_kernel.py" in watermark["files"] else True
    assert _sha((metal_site / "vllm_metal/platform.py").read_bytes()) == metal["files"]["vllm_metal/platform.py"]["after"]


# ── routes: what vllm serve registers for a model that is not speech-to-text ──


@needs_wheels
def test_the_speech_to_text_routes_exist_only_for_models_whose_tasks_include_transcription_or_realtime() -> None:
    with zipfile.ZipFile(_wheel("vllm-0.35.0")) as wheel:
        routers = wheel.read("vllm/entrypoints/launchers/api_server/routers.py").decode()
        factories = wheel.read("vllm/entrypoints/speech_to_text/factories.py").decode()
    assert re.search(
        r'if "transcription" in supported_tasks or "realtime" in supported_tasks:\s+from vllm\.entrypoints\.speech_to_text\.factories import',
        routers,
    )
    assert "/v1/audio/transcriptions" in "".join(
        zipfile.ZipFile(_wheel("vllm-0.35.0")).read(n).decode()
        for n in zipfile.ZipFile(_wheel("vllm-0.35.0")).namelist()
        if n.startswith("vllm/entrypoints/speech_to_text/") and n.endswith(".py")
    )
    assert "register_speech_to_text_api_routers" in factories


@needs_wheels
def test_the_mlx_runner_reports_only_the_generate_task() -> None:
    with zipfile.ZipFile(_wheel("vllm_metal-0.35.0")) as wheel:
        runner = wheel.read("vllm_metal/v1/model_runner.py").decode()
    function = _function(ast.parse(runner), "MetalModelRunner.supported_worker_tasks")
    assert ast.unparse(function.body[-1]) == "return ('generate',)"
    # The only other results are the pooling backend's own tasks.
    assert [ast.unparse(n.test) for n in function.body if isinstance(n, ast.If)] == ["self._is_pooling"]


@needs_wheels
def test_the_audio_decoding_entry_points_are_behind_the_media_wall_for_the_speech_to_text_routes(vllm_site) -> None:
    tree = _tree(vllm_site, "vllm/multimodal/media/audio.py")
    assert _starts_with_refusal(_function(tree, "load_audio"))


# ── the remove step ──────────────────────────────────────────────────────


def _record_line(path: str) -> str:
    return f"{path},sha256=fixture,7"


def _fixture_site(tmp_path: Path) -> Path:
    site = tmp_path / "site"
    for rel, content in {
        "torchcodec/__init__.py": b"codec",
        "torchcodec/.dylibs/libx.dylib": b"dylib",
        "torchcodec-1.0.0.dist-info/METADATA": b"meta",
        "torchcodec-1.0.0.dist-info/RECORD": b"torchcodec/__init__.py,sha256=a,5\n",
        "orjson/__init__.py": b"orj",
        "orjson/orjson.cpython-312-darwin.so": b"so",
        "orjson-3.11.0.dist-info/METADATA": b"meta",
        "PIL/Jpeg2KImagePlugin.py": b"jp2",
        "PIL/__pycache__/Jpeg2KImagePlugin.cpython-312.pyc": b"pyc",
        "PIL/PngImagePlugin.py": b"png",
        "vllm/vllm-rs": b"rs",
        "vllm/__init__.py": b"v",
    }.items():
        (site / rel).parent.mkdir(parents=True, exist_ok=True)
        (site / rel).write_bytes(content)
    (site / "pillow-12.0.0.dist-info").mkdir()
    (site / "pillow-12.0.0.dist-info/RECORD").write_text(
        "\n".join(
            [_record_line("PIL/Jpeg2KImagePlugin.py"), _record_line("PIL/PngImagePlugin.py"),
             '"PIL/odd,name.py",,', _record_line("PIL/__pycache__/Jpeg2KImagePlugin.cpython-312.pyc"), "pillow-12.0.0.dist-info/RECORD,,"]
        ) + "\n"
    )
    (site / "vllm-0.35.0.dist-info").mkdir()
    (site / "vllm-0.35.0.dist-info/RECORD").write_text(
        "\n".join([_record_line("vllm/vllm-rs"), _record_line("vllm/__init__.py"), _record_line("orjson/__init__.py"),
                   _record_line("torchcodec/.dylibs/libx.dylib")]) + "\n"
    )
    return site


def test_the_remove_step_drops_the_fixed_list_and_its_record_lines_and_records_the_hashes(tmp_path) -> None:
    site = _fixture_site(tmp_path)
    report = tmp_path / "native-swaps.json"
    report.write_text(json.dumps([{"library": "brotli"}]))
    swaps.remove_and_record(site, report)
    for gone in ("torchcodec", "torchcodec-1.0.0.dist-info", "orjson", "orjson-3.11.0.dist-info", "PIL/Jpeg2KImagePlugin.py",
                 "PIL/__pycache__/Jpeg2KImagePlugin.cpython-312.pyc", "vllm/vllm-rs"):
        assert not (site / gone).exists(), gone
    for kept in ("PIL/PngImagePlugin.py", "vllm/__init__.py", "pillow-12.0.0.dist-info/RECORD"):
        assert (site / kept).exists(), kept
    assert (site / "pillow-12.0.0.dist-info/RECORD").read_text().splitlines() == [
        _record_line("PIL/PngImagePlugin.py"), '"PIL/odd,name.py",,', "pillow-12.0.0.dist-info/RECORD,,"]
    assert (site / "vllm-0.35.0.dist-info/RECORD").read_text().splitlines() == [_record_line("vllm/__init__.py")]
    entries = json.loads(report.read_text())
    assert [e["library"] for e in entries] == ["brotli", "vllm-rs", "torchcodec", "orjson", "pillow-jpeg2000"]
    by = {e["library"]: e for e in entries[1:]}
    assert by["torchcodec"]["files"] == {
        "torchcodec/__init__.py": _sha(b"codec"), "torchcodec/.dylibs/libx.dylib": _sha(b"dylib"),
        "torchcodec-1.0.0.dist-info/METADATA": _sha(b"meta"), "torchcodec-1.0.0.dist-info/RECORD": _sha(b"torchcodec/__init__.py,sha256=a,5\n"),
    }
    assert by["orjson"]["files"]["orjson/orjson.cpython-312-darwin.so"] == _sha(b"so")
    assert by["pillow-jpeg2000"]["files"] == {
        "PIL/Jpeg2KImagePlugin.py": _sha(b"jp2"), "PIL/__pycache__/Jpeg2KImagePlugin.cpython-312.pyc": _sha(b"pyc"),
    }
    assert by["vllm-rs"]["files"] == {"vllm/vllm-rs": _sha(b"rs")}
    assert by["pillow-jpeg2000"]["records_updated"] == ["pillow-12.0.0.dist-info/RECORD"]
    assert all(e["action"] == "removed" and e["reason"] and e["undo_when"] for e in entries[1:])


def test_the_remove_step_logs_what_is_already_absent_and_runs_twice(tmp_path, capsys) -> None:
    site = _fixture_site(tmp_path)
    report = tmp_path / "r.json"
    swaps.remove_and_record(site, report)
    capsys.readouterr()
    swaps.remove_and_record(site, report)
    out = capsys.readouterr().out
    assert "torchcodec is already absent" in out and "orjson is already absent" in out
    second = json.loads(report.read_text())[5:]
    assert all(e["files"] == {} for e in second)


def test_the_remove_step_refuses_a_path_outside_the_site_and_removes_nothing(tmp_path) -> None:
    site = _fixture_site(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_bytes(b"keep")
    shutil.rmtree(site / "orjson")
    (site / "orjson").symlink_to(outside, target_is_directory=True)
    report = tmp_path / "r.json"
    with pytest.raises(SystemExit, match="resolves outside"):
        swaps.remove_and_record(site, report)
    assert (outside / "keep").read_bytes() == b"keep"
    assert (site / "torchcodec/__init__.py").exists() and (site / "PIL/Jpeg2KImagePlugin.py").exists()
    assert (site / "vllm/vllm-rs").exists()
    assert not report.exists()


def test_the_remove_step_refuses_a_link_to_a_file_outside_the_site(tmp_path) -> None:
    site = _fixture_site(tmp_path)
    secret = tmp_path / "secret.py"
    secret.write_bytes(b"s")
    (site / "PIL/Jpeg2KImagePlugin.py").unlink()
    (site / "PIL/Jpeg2KImagePlugin.py").symlink_to(secret)
    with pytest.raises(SystemExit, match="resolves outside"):
        swaps.remove_unwanted(site)
    assert secret.read_bytes() == b"s"


def test_a_link_inside_a_removed_folder_is_removed_as_a_link_and_not_followed(tmp_path) -> None:
    site = _fixture_site(tmp_path)
    target = tmp_path / "target.bin"
    target.write_bytes(b"t")
    (site / "orjson/link").symlink_to(target)
    result = {e["library"]: e for e in swaps.remove_unwanted(site)}
    assert target.read_bytes() == b"t"
    assert result["orjson"]["files"]["orjson/link"] == _sha(str(target).encode())


def test_the_fixed_list_names_exactly_the_packages_the_brief_removes() -> None:
    assert [e["library"] for e in swaps.REMOVALS] == ["vllm-rs", "torchcodec", "orjson", "pillow-jpeg2000"]
    paths = [p for e in swaps.REMOVALS for p in e["paths"]]
    assert paths == ["vllm/vllm-rs", "torchcodec", "torchcodec-*.dist-info", "orjson", "orjson-*.dist-info",
                     "PIL/Jpeg2KImagePlugin.py", "PIL/__pycache__/Jpeg2KImagePlugin.*.pyc"]


def test_the_remove_command_replaces_the_vllm_rs_command(tmp_path, monkeypatch) -> None:
    site = _fixture_site(tmp_path)
    report = tmp_path / "r.json"
    monkeypatch.setattr(sys, "argv", ["native_swaps.py", "remove", str(site), str(report)])
    swaps.main()
    assert not (site / "orjson").exists() and report.exists()
    monkeypatch.setattr(sys, "argv", ["native_swaps.py", "remove-vllm-rs", str(site)])
    with pytest.raises(SystemExit):
        swaps.main()


# ── smoke_inputs.py ──────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def good_site(tmp_path_factory, vllm_site) -> Path:
    """A built-tree stand-in: the shipped refusal module, a stub for each loader, Pillow without its JPEG 2000 plugin."""
    pil = pytest.importorskip("PIL")
    site = tmp_path_factory.mktemp("built")
    shutil.copytree(Path(pil.__file__).parent, site / "PIL")
    for leftover in (site / "PIL").glob("**/Jpeg2KImagePlugin*"):
        leftover.unlink()
    _touch(site / "vllm/exceptions.py").write_bytes(_member("vllm-0.35.0", "vllm/exceptions.py"))
    shutil.copy(vllm_site / "vllm/multimodal/text_and_images_only.py", _touch(site / "vllm/multimodal/text_and_images_only.py"))
    _touch(site / "vllm/__init__.py")
    _touch(site / "vllm/multimodal/__init__.py")
    by_module: dict[str, list[str]] = {}
    for module, qualified in smoke.REFUSING:
        by_module.setdefault(module, []).append(qualified)
    for module, names in by_module.items():
        path = site / (module.replace(".", "/") + ("/__init__.py" if module in by_module_packages(by_module) else ".py"))
        lines = ["from vllm.multimodal.text_and_images_only import refuse_media", ""]
        classes: dict[str, list[str]] = {}
        for qualified in names:
            if "." in qualified:
                cls, method = qualified.split(".")
                classes.setdefault(cls, []).append(method)
            else:
                lines += [f"def {qualified}(*args, **kwargs):", "    refuse_media()", ""]
        for cls, methods in classes.items():
            lines += [f"class {cls}:"] + [f"    def {m}(self, *args, **kwargs):\n        refuse_media()" for m in methods] + [""]
        _touch(path).write_text("\n".join(lines))
    return site


def by_module_packages(by_module: dict[str, list[str]]) -> set[str]:
    return {m for m in by_module if any(o.startswith(m + ".") for o in by_module)}


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(b"")
    return path


def _record_for(site: Path, tmp: Path, *, break_with: bytes | None = None) -> Path:
    files = {"vllm/multimodal/text_and_images_only.py": _sha((site / "vllm/multimodal/text_and_images_only.py").read_bytes())}
    records = [
        {"name": "vllm_text_and_images_only", "package": "vllm", "files": files, "capabilities": {"input_modalities": "text-and-images-only"}},
        {"name": "vllm_metal_text_and_images_only", "package": "vllm-metal", "files": {},
         "capabilities": {"input_modalities": "text-and-images-only"}},
    ]
    path = tmp / "inputs-patch.json"
    path.write_text(json.dumps(records))
    return path


def _run_smoke(site: Path, record: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    return subprocess.run(
        [sys.executable, "-I", "-B", str(MAC / "smoke_inputs.py"), "--site", str(site), "--record", str(record)],
        capture_output=True, text=True, env=env, timeout=120,
    )


@needs_wheels
def test_the_smoke_passes_on_a_tree_that_is_text_and_images_only(good_site, tmp_path) -> None:
    result = _run_smoke(good_site, _record_for(good_site, tmp_path))
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "ok  torchcodec and orjson are not installed",
        "ok  every audio and video loader and decoder refuses",
        "ok  Pillow refuses JPEG 2000 and opens a PNG",
        "ok  the patch records match the tree",
    ]


@needs_wheels
@pytest.mark.parametrize("package", ["torchcodec", "orjson"])
def test_the_smoke_fails_when_a_removed_package_can_be_imported(good_site, tmp_path, package) -> None:
    copy_site = tmp_path / "site"
    shutil.copytree(good_site, copy_site)
    _touch(copy_site / package / "__init__.py")
    result = _run_smoke(copy_site, _record_for(copy_site, tmp_path))
    assert result.returncode == 1
    assert f"FAIL torchcodec and orjson are not installed: import {package} worked" in result.stderr


@needs_wheels
def test_the_smoke_fails_when_a_loader_returns_instead_of_refusing(good_site, tmp_path) -> None:
    copy_site = tmp_path / "site"
    shutil.copytree(good_site, copy_site)
    target = copy_site / "vllm/multimodal/media/audio.py"
    target.write_text(target.read_text().replace("def load_audio(*args, **kwargs):\n    refuse_media()", "def load_audio(*args, **kwargs):\n    return 1", 1))
    result = _run_smoke(copy_site, _record_for(copy_site, tmp_path))
    assert result.returncode == 1
    assert "vllm.multimodal.media.audio.load_audio: returned instead of refusing" in result.stderr


@needs_wheels
def test_the_smoke_fails_when_a_loader_raises_another_text(good_site, tmp_path) -> None:
    copy_site = tmp_path / "site"
    shutil.copytree(good_site, copy_site)
    target = copy_site / "vllm/multimodal/video_decoders/opencv.py"
    target.write_text(target.read_text().replace("def decode_opencv(*args, **kwargs):\n    refuse_media()", "def decode_opencv(*args, **kwargs):\n    raise ValueError('nope')", 1))
    result = _run_smoke(copy_site, _record_for(copy_site, tmp_path))
    assert result.returncode == 1
    assert "decode_opencv: raised ValueError: nope, not the fixed refusal" in result.stderr


@needs_wheels
def test_the_smoke_fails_when_the_jpeg2000_plugin_is_back(good_site, tmp_path) -> None:
    copy_site = tmp_path / "site"
    shutil.copytree(good_site, copy_site)
    pil = pytest.importorskip("PIL")
    shutil.copy(Path(pil.__file__).parent / "Jpeg2KImagePlugin.py", copy_site / "PIL/Jpeg2KImagePlugin.py")
    result = _run_smoke(copy_site, _record_for(copy_site, tmp_path))
    assert result.returncode == 1
    assert "FAIL Pillow refuses JPEG 2000 and opens a PNG: PIL.Image.open opened a JPEG 2000 file" in result.stderr
    assert "PIL/Jpeg2KImagePlugin.py is still in the tree" in result.stderr


@needs_wheels
def test_the_smoke_fails_when_a_patched_file_differs_from_its_record(good_site, tmp_path) -> None:
    copy_site = tmp_path / "site"
    shutil.copytree(good_site, copy_site)
    record = _record_for(copy_site, tmp_path)
    target = copy_site / "vllm/multimodal/text_and_images_only.py"
    target.write_bytes(target.read_bytes() + b"# changed after the record\n")
    result = _run_smoke(copy_site, record)
    assert result.returncode == 1
    assert "FAIL the patch records match the tree: vllm_text_and_images_only: vllm/multimodal/text_and_images_only.py: sha256" in result.stderr


@needs_wheels
def test_the_smoke_fails_without_a_readable_record(good_site, tmp_path) -> None:
    result = _run_smoke(good_site, tmp_path / "missing.json")
    assert result.returncode == 1
    assert "cannot be read" in result.stderr


# ── the build script ─────────────────────────────────────────────────────


def _commands() -> str:
    script = (MAC / "build_mac_runtime.sh").read_text()
    return "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))


def test_the_build_removes_after_the_swaps_patches_after_the_watermark_and_smokes_before_the_main_smoke() -> None:
    commands = _commands()
    steps = [
        'native_swaps.py" apply "$SITE" "$WHEELS" "$OUT/native-swaps.json"',
        'native_swaps.py" remove "$SITE" "$OUT/native-swaps.json"',
        'native_swaps.py" check-tree "$RT"',
        'vllm_metal_patch.py" apply "$SITE" "$OUT/vllm-metal-patch.json"',
        'vllm_metal_patch.py" apply-inputs "$SITE" "$OUT/inputs-patch.json"',
        'smoke_inputs.py" --site "$SITE" --record "$OUT/inputs-patch.json"',
        """SMOKE="$("$RT/venv/bin/python" -I - <<'PY'""",
    ]
    positions = [commands.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "remove-vllm-rs" not in commands
    assert '"$OUT/inputs-patch.json"' in commands.split("rm -f", 1)[1].splitlines()[0]


def test_the_build_checks_the_inputs_drift_before_the_install() -> None:
    commands = _commands()
    assert commands.index('vllm_metal_patch.py" check') < commands.index("== venv")


# ── the reviewed native-library inventory ────────────────────────────────


def test_the_inventory_has_no_torchcodec_files_and_ffmpeg_reads_its_version_from_the_library() -> None:
    inventory = json.loads((MAC / "native-libraries.json").read_text(encoding="utf-8"))["libraries"]
    assert not [i["name"] for i in inventory if any("torchcodec" in p for p in i["files"])]
    assert not [i["name"] for i in inventory if "torchcodec" in json.dumps(i)]
    (ffmpeg,) = [i for i in inventory if i["name"] == "FFmpeg"]
    assert ffmpeg["version"] == "9.0.2"
    assert ffmpeg["version_source"] == "av_version_info() in cv2/.dylibs/libavutil.*.dylib returns 9.0.2"
    assert not ffmpeg["version_source"].startswith("assumed")
    assert [i["name"] for i in inventory if i["version_source"].startswith("assumed")] == ["libXdmcp", "libwebp", "libwebp"]


def test_the_readme_has_an_inputs_section() -> None:
    readme = (MAC / "README.md").read_text(encoding="utf-8")
    assert "## Inputs" in readme
    assert TEXT in readme and STT_TEXT in readme
