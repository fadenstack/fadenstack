"""Public driver registry contract for names and entry points."""

import pytest
from tests.seam_test_driver.conftest import register_seam_test_drivers  # noqa: F401

from faden_backend.services.inference.registry import registry


@pytest.mark.usefixtures("register_seam_test_drivers")
def test_driver_labels() -> None:
    assert registry.label("ray") == "Ray"
    assert registry.label("vllm-metal") == "Mac (vLLM Metal)"
    assert registry.label("vllm") == "vllm"
    assert registry.label("seam-test") == "Seam test"
