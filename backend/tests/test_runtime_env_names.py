"""The one list of environment variables for Ray and its models (``runtime_env_names``).

It governs a cluster's ``node_env_vars`` when the cluster is saved and when it
starts, a deployment's env vars when it is saved and when it starts, and the
agent on the machine. Deny by default (ASVS 5.0 V2.2.1): one test per class of
name the list refuses, and the names the product sets itself must all pass.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.containers import AuditEvent
from faden_backend.db.models.inference import InferenceEnvironment
from faden_backend.db.models.node_control import NodeCommandType
from faden_backend.services.inference import env_drops
from faden_backend.services.inference.bundles import default_bundle_registry, ray_start_env
from faden_backend.services.inference.drivers.ray import compiler, runtime_env_names
from faden_backend.services.inference.drivers.ray.schemas import (
    EnvironmentConfigRefused,
    check_environment_config,
)
from tests.test_inference_api import good_spec
from tests.test_inference_ray import _FakeNodeControl, _healthy_probe_result, _ray_driver, probe_env  # noqa: F401

MACHINES = ["10.0.0.5"]

#: Each class of name the list refuses, with names from it. Values are harmless
#: on purpose: the name alone is refused, whatever it is set to.
REFUSED = {
    "python start-up and import path": ["PYTHONPATH", "PYTHONSTARTUP", "PYTHONHOME", "PYTHONWARNINGS", "PYTHONINSPECT"],
    "libraries loaded into every process": ["LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT"],
    "shell start-up files": ["BASH_ENV", "ENV"],
    "plugins and loaders": [
        "VLLM_PLUGINS", "NCCL_NET_PLUGIN", "NCCL_TUNER_PLUGIN", "NCCL_PROFILER_PLUGIN", "NCCL_ENV_PLUGIN",
        "NCCL_GIN_PLUGIN", "CUDA_INJECTION64_PATH", "HSA_TOOLS_LIB", "UCX_MODULE_DIR",
    ],
    "config files and callables": ["VLLM_LOGGING_CONFIG_PATH", "NCCL_CONF_FILE", "RAY_RUNTIME_ENV_HOOK"],
    "hubs and endpoints": [
        "HF_ENDPOINT", "VLLM_USE_MODELSCOPE", "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3",
        "CLOUD_STORAGE_EMULATOR_ENDPOINT", "RAY_USAGE_STATS_REPORT_URL", "VLLM_HOST_IP",
    ],
    "proxies": ["HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy"],
    "caches and home folders": [
        "HF_HOME", "HF_HUB_CACHE", "HF_MODULES_CACHE", "TRITON_CACHE_DIR", "TRITON_HOME", "VLLM_CACHE_ROOT",
        "XDG_CACHE_HOME", "HOME", "TMPDIR",
    ],
    "offline mode": ["HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_DATASETS_OFFLINE"],
    "credentials": [
        "HF_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
        "AZURE_STORAGE_CONNECTION_STRING", "AZURE_STORAGE_ACCOUNT_KEY",
    ],
    "remote model stores": ["RUNAI_STREAMER_CONCURRENCY", "RUNAI_STREAMER_S3_USE_VIRTUAL_ADDRESSING", "GCS_ENDPOINT"],
    "TLS and authentication": [
        "RAY_AUTH_MODE", "RAY_USE_TLS", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "PYTHONHTTPSVERIFY",
    ],
    "Arrow file systems": ["ARROW_TRACING_BACKEND", "ARROW_LIBHDFS_DIR"],
    "development and debugging": [
        "VLLM_SERVER_DEV_MODE", "VLLM_ALLOW_RUNTIME_LORA_UPDATING", "VLLM_ALLOW_INSECURE_SERIALIZATION",
        "RAY_DEBUG_POST_MORTEM", "RAY_DEBUGGER_EXTERNAL",
    ],
    "files written": ["NCCL_DEBUG_FILE", "NCCL_TOPO_DUMP_FILE", "VLLM_DEBUG_DUMP_PATH"],
    "devices outside the allocation": ["CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "ZE_AFFINITY_MASK"],
    "Ray's usage reports": ["RAY_USAGE_STATS_ENABLED"],
}


def test_the_agent_has_the_same_file() -> None:
    """The agent is its own package, so the list is written twice: byte for byte the same text."""
    here = Path(runtime_env_names.__file__)
    agent = Path(__file__).resolve().parents[2] / "agent" / "faden_agent" / "ray" / "runtime_env_names.py"
    if not agent.exists():
        pytest.skip("the agent package is not next to the backend here")

    def text(p: Path) -> str:
        return p.read_bytes().decode("utf-8").replace("\r\n", "\n")

    assert text(here) == text(agent)


def test_every_name_the_product_sets_passes_the_agent() -> None:
    """Bundle tuning, diagnostics, Ray's usage switch and the network binding all reach Ray."""
    product: dict[str, str] = {}
    for bundle in default_bundle_registry._bundles.values():  # noqa: SLF001
        tuning = bundle.platform_tuning
        product.update(tuning.ray.env)
        product.update(tuning.nccl.env)
        product.update(tuning.diagnostics)
    assert product, "no bundle tuning found"
    product.update(ray_start_env({}))
    product.update({
        "NCCL_SOCKET_IFNAME": "enp1s0f0np0", "VLLM_HOST_IP": "10.0.0.5", "NCCL_IB_HCA": "rocep1s0f0",
        "UCX_NET_DEVICES": "rocep1s0f0:1", "VLLM_WSL2_ENABLE_PIN_MEMORY": "1",
    })
    product = {k: str(v) for k, v in product.items()}
    assert runtime_env_names.refused(product, runtime_env_names.AGENT_ACCEPTS) == []
    # The server's own names are not a cluster's or a deployment's to set.
    assert runtime_env_names.refused(product) == sorted(runtime_env_names.SERVER_SET)


@pytest.mark.parametrize("kind", sorted(REFUSED))
def test_each_class_of_name_is_refused_everywhere(kind: str) -> None:
    for name in REFUSED[kind]:
        env = {name: "1"}
        assert runtime_env_names.refused(env) == [name], (kind, name)
        with pytest.raises(EnvironmentConfigRefused, match=name):
            check_environment_config({"node_env_vars": env}, machine_addresses=MACHINES)
        spec = compiler.parse_inference_deployment_spec(good_spec(extensions={"env_vars": env}))
        with pytest.raises(compiler.DeploymentValidationError, match=name):
            compiler.validate_spec(spec)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("NCCL_SOCKET_IFNAME", "$(touch /tmp/x)"),
        ("NCCL_SOCKET_IFNAME", "eth0;id"),
        ("NCCL_IB_HCA", "../../lib/x.so"),
        ("NCCL_DEBUG", "INFO\nLD_PRELOAD=/x"),
        ("NCCL_BUFFSIZE", "1"),
        ("OMP_NUM_THREADS", "0"),
        ("RAY_ROTATION_BACKUP_COUNT", "-1"),
        ("PYTORCH_CUDA_ALLOC_CONF", "backend:/tmp/alloc.so"),
        ("VLLM_LOGGING_LEVEL", "info"),
        ("VLLM_LOGGING_LEVEL", "DEBUG"),
        ("VLLM_LOGGING_LEVEL", "INFO\n"),
        ("NCCL_IB_DISABLE", "1\n"),
        ("VLLM_WSL2_ENABLE_PIN_MEMORY", True),
        ("NCCL_DEBUG", None),
    ],
)
def test_a_listed_name_with_a_value_outside_its_rule_is_refused(name: str, value: object) -> None:
    assert runtime_env_names.refused({name: value}) == [name]


def test_listed_names_with_their_values_pass() -> None:
    env = {
        "NCCL_SOCKET_IFNAME": "^docker,lo", "NCCL_IB_HCA": "=mlx5_0:1,mlx5_1:1", "NCCL_DEBUG": "WARN",
        "NCCL_DEBUG_SUBSYS": "INIT,NET", "NCCL_BUFFSIZE": 16777216, "PYTORCH_CUDA_ALLOC_CONF": "expandable_segments:True",
        "VLLM_LOGGING_LEVEL": "INFO", "RAY_memory_monitor_refresh_ms": "0", "UCX_NET_DEVICES": "all",
    }
    assert runtime_env_names.refused(env) == []
    check_environment_config({"node_env_vars": {k: str(v) for k, v in env.items()}}, machine_addresses=MACHINES)


def test_a_saved_spec_keeps_only_the_names_the_list_accepts() -> None:
    spec = good_spec(extensions={
        "env_vars": {"VLLM_LOGGING_LEVEL": "INFO", "PYTHONPATH": "/m"},
        "runtime_env": {"env_vars": {"NCCL_NET_PLUGIN": "/m/x.so"}},
        "ray": {"runtime_env": {"env_vars": {"HF_HUB_OFFLINE": "0", "NCCL_DEBUG": "WARN"}}},
    })
    clean, dropped = env_drops.allowed_spec(spec)
    assert dropped == ["HF_HUB_OFFLINE", "NCCL_NET_PLUGIN", "PYTHONPATH"]
    assert clean["extensions"]["env_vars"] == {"VLLM_LOGGING_LEVEL": "INFO"}
    assert clean["extensions"]["runtime_env"]["env_vars"] == {}
    assert clean["extensions"]["ray"]["runtime_env"]["env_vars"] == {"NCCL_DEBUG": "WARN"}
    assert spec["extensions"]["env_vars"]["PYTHONPATH"] == "/m", "the stored spec is not changed"
    compiler.validate_spec(compiler.parse_inference_deployment_spec(clean))


def test_diffusers_trust_remote_kernels_is_refused_by_name() -> None:
    """Pinned by name: no save takes it, and a start drops it."""
    name = "DIFFUSERS_TRUST_REMOTE_KERNELS"
    env = {name: "1"}
    assert runtime_env_names.refused(env) == [name]
    with pytest.raises(EnvironmentConfigRefused, match=name):
        check_environment_config({"node_env_vars": env}, machine_addresses=MACHINES)
    spec = good_spec(extensions={"env_vars": env, "ray": {"runtime_env": {"env_vars": {**env, "NCCL_DEBUG": "WARN"}}}})
    with pytest.raises(compiler.DeploymentValidationError, match=name):
        compiler.validate_spec(compiler.parse_inference_deployment_spec(spec))
    # A start drops it and keeps the listed names.
    clean, dropped = env_drops.allowed_spec(spec)
    assert dropped == [name]
    assert clean["extensions"]["env_vars"] == {}
    assert clean["extensions"]["ray"]["runtime_env"]["env_vars"] == {"NCCL_DEBUG": "WARN"}
    compiler.validate_spec(compiler.parse_inference_deployment_spec(clean))


async def _dropped_events(dbsession: AsyncSession, target_id: str) -> list[AuditEvent]:
    rows = await dbsession.execute(
        select(AuditEvent).where(AuditEvent.action == env_drops.ACTION, AuditEvent.target_id == target_id)
    )
    return list(rows.scalars())


async def test_a_saved_cluster_starts_without_refused_names_and_says_so_once(
    probe_env: tuple[object, InferenceEnvironment, list[object]],  # noqa: F811
    dbsession: AsyncSession,
) -> None:
    _cp, env, _nodes = probe_env
    own = {"PYTHONPATH": "/srv/secret-value", "NCCL_DEBUG": "WARN"}
    env.config_json = {**(env.config_json or {}), "node_env_vars": own}
    for _ in range(2):
        env.generation += 1
        await dbsession.flush()
        fake = _FakeNodeControl(result_json=_healthy_probe_result())
        await _ray_driver().environment_manager.reconcile_environment(dbsession, env, node_control=fake)
        started = [
            command["payload"]
            for step in (NodeCommandType.START_RAY_HEAD, NodeCommandType.JOIN_RAY_CLUSTER)
            for command in fake.by_type(step.value)
        ]
        assert len(started) == 2
        for payload in started:
            assert "PYTHONPATH" not in payload["env"]
            assert payload["env"]["NCCL_DEBUG"] == "WARN"
    assert env.observed_status_json[env_drops.DROPPED_KEY] == ["PYTHONPATH"]
    events = await _dropped_events(dbsession, str(env.id))
    assert len(events) == 1, "once per change, not at every start"
    assert json.loads(events[0].metadata_json)["names"] == ["PYTHONPATH"]
    assert "secret-value" not in (events[0].metadata_json or "")
