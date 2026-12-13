"""Public driver registry contract for names and entry points."""

import pytest

from faden_backend.services.inference.registry import DriverRegistry, registry


def test_driver_labels() -> None:
    assert registry.label("ray") == "Ray"
    assert registry.label("vllm-metal") == "Mac (vLLM Metal)"
    assert registry.label("vllm") == "vllm"


def test_environment_per_machine_entry_point() -> None:
    driver = registry.entry_point("environment_per_machine")
    assert driver is registry.get("vllm-metal")
    assert driver is not None
    assert registry.entry_point("nope") is None

    local = DriverRegistry()
    local.register("first", driver)
    local.register("first", driver)
    second = type("SecondDriver", (driver,), {})
    with pytest.raises(ValueError):
        local.register("second", second)
    assert local.entry_point("environment_per_machine") is driver
    assert local.get("second") is None
