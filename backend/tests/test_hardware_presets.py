"""The console preselects the vLLM image the server's hardware probe recommends.

The Docker Hub vLLM image is x86_64 only. An NVIDIA Arm server (GB10, Grace) is offered the NGC build first,
as a machine of that kind already is (``admin/system/views.py``); the start picks the same image
(``adapters/vllm.py`` recommended_image).
"""

from __future__ import annotations

import pytest

from faden_backend.services.gpu.types import GpuMetrics, GpuVendor
from faden_backend.services.llm.adapters import vllm as vllm_adapter_module
from faden_backend.settings import settings
from faden_backend.web.api.admin.hardware import views
from tests.test_llm_adapters import _inventory


@pytest.mark.parametrize(
    ("machine", "image"),
    [
        ("aarch64", settings.default_vllm_nvidia_arm_image),
        ("arm64", settings.default_vllm_nvidia_arm_image),
        ("x86_64", settings.default_vllm_image),
    ],
)
async def test_the_server_s_gpu_is_offered_the_image_it_can_run(
    monkeypatch: pytest.MonkeyPatch, machine: str, image: str,
) -> None:
    monkeypatch.setattr(vllm_adapter_module.platform, "machine", lambda: machine)
    monkeypatch.setattr(views, "detect_gpus", lambda: _inventory(GpuVendor.NVIDIA))
    monkeypatch.setattr(views, "collect_gpu_metrics", GpuMetrics)
    monkeypatch.setattr(settings, "vllm_image_presets", "[]")

    info = await views.hardware_info(None)  # type: ignore[arg-type]

    assert info.recommended_vllm_image == image
    assert [p.image for p in info.vllm_image_presets if p.is_recommended] == [image]
    assert info.gpu.primary_vendor == "nvidia"  # the GPU is still reported as it was found


async def test_another_vendor_on_arm_is_not_offered_the_nvidia_build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vllm_adapter_module.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(views, "detect_gpus", lambda: _inventory(GpuVendor.AMD))
    monkeypatch.setattr(views, "collect_gpu_metrics", GpuMetrics)
    monkeypatch.setattr(settings, "vllm_image_presets", "[]")

    info = await views.hardware_info(None)  # type: ignore[arg-type]

    assert info.recommended_vllm_image is None
    assert [p.image for p in info.vllm_image_presets if p.is_recommended] == []
