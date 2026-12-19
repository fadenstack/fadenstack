"""Smoke check of the "text and images only" build, run with the stage venv's Python (-I -B).

  smoke_inputs.py --site <site-packages> --record <inputs-patch.json>
                  [--vllm-metal-patch <vllm-metal-patch.json>] [--code-record <code-patch.json>]
                  [--inputs-patches <patch set folder>] [--code-patches <patch set folder>]

It checks the built tree, not the patch files:

* torchcodec and orjson cannot be imported;
* none of the packages in left-out-packages.json is in the tree: no dist-info, no top-level import name of it in
  site-packages, no script of it in the venv's bin folder (from the file and from the RECORD of a dist-info that is there);
* CPython's _uuid cannot be imported, and uuid.uuid1() and uuid.uuid4() still work (versions 1 and 4);
* every audio and video loader and decoder raises the fixed refusal text;
* Pillow no longer opens a JPEG 2000 image (UnidentifiedImageError) and still opens a PNG;
* the files named in the patch records have the sha256 the records give;
* importing vllm, vllm.multimodal.image and vllm_metal logs no torchcodec warning;
* the second refusal text (models that take images and video as one input) exists, differs from
  the first and is the one the modality wall raises for ``vision_chunk``;
* a model that takes images and video as one input is refused as the engine's own code does it: the real
  ``MultiModalItemTracker.add`` (with ``hf_config.use_unified_vision_chunk`` True and False) and the real
  ``InputProcessor._validate_model_input`` run with the model config and the engine object as the only
  stand-ins; nothing that refuses is replaced. The same calls run again, once for each value that
  ``VLLM_METAL_MULTIMODAL_MODE`` accepts (``auto``, ``multimodal-native``, ``text-only``; it selects how a model
  is loaded; the audio and video limits stay 0), each in a fresh interpreter, and every result must be identical
  to the first run's;
* ``vllm_metal.envs.MULTIMODAL_MODES`` is exactly ``("auto", "multimodal-native", "text-only")`` and reading
  the variable set to a fourth value (``audio``) raises ValueError; a different set fails the build, naming
  the values. When every check passes, the set and the outcome of each value go into the vllm-metal entry of
  the record (``multimodal_modes``);
* the transformers patch makes loading a model folder's own code fail, in a fresh interpreter with
  ``HF_HUB_OFFLINE=1``, an empty ``HF_HOME`` and a temporary current folder: a stub folder (a model type transformers
  knows natively, whose ``config.json`` and ``tokenizer_config.json`` carry an ``auto_map`` naming ``cfg.py`` and
  ``tok.py``, which write a marker file when imported) makes ``AutoConfig``, ``AutoTokenizer`` and ``AutoProcessor``
  ``.from_pretrained(folder, trust_remote_code=True)`` raise the fixed refusal; the same calls with
  ``trust_remote_code=False`` neither import the files nor write the marker; the marker never exists; a clean stub
  folder's config still loads;
* the manifest check (``runtime_manifest.check_records``, the function the build's manifest step
  calls) passes on the tree against the watermark record and the inputs records.

The watermark record is ``vllm-metal-patch.json`` and the transformers record ``code-patch.json``, each next to the
inputs record unless ``--vllm-metal-patch`` / ``--code-record`` name it.

Each failure is one line on stderr and the exit code is 1; success prints one "ok" line
for each check.
"""
from __future__ import annotations

import argparse
import importlib
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
from pathlib import Path

REFUSAL_TEXT = "This engine accepts text and images only."
#: What transformers' ``dynamic_module_utils`` raises (as ``RepositoryCodeRefused``) before it copies or imports a file
#: of a model repository or a model folder.
CODE_REFUSAL_TEXT = "Running a model repository's own code is not offered on a Mac."

#: (module, qualified name) of every loader and decoder that must refuse. Each calls
#: ``refuse_media()`` before it reads its arguments.
REFUSING = (
    ("vllm.multimodal.media.audio", "load_audio"),
    ("vllm.multimodal.media.audio", "load_audio_pyav"),
    ("vllm.multimodal.media.audio", "load_audio_soundfile"),
    ("vllm.multimodal.media.audio", "load_audio_torchcodec"),
    ("vllm.multimodal.media.audio", "AudioMediaIO.load_bytes"),
    ("vllm.multimodal.media.audio", "AudioMediaIO.load_base64"),
    ("vllm.multimodal.media.audio", "AudioMediaIO.load_file"),
    ("vllm.multimodal.media.audio", "AudioEmbeddingMediaIO.load_bytes"),
    ("vllm.multimodal.media.audio", "AudioEmbeddingMediaIO.load_base64"),
    ("vllm.multimodal.media.audio", "AudioEmbeddingMediaIO.load_file"),
    ("vllm.multimodal.media.video", "VideoMediaIO.load_bytes"),
    ("vllm.multimodal.media.video", "VideoMediaIO.load_base64"),
    ("vllm.multimodal.media.video", "VideoMediaIO.load_file"),
    ("vllm.multimodal.media.video", "VideoEmbeddingMediaIO.load_bytes"),
    ("vllm.multimodal.media.video", "VideoEmbeddingMediaIO.load_base64"),
    ("vllm.multimodal.media.video", "VideoEmbeddingMediaIO.load_file"),
    ("vllm.multimodal.media.image", "ImageEmbeddingMediaIO.load_bytes"),
    ("vllm.multimodal.media.image", "ImageEmbeddingMediaIO.load_base64"),
    ("vllm.multimodal.media.image", "ImageEmbeddingMediaIO.load_file"),
    ("vllm.multimodal.video_decoders", "decode_video"),
    ("vllm.multimodal.video_decoders.opencv", "decode_opencv"),
    ("vllm.multimodal.video_decoders.opencv", "OpenCVVideoBackendMixin.open_video_capture"),
    ("vllm.multimodal.video_decoders.opencv", "OpenCVVideoBackendMixin.demux_count_frames"),
    ("vllm.multimodal.video_decoders.torchcodec", "decode_torchcodec"),
    ("vllm.multimodal.video_decoders.pynvvideocodec", "decode_pynvvideocodec"),
    ("vllm.multimodal.video_decoders.deepstream", "decode_deepstream"),
)

#: Packages that must be gone from the tree.
REMOVED_PACKAGES = ("torchcodec", "orjson")

# A 2x2 JP2 file (the JPEG 2000 file format); the bare codestream is the part from
# its start marker FF4F FF51.
JP2 = bytes.fromhex(
    "0000000c6a5020200d0a870a00000014667479706a703220000000006a7032200000002d6a703268000000166968647200000002"
    "000000020003070700000000000f636f6c7201000000000010000000986a703263ff4fff51002f000000000002000000020000000"
    "000000000000000020000000200000000000000000003070101070101070101ff52000c00000001000104040001ff5c000740404"
    "84850ff640025000143726561746564206279204f70656e4a5045472076657273696f6e20322e352e34ff90000a00000000001d00"
    "01ff93cfb40400df800807df800807808080ffd9"
)
J2K = JP2[JP2.index(b"\xff\x4f\xff\x51") :]
# A 1x1 PNG.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de0000000c49444154789c63f8cfc0000003010100"
    "c9fe92ef0000000049454e44ae426082"
)


def _resolve(module: object, qualified: str):
    target = module
    for part in qualified.split("."):
        target = getattr(target, part)
    return target


def _placeholder_call(function):
    """Call *function* with None for every argument it needs."""
    parameters = inspect.signature(function).parameters.values()
    args = [None for p in parameters if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    kwargs = {p.name: None for p in parameters if p.default is p.empty and p.kind is p.KEYWORD_ONLY}
    return function(*args, **kwargs)


def removed_packages() -> list[str]:
    problems = []
    for name in REMOVED_PACKAGES:
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        problems.append(f"import {name} worked ({getattr(module, '__file__', '?')}); it must not be installed")
    return problems


LEFT_OUT = Path(__file__).resolve().parent / "left-out-packages.json"


def _normalised(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def left_out_packages(site: Path, listing: Path = LEFT_OUT) -> list[str]:
    """No package of *listing* is in the tree: dist-info, top-level import names, venv/bin scripts."""
    packages = json.loads(listing.read_text(encoding="utf-8"))["packages"]
    wanted = {_normalised(p["name"]): p for p in packages}
    bin_dir = site.parents[2] / "bin"
    top = {p["name"]: set(p["top_level"]) for p in packages}
    scripts = {p["name"]: set(p["scripts"]) for p in packages}
    problems = []
    for info in sorted(site.glob("*.dist-info")):
        name = info.name[: -len(".dist-info")].rsplit("-", 1)[0]
        package = wanted.get(_normalised(name))
        if package is None:
            continue
        problems.append(f"{info.name} is in the tree; {package['name']} must not be installed")
        try:
            rows = (info / "RECORD").read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for row in rows:
            path = row.rsplit(",", 2)[0] if row.count(",") >= 2 else row
            parts = path.split("/")
            if parts[:3] == ["..", "..", ".."] and len(parts) == 5 and parts[3] == "bin":
                scripts[package["name"]].add(parts[4])
            elif parts[0] != ".." and not parts[0].endswith(".dist-info") and len(parts) > 1:
                top[package["name"]].add(parts[0])
    for package in packages:
        name = package["name"]
        for entry in sorted(top[name]):
            hit = [c for c in (site / entry, site / f"{entry}.py") if c.exists()] or list(site.glob(f"{entry}.*.so"))
            if hit:
                problems.append(f"{hit[0].name} is in site-packages; it belongs to {name}, which must not be installed")
        for script in sorted(scripts[name]):
            if (bin_dir / script).exists() or (bin_dir / script).is_symlink():
                problems.append(f"bin/{script} is in the venv; it belongs to {name}, which must not be installed")
    return problems


def uuid_fallback() -> list[str]:
    """``_uuid`` is not in the image (it statically links LGPL code); uuid.py must fall back to pure Python."""
    try:
        module = importlib.import_module("_uuid")
    except ImportError:
        pass
    else:
        return [f"import _uuid worked ({getattr(module, '__file__', '?')}); the build removes it"]
    import uuid
    problems = []
    for name, version in (("uuid1", 1), ("uuid4", 4)):
        try:
            got = getattr(uuid, name)().version
        except Exception as error:  # noqa: BLE001 - any failure is the finding
            problems.append(f"uuid.{name}() failed without _uuid: {error!r}")
            continue
        if got != version:
            problems.append(f"uuid.{name}().version is {got}, not {version}")
    return problems


def refusals() -> list[str]:
    problems = []
    for module_name, qualified in REFUSING:
        label = f"{module_name}.{qualified}"
        try:
            function = _resolve(importlib.import_module(module_name), qualified)
        except Exception as error:  # noqa: BLE001
            problems.append(f"{label}: cannot be loaded: {type(error).__name__}: {error}")
            continue
        try:
            _placeholder_call(function)
        except Exception as error:  # noqa: BLE001
            if type(error).__name__ != "TextAndImagesOnlyError" or str(error) != REFUSAL_TEXT or not isinstance(error, ValueError):
                problems.append(f"{label}: raised {type(error).__name__}: {error}, not the fixed refusal")
        else:
            problems.append(f"{label}: returned instead of refusing")
    return problems


def images(site: Path) -> list[str]:
    problems = []
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError as error:
        return [f"PIL cannot be imported: {error}"]
    import PIL

    if not Path(PIL.__file__).resolve().is_relative_to(site.resolve()):
        problems.append(f"PIL comes from {PIL.__file__}, not from the built site")
    for label, data in (("JPEG 2000 file", JP2), ("JPEG 2000 codestream", J2K)):
        try:
            Image.open(io.BytesIO(data))
        except UnidentifiedImageError:
            continue
        except Exception as error:  # noqa: BLE001
            problems.append(f"PIL.Image.open on a {label} raised {type(error).__name__}, not UnidentifiedImageError")
        else:
            problems.append(f"PIL.Image.open opened a {label}")
    try:
        image = Image.open(io.BytesIO(PNG))
        image.load()
        if image.format != "PNG" or image.size != (1, 1):
            problems.append(f"the PNG opened as {image.format} {image.size}")
    except Exception as error:  # noqa: BLE001
        problems.append(f"PIL.Image.open on a PNG raised {type(error).__name__}: {error}")
    if (site / "PIL" / "Jpeg2KImagePlugin.py").exists():
        problems.append("PIL/Jpeg2KImagePlugin.py is still in the tree")
    return problems


IMPORTS = "import vllm, vllm.multimodal.image, vllm_metal"


def torchcodec_quiet(site: Path) -> list[str]:
    """Import vllm, its image module and vllm_metal in a fresh interpreter: it must succeed and
    print no word about torchcodec (neither a warning nor a traceback)."""
    code = f"import sys; sys.path.insert(0, {str(site)!r}); {IMPORTS}"
    run = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, check=False)
    output = run.stdout + run.stderr
    problems = []
    if run.returncode != 0:
        problems.append(f"`{IMPORTS}` failed ({run.returncode}): {output.strip().splitlines()[-1] if output.strip() else 'no output'}")
    if "torchcodec" in output.lower():
        line = next(l for l in output.splitlines() if "torchcodec" in l.lower())
        problems.append(f"`{IMPORTS}` printed about torchcodec: {line.strip()}")
    return problems


def second_text() -> list[str]:
    try:
        module = importlib.import_module("vllm.multimodal.text_and_images_only")
    except Exception as error:  # noqa: BLE001
        return [f"vllm.multimodal.text_and_images_only cannot be loaded: {type(error).__name__}: {error}"]
    second = getattr(module, "VISION_CHUNK_REFUSAL_TEXT", None)
    if not isinstance(second, str) or not second:
        return ["VISION_CHUNK_REFUSAL_TEXT is missing"]
    problems = []
    if second == REFUSAL_TEXT or getattr(module, "REFUSAL_TEXT", None) != REFUSAL_TEXT:
        problems.append("the second text is the same as the first, or the first is not the fixed text")
    if "text and images" in second.lower():
        problems.append("the second text says text and images are accepted")
    for label, modalities, want in (("vision_chunk", ["vision_chunk"], second), ("audio", ["audio"], REFUSAL_TEXT), ("video", ["video"], REFUSAL_TEXT)):
        try:
            module.refuse_modalities_but_image(modalities)
        except Exception as error:  # noqa: BLE001
            if str(error) != want or not isinstance(error, ValueError):
                problems.append(f"the modality wall raised {str(error)!r} for {label}, not {want!r}")
        else:
            problems.append(f"the modality wall let {label} through")
    return problems


def combined_outcomes() -> tuple[dict[str, str], list[str]]:
    """The refusals of audio, video and the combined image-and-video input, from the real code.

    ``MultiModalItemTracker.add`` (the chat parser's tracker) and ``InputProcessor._validate_model_input``
    (the engine's input layer) are called as they are; only the model config (``hf_config`` with
    ``use_unified_vision_chunk``) and the engine object (``_validate_prompt_len`` that accepts everything)
    are stand-ins. A refusal counts only as the exact ``TextAndImagesOnlyError`` with the exact text; any
    other exception is a later, ordinary check of the stand-in and counts as "not refused".

    Returns what each call did (its label and the refusal text, or "not refused") and the problems.
    """
    try:
        from vllm.multimodal import text_and_images_only as refusals_module
        from vllm.renderers.chat_utils.item_tracker import MultiModalItemTracker
        from vllm.v1.engine.input_processor import InputProcessor
    except Exception as error:  # noqa: BLE001
        return {}, [f"the tracker or the input layer cannot be loaded: {type(error).__name__}: {error}"]
    first = getattr(refusals_module, "REFUSAL_TEXT", None)
    second = getattr(refusals_module, "VISION_CHUNK_REFUSAL_TEXT", None)
    error_class = refusals_module.TextAndImagesOnlyError
    outcomes: dict[str, str] = {}
    problems = []

    def check(label: str, call, want: str | None) -> None:
        try:
            call()
        except Exception as error:  # noqa: BLE001
            refused = type(error) is error_class
            got = str(error) if refused else None
        else:
            refused, got = False, None
        outcomes[label] = repr(got) if refused else "not refused"
        if want is None and refused:
            problems.append(f"{label}: refused with {got!r}, must pass")
        elif want is not None and got != want:
            problems.append(f"{label}: {'refused with ' + repr(got) if refused else 'not refused'}, expected {want!r}")

    for unified in (True, False):
        for modality in ("image", "video", "audio"):
            model_config = types.SimpleNamespace(hf_config=types.SimpleNamespace(use_unified_vision_chunk=unified), multimodal_config=None)
            tracker = MultiModalItemTracker(model_config)
            want = second if modality == "image" and unified else None if modality == "image" else first
            check(f"tracker.add({modality!r}) with use_unified_vision_chunk={unified}", lambda t=tracker, m=modality: t.add(m, (object(), None)), want)
    engine = types.SimpleNamespace(_validate_prompt_len=lambda *args, **kwargs: None)
    for modality, want in (("vision_chunk", second), ("video", first), ("audio", first), ("image", None)):
        prompt = {
            "type": "multimodal", "prompt_token_ids": [1, 2, 3],
            "mm_placeholders": {modality: []}, "mm_hashes": {modality: []}, "mm_kwargs": {modality: []},
        }
        check(f"_validate_model_input({modality!r})", lambda p=prompt: InputProcessor._validate_model_input(engine, p, "decoder"), want)
    return outcomes, problems


#: The one environment switch of the vLLM-Metal platform that selects how a model is loaded. It does not
#: change a refusal: the check runs once for each accepted value and every run must give the first run's result.
LOAD_MODE_VARIABLE = "VLLM_METAL_MULTIMODAL_MODE"
#: The values the pinned vllm-metal accepts (``vllm_metal/envs.py``: ``MULTIMODAL_MODES``, read through ``_choice``).
LOAD_MODES = ("auto", "multimodal-native", "text-only")
#: A value outside the set: reading the variable with it must raise ValueError.
UNKNOWN_MODE = "audio"
#: What the checks saw, for the record: filled by ``mode_set`` and ``combined_input``.
MODE_RECORD: dict = {}


def mode_set() -> list[str]:
    """``vllm_metal.envs.MULTIMODAL_MODES`` is exactly ``LOAD_MODES``; every one of them is read back as
    itself; a fourth value raises ValueError."""
    try:
        from vllm_metal import envs
    except Exception as error:  # noqa: BLE001
        return [f"vllm_metal.envs cannot be loaded: {type(error).__name__}: {error}"]
    problems = []
    try:
        found = tuple(getattr(envs, "MULTIMODAL_MODES"))
    except (AttributeError, TypeError):
        return ["vllm_metal.envs has no MULTIMODAL_MODES"]
    if found != LOAD_MODES:
        extra = [value for value in found if value not in LOAD_MODES]
        missing = [value for value in LOAD_MODES if value not in found]
        problems.append(
            f"vllm_metal.envs.MULTIMODAL_MODES is {found}, expected {LOAD_MODES}"
            f" (not expected: {', '.join(map(repr, extra)) or 'none'}; missing: {', '.join(map(repr, missing)) or 'none'})"
        )
    saved = os.environ.get(LOAD_MODE_VARIABLE)
    try:
        for value in LOAD_MODES:
            os.environ[LOAD_MODE_VARIABLE] = value
            try:
                got = getattr(envs, LOAD_MODE_VARIABLE)
            except Exception as error:  # noqa: BLE001
                problems.append(f"{LOAD_MODE_VARIABLE}={value} raised {type(error).__name__}: {error}")
            else:
                if got != value:
                    problems.append(f"{LOAD_MODE_VARIABLE}={value} was read as {got!r}")
        os.environ[LOAD_MODE_VARIABLE] = UNKNOWN_MODE
        try:
            getattr(envs, LOAD_MODE_VARIABLE)
        except ValueError:
            pass
        except Exception as error:  # noqa: BLE001
            problems.append(f"{LOAD_MODE_VARIABLE}={UNKNOWN_MODE} raised {type(error).__name__}, not ValueError")
        else:
            problems.append(f"{LOAD_MODE_VARIABLE}={UNKNOWN_MODE} was accepted; it must raise ValueError")
    finally:
        if saved is None:
            os.environ.pop(LOAD_MODE_VARIABLE, None)
        else:
            os.environ[LOAD_MODE_VARIABLE] = saved
    if not problems:
        MODE_RECORD["accepted"] = list(LOAD_MODES)
        MODE_RECORD["refused_probe"] = {UNKNOWN_MODE: "ValueError"}
    return problems


def combined_input(site: Path) -> list[str]:
    """``combined_outcomes`` in this process, and again for each accepted value of the model-loading switch,
    each in a fresh interpreter."""
    outcomes, problems = combined_outcomes()
    runs: dict[str, str] = {}
    for value in LOAD_MODES:
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
        env[LOAD_MODE_VARIABLE] = value
        run = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--site", str(site), "--outcomes"],
            capture_output=True, text=True, env=env, check=False,
        )
        try:
            again = json.loads(run.stdout)["outcomes"]
        except (ValueError, KeyError, TypeError):
            tail = (run.stderr.strip().splitlines() or ["no output"])[-1]
            problems.append(f"the run with {LOAD_MODE_VARIABLE}={value} failed ({run.returncode}): {tail}")
            continue
        if again != outcomes:
            differing = sorted(label for label in set(again) | set(outcomes) if again.get(label) != outcomes.get(label))
            problems.append(f"the result with {LOAD_MODE_VARIABLE}={value} differs for {differing[0]}: {outcomes.get(differing[0])} / {again.get(differing[0])}")
        else:
            runs[value] = f"the same {len(outcomes)} results as the first run"
    if not problems:
        MODE_RECORD["runs"] = runs
    return problems


def write_mode_record(record: Path) -> list[str]:
    """The accepted set and the outcome of each value, in the vllm-metal entry of the inputs record."""
    try:
        entries = json.loads(record.read_text(encoding="utf-8"))
        entry, = (item for item in entries if item.get("package") == "vllm-metal")
        entry["multimodal_modes"] = {"variable": LOAD_MODE_VARIABLE, **MODE_RECORD}
        record.write_text(json.dumps(entries, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    except (OSError, ValueError, TypeError) as error:
        return [f"{record}: cannot record the multimodal modes: {error}"]
    return []


#: Runs in the fresh interpreter of ``repository_code``: argv = site, stub folder, clean folder, marker file, tokenizer-only folder.
_CODE_PROBE = r'''
import json, os, sys
sys.path.insert(0, sys.argv[1])
folder, clean, marker, tokenizer_only = sys.argv[2:6]
import transformers
from transformers import AutoConfig, AutoProcessor, AutoTokenizer
out = {"true": {}, "false": {}}
cases = (
    ("AutoConfig", AutoConfig, folder), ("AutoTokenizer", AutoTokenizer, folder), ("AutoProcessor", AutoProcessor, folder),
    ("AutoTokenizer (auto_map in tokenizer_config.json only)", AutoTokenizer, tokenizer_only),
    ("AutoProcessor (auto_map in tokenizer_config.json only)", AutoProcessor, tokenizer_only),
)
for label, trust in (("true", True), ("false", False)):
    for name, auto, where in cases:
        try:
            auto.from_pretrained(where, trust_remote_code=trust)
            out[label][name] = ["returned", ""]
        except BaseException as error:
            out[label][name] = [type(error).__name__, str(error)]
try:
    out["clean"] = AutoConfig.from_pretrained(clean).model_type
except BaseException as error:
    out["clean"] = "%s: %s" % (type(error).__name__, error)
out["marker"] = os.path.exists(marker)
print("PROBE" + json.dumps(out))
'''


def repository_code(site: Path) -> list[str]:
    """``AutoConfig``, ``AutoTokenizer`` and ``AutoProcessor`` refuse a folder's own code and import none of it."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder, clean, home, work, only = (root / name for name in ("stub", "clean", "hf-home", "cwd", "tokenizer-only"))
        for path in (folder, clean, home, work, only):
            path.mkdir()
        marker = root / "marker"
        writes = f"open({str(marker)!r}, 'a').write('imported')\n"
        (folder / "cfg.py").write_text(writes, encoding="utf-8")
        (folder / "tok.py").write_text(writes, encoding="utf-8")
        (folder / "config.json").write_text(
            json.dumps({"model_type": "bert", "auto_map": {"AutoConfig": "cfg.Config", "AutoModel": "cfg.Model"}}), encoding="utf-8")
        (folder / "tokenizer_config.json").write_text(
            json.dumps({"tokenizer_class": "BertTokenizer", "auto_map": {"AutoTokenizer": ["tok.Tokenizer", None], "AutoProcessor": "tok.Processor"}}),
            encoding="utf-8")
        (clean / "config.json").write_text(json.dumps({"model_type": "bert"}), encoding="utf-8")
        # The same stub with no auto_map in config.json, so the tokenizer and the processor reach the code on their own.
        (only / "tok.py").write_text(writes, encoding="utf-8")
        (only / "config.json").write_text(json.dumps({"model_type": "bert"}), encoding="utf-8")
        shutil.copy(folder / "tokenizer_config.json", only / "tokenizer_config.json")
        env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root), "HF_HUB_OFFLINE": "1", "HF_HOME": str(home)}
        run = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _CODE_PROBE, str(site), str(folder), str(clean), str(marker), str(only)],
            capture_output=True, text=True, env=env, cwd=work, check=False, timeout=600,
        )
        lines = [line for line in run.stdout.splitlines() if line.startswith("PROBE")]
        if not lines:
            tail = (run.stderr.strip().splitlines() or ["no output"])[-1]
            return [f"the probe failed ({run.returncode}): {tail}"]
        seen = json.loads(lines[-1][len("PROBE"):])
        problems = []
        for name, (kind, text) in seen["true"].items():
            if kind != "RepositoryCodeRefused" or text != CODE_REFUSAL_TEXT:
                problems.append(f"{name}.from_pretrained(trust_remote_code=True): {kind}: {text[:120]}, not the fixed refusal")
        for name, (kind, text) in seen["false"].items():
            if kind == "RepositoryCodeRefused" or text == CODE_REFUSAL_TEXT:
                problems.append(f"{name}.from_pretrained(trust_remote_code=False) raised the refusal; it must not reach the code path")
        if seen["marker"] or marker.exists():
            problems.append("a file of the model folder was imported (the marker file exists)")
        if seen["clean"] != "bert":
            problems.append(f"a clean folder's config does not load: {seen['clean']}")
        return problems


def manifest_check(
    site: Path, record: Path, watermark: Path | None, patches: Path | None, code: Path | None = None, code_patches: Path | None = None,
) -> list[str]:
    """The manifest step's own check (``runtime_manifest.check_records``) on the built tree."""
    import runtime_manifest

    watermark = watermark or record.parent / "vllm-metal-patch.json"
    code = code or record.parent / "code-patch.json"
    try:
        watermark_record = json.loads(watermark.read_text(encoding="utf-8"))
        inputs_records = json.loads(record.read_text(encoding="utf-8"))
        code_records = json.loads(code.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return [f"cannot read the records: {error}"]
    try:
        runtime_manifest.check_records(site, watermark_record, inputs_records, patches or runtime_manifest.INPUTS, code_records, code_patches or runtime_manifest.CODE)
    except SystemExit as error:
        return [str(error)]
    return []


def code_records(site: Path, code: Path) -> list[str]:
    """The transformers record: one record, for transformers, claiming ``repository_code: refused``, with its files as recorded."""
    from vllm_metal_patch import result_problems

    try:
        entries = json.loads(code.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return [f"{code}: cannot be read: {error}"]
    if not isinstance(entries, list) or [e.get("package") for e in entries] != ["transformers"]:
        return [f"{code}: expected one record, for transformers"]
    problems = []
    for entry in entries:
        for line in result_problems(site, entry["files"]):
            problems.append(f"{entry['name']}: {line}")
        if entry.get("capabilities", {}).get("repository_code") != "refused":
            problems.append(f"{entry['name']}: the record does not claim repository_code refused")
    return problems


def records(site: Path, record: Path, code: Path | None = None) -> list[str]:
    from vllm_metal_patch import result_problems

    try:
        entries = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return [f"{record}: cannot be read: {error}"]
    if not isinstance(entries, list) or sorted(e.get("package", "") for e in entries) != ["vllm", "vllm-metal"]:
        return [f"{record}: expected one record each for vllm and vllm-metal"]
    problems = []
    for entry in entries:
        for line in result_problems(site, entry["files"]):
            problems.append(f"{entry['name']}: {line}")
        if entry.get("capabilities", {}).get("input_modalities") != "text-and-images-only":
            problems.append(f"{entry['name']}: the record does not claim text-and-images-only")
    return problems + code_records(site, code or record.parent / "code-patch.json")


CHECKS = (
    ("torchcodec and orjson are not installed", lambda args: removed_packages()),
    ("none of the packages in left-out-packages.json is in the tree", lambda args: left_out_packages(args.site)),
    ("_uuid is not importable and uuid1 and uuid4 work without it", lambda args: uuid_fallback()),
    ("every audio and video loader and decoder refuses", lambda args: refusals()),
    ("Pillow refuses JPEG 2000 and opens a PNG", lambda args: images(args.site)),
    ("the patch records match the tree", lambda args: records(args.site, args.record, args.code_record)),
    ("loading a model folder's own code is refused by AutoConfig, AutoTokenizer and AutoProcessor", lambda args: repository_code(args.site)),
    ("importing vllm, vllm.multimodal.image and vllm_metal logs no torchcodec warning", lambda args: torchcodec_quiet(args.site)),
    ("the second refusal text exists and differs from the first", lambda args: second_text()),
    ("VLLM_METAL_MULTIMODAL_MODE accepts exactly auto, multimodal-native and text-only", lambda args: mode_set()),
    ("the combined image-and-video input and audio and video are refused by the tracker and the input layer", lambda args: combined_input(args.site)),
    ("the manifest check passes on the tree", lambda args: manifest_check(args.site, args.record, args.vllm_metal_patch, args.inputs_patches, args.code_record, args.code_patches)),
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--site", type=Path, required=True)
    parser.add_argument("--record", type=Path, default=None)
    parser.add_argument("--vllm-metal-patch", type=Path, default=None)
    parser.add_argument("--code-record", type=Path, default=None)
    parser.add_argument("--inputs-patches", type=Path, default=None)
    parser.add_argument("--code-patches", type=Path, default=None)
    parser.add_argument("--outcomes", action="store_true", help="print the outcomes of the combined-input calls as JSON (used by the check itself)")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(args.site))
    sys.path.insert(1, str(Path(__file__).resolve().parent))
    if args.record is None and not args.outcomes:
        parser.error("--record is required")
    if args.outcomes:
        outcomes, _ = combined_outcomes()
        print(json.dumps({"outcomes": outcomes}))
        return 0
    failed = False
    for label, check in CHECKS:
        problems = check(args)
        if problems:
            failed = True
            for line in problems:
                print(f"FAIL {label}: {line}", file=sys.stderr)
        else:
            print(f"ok  {label}")
    if not failed:
        for line in write_mode_record(args.record):
            failed = True
            print(f"FAIL the record of the multimodal modes: {line}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
