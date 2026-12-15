"""Catalogue fields for native runtimes and compatibility with shipped entries."""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from faden_backend.services.inference import bundles

RUNTIME_IMAGE = Path(__file__).resolve().parents[2] / "runtime-image"
MAC_MANIFEST = RUNTIME_IMAGE / "runtime-manifest-darwin-arm64-vllm-metal0.34.0.json"
MAC_034 = "faden-native-vllm-metal-darwin-arm64-vllm0.34.0"


def test_shipped_mac_bundle_keeps_its_defaults() -> None:
    bundle = bundles.RuntimeBundleRegistry().get_bundle(MAC_034)

    assert bundle is not None
    assert bundle.runtime_capabilities.text_watermark is None
    assert bundle.native is not None
    assert bundle.native.patches.records == {}
    assert bundle.target_architecture.min_os_version == "26.0"
    assert bundle.native.patches.mlx_lm_fd_cap_raise_only is True
    assert bundle.artifact_ref == "ghcr.io/fadenstack/mac-runtime-arm64:vllm0.34.0-metal0.34.0-1"


PATCH_NAME = "vllm_metal_text_watermark"
PATCH_RECORD = {
    "wheel": "vllm_metal-0.35.0-py3-none-any.whl",
    "wheel_sha256": "a" * 64,
    "patch": "watermark.patch",
    "patch_sha256": "b" * 64,
}


@pytest.mark.parametrize(
    ("parent", "key", "value", "error"),
    [
        ((), "other", True, "extra_forbidden"),
        (("native",), "other", True, "extra_forbidden"),
        (("native", "patches"), "other", True, "extra_forbidden"),
        (("native", "patches", "records", PATCH_NAME), "other", True, "extra_forbidden"),
        (("native", "patches", "records", PATCH_NAME), "wheel_sha256", "A" * 64, "string_pattern_mismatch"),
        (("native", "patches", "records", PATCH_NAME), "patch_sha256", "b" * 63, "string_pattern_mismatch"),
        (("native", "patches", "records", PATCH_NAME), "wheel", "", "string_too_short"),
        (("native", "patches", "records", PATCH_NAME), "patch", "", "string_too_short"),
        (("native", "patches", "records", PATCH_NAME), "patch", None, "missing"),
        (("native", "patches"), PATCH_NAME, PATCH_RECORD, "extra_forbidden"),
        (("native",), "capabilities", {"text_watermark": True}, "extra_forbidden"),
        (("runtime_capabilities",), "other", True, "extra_forbidden"),
        (("runtime_capabilities",), "text_watermark", "gumbel/philox4x32-10-v1", "bool_type"),
    ],
    ids=[
        "bundle-extra", "native-extra", "patches-extra", "record-extra", "uppercase-hash", "short-hash",
        "empty-wheel", "empty-patch", "missing-patch", "old-patch-location", "old-capabilities-location",
        "unknown-capability", "in-layer-capability-value",
    ],
)
def test_bundle_models_refuse_invalid_fields(
    parent: tuple[str, ...], key: str, value: Any, error: str,
) -> None:
    bundle = bundles.RuntimeBundleRegistry().get_bundle(MAC_034)
    assert bundle is not None
    data = bundle.model_dump(mode="json")
    data["native"]["patches"]["records"] = {PATCH_NAME: dict(PATCH_RECORD)}
    data["runtime_capabilities"] = {"text_watermark": True}
    target = data
    for part in parent:
        target = target[part]
    if error == "missing":
        del target[key]
    else:
        target[key] = value

    with pytest.raises(ValidationError) as exc:
        bundles.RuntimeBundleManifest.model_validate(data)

    assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [((*parent, key), error)]


def write_entry(path: Path, entry: dict) -> Path:
    path.write_text(json.dumps(entry), encoding="utf-8")
    return path


@pytest.fixture
def mac_entry() -> dict:
    return json.loads(MAC_MANIFEST.read_text(encoding="utf-8"))


def test_catalogue_loads_declared_capability_and_patch_record(tmp_path: Path, mac_entry: dict) -> None:
    mac_entry["runtime_capabilities"] = {"text_watermark": True}
    mac_entry["native"]["patches"]["records"] = {PATCH_NAME: PATCH_RECORD}

    bundle = bundles.load_bundle_manifest(write_entry(tmp_path / "runtime-manifest-checked.json", mac_entry))

    assert bundle.runtime_capabilities.text_watermark is True
    assert bundle.native is not None
    assert bundle.native.patches.records[PATCH_NAME].model_dump(mode="json") == PATCH_RECORD
    assert bundle.native.patches.mlx_lm_fd_cap_raise_only is True


def test_catalogue_refuses_a_native_file_with_an_unknown_top_level_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_entry: dict,
) -> None:
    monkeypatch.setattr(bundles, "__file__", str(tmp_path / "backend/faden_backend/services/inference/bundles.py"))
    runtime_image = tmp_path / "runtime-image"
    runtime_image.mkdir()
    write_entry(runtime_image / MAC_MANIFEST.name, mac_entry)
    write_entry(runtime_image / "runtime-manifest-refused.json", {**mac_entry, "runtime_id": "refused", "other": True})

    with pytest.raises(bundles.BundleValidationError, match=r"runtime-manifest-refused\.json: .*other"):
        bundles.RuntimeBundleRegistry()


@pytest.mark.parametrize("path", sorted(RUNTIME_IMAGE.glob("runtime-manifest*.json")), ids=lambda path: path.name)
def test_each_shipped_manifest_loads_and_appears_in_the_catalogue(path: Path) -> None:
    runtime_id = json.loads(path.read_text(encoding="utf-8"))["runtime_id"]
    loaded = bundles.load_bundle_manifest(path)

    assert loaded.bundle_id == runtime_id
    assert bundles._catalogue()[runtime_id] == loaded  # noqa: SLF001
