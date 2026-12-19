"""Catalogue fields for native runtimes and compatibility with shipped entries."""

import importlib.util
import json
import re
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import ValidationError

from faden_backend.db.models.node_control import InfraNode
from faden_backend.services.inference import bundles
from tests.golden.conftest import assert_golden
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


def test_catalogue_names_the_second_file_when_a_runtime_is_minted_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mac_entry: dict,
) -> None:
    monkeypatch.setattr(bundles, "__file__", str(tmp_path / "backend/faden_backend/services/inference/bundles.py"))
    runtime_image = tmp_path / "runtime-image"
    runtime_image.mkdir()
    write_entry(runtime_image / "runtime-manifest-first.json", mac_entry)
    write_entry(runtime_image / "runtime-manifest-second.json", mac_entry)

    with pytest.raises(bundles.BundleValidationError) as exc:
        bundles.RuntimeBundleRegistry()

    assert str(exc.value) == f"runtime-manifest-second.json: runtime {MAC_034} is minted twice"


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


@pytest.mark.parametrize("os_report", ["macOS", "macOS-unknown-arm64-arm-64bit"])
def test_mac_without_a_reported_version_cannot_use_a_runtime_with_a_floor(
    tmp_path: Path, mac_entry: dict, os_report: str,
) -> None:
    registry = bundles.RuntimeBundleRegistry()
    entry = newer_mac_entry(mac_entry, "27.0")
    newer = bundles.load_bundle_manifest(write_entry(tmp_path / "newer-mac.json", entry))
    registry.register_bundle(newer)
    shipped = registry.get_bundle(MAC_034)
    assert shipped is not None
    node = InfraNode(id=uuid.uuid4(), capabilities_json={**MAC, "os": os_report})

    assert registry.validate_node_compatibility(newer, node) == (
        False, "OS version too old: bundle needs darwin 27.0 or later, node reports no version",
    )
    assert registry.validate_node_compatibility(shipped, node) == (
        False, "OS version too old: bundle needs darwin 26.0 or later, node reports no version",
    )
    assert registry.resolve_for_node(node, driver="standalone") is None


@pytest.mark.parametrize("floor", ["macOS 27", "27.0beta", "27.", "27 0"])
def test_mac_floor_must_be_a_dotted_version(tmp_path: Path, mac_entry: dict, floor: str) -> None:
    entry = newer_mac_entry(mac_entry, floor)
    path = write_entry(tmp_path / "newer-mac.json", entry)

    with pytest.raises(bundles.BundleValidationError, match=rf"{re.escape(MAC_035)}.*min_os_version"):
        bundles.load_bundle_manifest(path)


@pytest.fixture(scope="module")
def minter() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mint_manifest", RUNTIME_IMAGE / "mac" / "mint_manifest.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_mac_build(build: Path, *, record: bool, declared: bool, kernel: str) -> None:
    smoke = {
        "python": "3.12.12", "vllm": "0.35.0+cpu", "vllm_metal": "0.35.0", "mlx": "0.32.5",
        "mlx_lm": "0.32.3.dev12+g4cfc64784", "torch": "2.16.0.dev20261130", "transformers": "5.25.1",
        "metal_available": True, "rlimit_nofile_before": [256, 1024], "rlimit_nofile_after": [2048, 1024],
        "watermark_kernel": kernel,
    }
    runtime = {
        "schema_version": "1.0.0",
        "kind": "python-venv",
        "target": {
            "os": "darwin", "cpu": "arm64", "accelerator": "apple", "capabilities": ["metal"],
            "min_os_version": "27.0",
        },
        "interpreter": {
            "implementation": "cpython", "version": "3.12.12", "abi": "cp312", "path": "python/bin/python3.12",
        },
        "pyvenv_home_rewrite": True,
        "venv": "venv",
        "entrypoint": ["venv/bin/python", "-m", "vllm.entrypoints.openai.api_server"],
        "engines": {key: smoke[key] for key in ("vllm", "vllm_metal", "mlx", "mlx_lm")},
        "stack": {key: smoke[key] for key in ("python", "torch", "transformers")},
        "patches": {"mlx_lm_fd_cap_raise_only": True},
        "lock_sha256": "c" * 64,
    }
    if record:
        runtime["patches"][PATCH_NAME] = PATCH_RECORD
    if declared:
        runtime["capabilities"] = {"text_watermark": "gumbel/philox4x32-10-v1"}
    write_entry(build / "RUNTIME-MANIFEST.json", runtime)
    write_entry(build / "digests.json", {
        "image": "r:t", "manifest_digest": "sha256:" + "1" * 64, "config_digest": "sha256:" + "2" * 64,
        "layer_digest": "sha256:" + "3" * 64, "size_bytes": 10, "unpacked_size_bytes": 40,
    })
    write_entry(build / "smoke.json", smoke)


@pytest.mark.parametrize(
    ("record", "declared", "kernel", "expected"),
    [
        (True, True, "ran: keyed draws repeat", True),
        (True, True, "failed: keyed draws differ", False),
        (False, False, "ran: keyed draws repeat", None),
        (True, False, "ran: keyed draws repeat", None),
        (False, True, "ran: keyed draws repeat", None),
    ],
    ids=["passed", "failed", "plain", "record-only", "declaration-only"],
)
def test_minted_mac_entry_loads_with_the_build_evidence(
    tmp_path: Path, minter: ModuleType, record: bool, declared: bool, kernel: str, expected: bool | None,
) -> None:
    write_mac_build(tmp_path, record=record, declared=declared, kernel=kernel)

    entry = minter.mint(tmp_path, status="uncertified", channel="preview")
    bundle = bundles.load_bundle_manifest(write_entry(tmp_path / "minted-mac.json", entry))

    assert bundle.bundle_id == MAC_035
    assert entry["target_hardware"]["min_os"] == "macOS 27"
    assert entry["target_hardware"]["min_os_version"] == "27.0"
    assert bundle.target_architecture.min_os_version == "27.0"
    assert bundle.runtime_capabilities.text_watermark is expected
    assert bundle.native is not None
    if expected is None:
        assert "runtime_capabilities" not in entry
    else:
        assert entry["runtime_capabilities"] == {"text_watermark": expected}
    if record:
        assert bundle.native.patches.records[PATCH_NAME].model_dump(mode="json") == PATCH_RECORD
    else:
        assert entry["native"]["patches"] == {"mlx_lm_fd_cap_raise_only": True}


def test_ray_catalogue_matches_its_recorded_bundles_without_runtime_capabilities() -> None:
    ray_bundles = bundles.RuntimeBundleRegistry().bundles_for_driver("ray")
    assert ray_bundles
    assert_golden("ray", "catalogue", "ray_bundles", {
        bundle.bundle_id: bundle.model_dump(mode="json", exclude={"runtime_capabilities"})
        for bundle in ray_bundles
    })
    for bundle in ray_bundles:
        assert bundle.runtime_capabilities.model_dump(mode="json") == {"text_watermark": None}
