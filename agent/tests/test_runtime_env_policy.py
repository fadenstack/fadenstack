"""The agent applies the list of environment variables again on the machine (``runtime_env_names``).

A server older than the list, or a cluster saved before it, can still send a
name the list refuses. Both ways the agent starts Ray -- the runtime container
and ``ray start`` on the host -- leave such a name out, and log the name, never
its value (ASVS 5.0 V2.2.1).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from faden_agent.ray.container import RayContainerRuntime, RuntimeBundleSpec
from faden_agent.ray.env_policy import runtime_env
from faden_agent.ray.manager import RayManager
from faden_agent.ray.runtime_env_names import (
    AGENT_ACCEPTS,
    SERVER_SET,
    SETTABLE,
    refused,
)
from tests.test_ray_container import _FakeRuntime, _payload

#: One name from each class the list refuses.
HOSTILE = {
    "PYTHONPATH": "/models/x",
    "LD_PRELOAD": "/models/x/evil.so",
    "BASH_ENV": "$(touch /tmp/x)",
    "VLLM_PLUGINS": "evil",
    "NCCL_NET_PLUGIN": "/models/x/libnccl-net.so",
    "CUDA_INJECTION64_PATH": "/models/x/inject.so",
    "VLLM_LOGGING_CONFIG_PATH": "/models/x/log.json",
    "HF_ENDPOINT": "http://203.0.113.9",
    "HF_HUB_OFFLINE": "0",
    "HTTPS_PROXY": "http://203.0.113.9:3128",
    "HF_TOKEN": "hf_secret_value",
    "AWS_ENDPOINT_URL_S3": "http://203.0.113.9",
    "ARROW_TRACING_BACKEND": "x",
    "RAY_USAGE_STATS_REPORT_URL": "http://203.0.113.9",
}
FINE = {"NCCL_DEBUG": "INFO", "RAY_memory_monitor_refresh_ms": "0", "VLLM_HOST_IP": "10.0.0.5"}


def test_the_lists_do_not_overlap_and_the_agent_takes_both() -> None:
    assert not set(SETTABLE) & set(SERVER_SET)
    assert set(AGENT_ACCEPTS) == set(SETTABLE) | set(SERVER_SET)


def test_refused_names_are_left_out_and_logged_without_values(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="faden_agent.ray.env_policy"):
        env = runtime_env(HOSTILE | FINE, where="test")
    assert env == FINE
    logged = " ".join(r.getMessage() for r in caplog.records)
    for name in HOSTILE:
        assert name in logged
    assert "hf_secret_value" not in logged and "203.0.113.9" not in logged


def test_diffusers_trust_remote_kernels_is_dropped_by_name(caplog: pytest.LogCaptureFixture) -> None:
    """Pinned by name: neither the runtime container nor the host start takes it."""
    name = "DIFFUSERS_TRUST_REMOTE_KERNELS"
    assert refused({name: "1"}, AGENT_ACCEPTS) == [name]
    with caplog.at_level(logging.WARNING, logger="faden_agent.ray.env_policy"):
        assert runtime_env({name: "1"} | FINE, where="test") == FINE
    assert name in " ".join(r.getMessage() for r in caplog.records)
    host = object.__new__(RayManager)
    host._token_file = Path("/t")
    assert name not in host.start_env({name: "1"} | FINE)


def test_a_value_outside_its_rule_is_left_out() -> None:
    assert runtime_env({"NCCL_SOCKET_IFNAME": "eth0;id", "NCCL_DEBUG": "WARN"}, where="test") == {"NCCL_DEBUG": "WARN"}
    assert refused({"RAY_USAGE_STATS_ENABLED": "1"}, AGENT_ACCEPTS) == ["RAY_USAGE_STATS_ENABLED"]


def test_ray_start_on_the_host_keeps_only_listed_names() -> None:
    host = object.__new__(RayManager)
    host._token_file = Path("/t")
    env = host.start_env(HOSTILE | FINE)
    assert env == FINE | {"RAY_AUTH_MODE": "token", "RAY_AUTH_TOKEN_PATH": str(Path("/t"))}


@pytest.mark.anyio()
async def test_the_runtime_container_keeps_only_listed_names() -> None:
    for how in ("bundle", "env"):
        runtime = _FakeRuntime()
        payload = _payload()
        if how == "bundle":
            payload["env"] = HOSTILE | FINE
        spec = RuntimeBundleSpec.from_payload(payload)
        container = RayContainerRuntime(runtime=runtime, token_path="/var/run/faden/ray/cluster.token")
        await container.ensure_container(spec, env=(HOSTILE | FINE) if how == "env" else None, ray_tls=False)
        env = runtime.runs[-1]["env"]
        assert not set(HOSTILE) & set(env), how
        for name, value in FINE.items():
            assert env[name] == value, (how, name)
        assert env["RAY_AUTH_MODE"] == "token", how
