"""Catalogue fields for native runtimes and compatibility with shipped entries."""

import json
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from faden_backend.db.models.node_control import InfraNode
from faden_backend.services.inference import bundles
from tests.test_native_bundles import MAC

RUNTIME_IMAGE = Path(__file__).resolve().parents[2] / "runtime-image"
MAC_MANIFEST = RUNTIME_IMAGE / "runtime-manifest-darwin-arm64-vllm-metal0.34.0.json"
MAC_034 = "faden-native-vllm-metal-darwin-arm64-vllm0.34.0"
MAC_035 = "faden-native-vllm-metal-darwin-arm64-vllm0.35.0"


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


def mac_node(version: str) -> InfraNode:
    return InfraNode(id=uuid.uuid4(), capabilities_json={**MAC, "os": f"macOS-{version}-arm64-arm-64bit"})


def newer_mac_entry(entry: dict, floor: str, channel: str = "stable") -> dict:
    entry["runtime_id"] = MAC_035
    entry["target_hardware"].update(min_os="macOS 27", min_os_version=floor)
    entry["certification"].update(overall_status="passed", channel=channel)
    entry["stack_components"].update(vllm="0.35.0", vllm_metal="0.35.0")
    entry["native"]["engines"].update(vllm="0.35.0+cpu", vllm_metal="0.35.0")
    return entry


@pytest.mark.parametrize(
    ("version", "channel", "expected", "defaults"),
    [
        ("26.1", "stable", MAC_034, {MAC_034, MAC_035}),
        ("27.0", "preview", MAC_034, {MAC_034}),
        ("27.0", "stable", MAC_035, {MAC_034, MAC_035}),
    ],
)
def test_mac_runtime_defaults_respect_the_entry_floor_and_channel(
    tmp_path: Path, mac_entry: dict, version: str, channel: str, expected: str, defaults: set[str],
) -> None:
    registry = bundles.RuntimeBundleRegistry()
    entry = newer_mac_entry(mac_entry, "27.0", channel)
    registry.register_bundle(bundles.load_bundle_manifest(write_entry(tmp_path / "newer-mac.json", entry)))

    runtime = registry.resolve_for_node(mac_node(version), driver="standalone")

    assert runtime is not None
    assert runtime.bundle_id == expected
    assert registry.defaults() & {MAC_034, MAC_035} == defaults
    assert bundles._FLAVORS["darwin-arm64"]["target_architecture"].min_os_version == "26.0"  # noqa: SLF001


@pytest.mark.parametrize(
    ("floor", "version", "expected"),
    [
        ("27.0", "26.1", (False, "OS version too old: bundle needs darwin 27.0 or later, node reports 26.1")),
        ("27.0", "27", (True, "Node is fully compatible with runtime bundle")),
        ("27", "27.0", (True, "Node is fully compatible with runtime bundle")),
        ("27.0.0.1", "27.0.0", (False, "OS version too old: bundle needs darwin 27.0.0.1 or later, node reports 27.0.0")),
    ],
)
def test_node_version_is_compared_to_its_runtime_floor(
    tmp_path: Path, mac_entry: dict, floor: str, version: str, expected: tuple[bool, str],
) -> None:
    registry = bundles.RuntimeBundleRegistry()
    entry = newer_mac_entry(mac_entry, floor)
    bundle = bundles.load_bundle_manifest(write_entry(tmp_path / "newer-mac.json", entry))
    registry.register_bundle(bundle)

    assert bundle.target_architecture.min_os_version == floor
    assert registry.validate_node_compatibility(bundle, mac_node(version)) == expected


def test_mac_floor_must_be_a_dotted_version(tmp_path: Path, mac_entry: dict) -> None:
    entry = newer_mac_entry(mac_entry, "macOS 27")
    path = write_entry(tmp_path / "newer-mac.json", entry)

    with pytest.raises(bundles.BundleValidationError, match=rf"{re.escape(MAC_035)}.*min_os_version"):
        bundles.load_bundle_manifest(path)
