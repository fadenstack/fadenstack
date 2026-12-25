"""Operators cannot reach code execution on the GPU machines through model or cluster settings.

An operator (a role an administrator hands out, not a superuser) may create and
edit deployments and clusters. What they write reaches vLLM's keyword arguments
and Ray's start-up on the machines, so a few settings are a superuser's:
``engine.config`` keys that run code or read node files, a Serve host that
redirects every chat, environment variables that switch Ray's security off.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import ControlPlaneDAO
from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.inference import engine_guard
from faden_backend.services.inference.drivers.ray import compiler
from faden_backend.services.inference.drivers.ray.schemas import (
    EnvironmentConfigRefused,
    RayEnvironmentConfig,
    check_environment_config,
)
from faden_backend.services.marketplace import recipes
from tests.conftest import REPO_ROOT
from tests.test_inference_api import good_spec, make_model

API = "/api/inference"


def _spec(**engine: Any) -> dict:
    return good_spec(engine={"name": "vllm", "config": engine})


# ── the rules, without a database ───────────────────────────────────────


@pytest.mark.parametrize(
    "key,value",
    [
        ("trust_remote_code", True),
        ("trust-remote-code", True),  # dashes are the command-line spelling
        ("allowed_local_media_path", "/etc"),
        ("scheduler_cls", "evil.module.Scheduler"),
        ("logits_processors", ["evil.module.Processor"]),
        ("worker_extension_cls", "evil.Worker"),
        ("tool_parser_plugin", "/tmp/parser.py"),
        ("kv_transfer_config", {"kv_connector": "X", "kv_connector_module_path": "evil"}),
        ("hf_token", "hf_secret"),
        ("otlp_traces_endpoint", "http://attacker:4317"),
        ("ssl_keyfile", "/etc/ssl/private/x.key"),
        ("tokenizer", "/etc/passwd"),
        ("tokenizer", "https://attacker.example/tok"),
        ("hf_config_path", "../../etc"),
        ("download_dir", "/home/someone"),
        ("chat_template", "/etc/shadow"),
        ("generation_config", "C:\\Users\\x"),
        ("hf_overrides", {"auto_map": {"AutoModel": "mod.Model"}}),
        ("hf_overrides", '{"architectures": ["X"], "auto_map": {"AutoConfig": "c.C"}}'),
        ("speculative_config", {"method": "draft_model", "model": "/etc/secret"}),
        ("compilation_config", {"cache_dir": "/etc/x", "pass_config": {"x_module_path": "evil"}}),
        # A logging configuration can import and call what it names (dictConfig).
        ("log_config_file", "/models/hub/some-repo/logging.json"),
        ("logging_config", {"pylogging_config_file": "/models/hub/some-repo/logging.json"}),
        # A compile cache is unpickled: not even one inside the model store.
        ("compilation_config", {"cache_dir": "/models/hub/some-repo/cache"}),
        ("compilation_config", '{"debug_dump_path": "/models/dump"}'),
        ("compilation_config", {"inductor_passes": {"p": "os.system"}}),
        ("compilation_config", {"backend": "pkg.compile"}),
        # Prompts in the log, tokens a request chooses, traces and addresses elsewhere.
        ("enable_log_requests", True),
        ("log_level", "DEBUG"),
        ("log_level", "notset"),
        ("enable_trace_replay", True),
        ("profiler_config", {"profiler": "torch", "torch_profiler_dir": "/models/traces"}),
        ("master_addr", "10.0.0.9"),
        ("data_parallel_address", "10.0.0.9"),
        ("spec_model", "/etc/secret"),
        ("enable_log_outputs", True),
        ("uvicorn_log_level", "trace"),
        ("uvicorn_log_level", "DEBUG"),
        ("disable_log_requests", False),
        # Off the list of tuning settings (deny by default).
        ("revision", "refs/pr/1"),
        ("device_ids", "0,1"),
        ("max_logprobs", 100),
        ("enable_sleep_mode", True),
        ("a_setting_a_later_vllm_adds", 1),
        # A tuning setting that chooses by name takes a plain name only.
        ("attention_backend", "my_package.backends.Custom"),
        ("tool_call_parser", "/models/parser.py"),
        ("quantization", {"name": "awq"}),
        ("linear_backend", ["cutlass", "pkg.module.Kernel"]),
    ],
)
def test_an_operator_may_not_set(key: str, value: Any) -> None:
    refused = engine_guard.guarded_settings({key: value})
    assert refused, f"{key}={value!r} should be refused"
    with pytest.raises(engine_guard.EngineSettingsRefused):
        engine_guard.check_spec(_spec(**{key: value}))


@pytest.mark.parametrize(
    "key,value",
    [
        ("trust_remote_code", False),  # off is always fine
        ("max_model_len", 32768),
        ("gpu_memory_utilization", 0.8),
        ("tool_call_parser", "hermes"),
        ("enable_auto_tool_choice", True),
        ("speculative_config", {"method": "mtp", "num_speculative_tokens": 3}),
        ("speculative_config", '{"method": "mtp"}'),
        ("compilation_config", {"custom_ops": ["+rms_norm"], "cudagraph_mode": "FULL"}),
        ("hf_overrides", {"max_position_embeddings": 131072}),
        ("tokenizer", "Qwen/Qwen3-8B"),  # a repository id is a model reference
        ("tokenizer", "/models/hub/some-tokenizer"),  # inside the model store
        ("chat_template", "{% for m in messages %}{{ m.content }}{% endfor %}"),
        ("chat_template", "/models/templates/chat.jinja"),
        ("served_model_name", "my-model"),
        ("enable_log_requests", False),
        ("enable_trace_replay", False),
        ("log_level", "INFO"),
        ("log_level", "WARNING"),
        ("compilation_config", {"backend": "inductor", "mode": 3}),
        ("spec_model", "Qwen/Qwen3-0.6B"),
        ("enable_log_outputs", False),
        ("uvicorn_log_level", "info"),
        ("disable_log_requests", True),
        ("max_model_len", 8192),
        ("tokenizer_mode", "mistral"),
        ("model_impl", "transformers"),
        ("attention_backend", "FLASH_ATTN"),
        ("quantization", "compressed-tensors"),
        ("kv_cache_dtype", "fp8_e4m3"),
        ("spec_method", "ngram"),
        ("spec_tokens", 3),
        ("load_format", "safetensors"),
        ("prefix_caching_hash_algo", "sha256_cbor"),
        ("enable_prefix_caching", False),
        ("served_model_name", "team/model-v1.5"),
    ],
)
def test_an_operator_may_set(key: str, value: Any) -> None:
    assert engine_guard.guarded_settings({key: value}) == {}
    engine_guard.check_spec(_spec(**{key: value}))


def test_a_path_that_climbs_out_of_the_store_is_outside_it() -> None:
    assert engine_guard.in_model_store("/models/a/b")
    assert not engine_guard.in_model_store("/models/../etc/passwd")
    assert not engine_guard.in_model_store("/modelsX/a")
    assert not engine_guard.in_model_store("file:///models/a")


def test_a_setting_a_superuser_made_may_stay_when_an_operator_saves() -> None:
    """The console sends the whole spec back; refusing the unchanged part would lock the deployment."""
    before = _spec(trust_remote_code=True, max_model_len=4096)
    after = _spec(trust_remote_code=True, max_model_len=8192)
    engine_guard.check_spec(after, previous=before)
    with pytest.raises(engine_guard.EngineSettingsRefused):
        engine_guard.check_spec(_spec(trust_remote_code=True, scheduler_cls="x.Y"), previous=before)
    with pytest.raises(engine_guard.EngineSettingsRefused):
        engine_guard.check_spec(_spec(max_model_len=4096, trust_remote_code=True), previous=_spec(max_model_len=1))


def test_a_model_outside_the_store_is_refused_for_an_operator() -> None:
    spec = good_spec(artifacts={"source": "local_path", "root_path": "/srv/other/model"})
    with pytest.raises(engine_guard.EngineSettingsRefused, match="root_path"):
        engine_guard.check_spec(spec)
    engine_guard.check_spec(good_spec(artifacts={"source": "local_path", "root_path": "/models/hub/m"}))


def test_the_message_says_what_the_setting_does() -> None:
    with pytest.raises(engine_guard.EngineSettingsRefused) as caught:
        engine_guard.check_spec(_spec(trust_remote_code=True))
    assert "Python code" in str(caught.value)
    assert "superuser" in str(caught.value)


# ── a recipe never switches it on ───────────────────────────────────────


def test_a_recipe_cannot_turn_on_remote_code() -> None:
    config, dropped = recipes.args_to_config(
        ["--trust-remote-code", "--tool-call-parser", "hermes", "--logits-processors", "x.Y"]
    )
    assert "trust_remote_code" not in config
    assert "logits_processors" not in config
    assert config["tool_call_parser"] == "hermes"
    assert "--trust-remote-code" in dropped


# ── values nobody may choose, superusers included ───────────────────────


@pytest.mark.parametrize("value", ["xxhash", "xxhash_cbor", " XXHash "])
def test_a_non_cryptographic_prefix_cache_hash_is_refused(value: str) -> None:
    why = engine_guard.refused_value("--prefix-caching-hash-algo", value)
    assert why and "not a cryptographic hash" in why
    assert engine_guard.refused_settings({"prefix_caching_hash_algo": value, "max_model_len": 1024}) == [why]


@pytest.mark.parametrize("value", ["sha256", "sha256_cbor", None])
def test_the_sha256_choices_pass(value: str | None) -> None:
    assert engine_guard.refused_value("prefix_caching_hash_algo", value) is None


@pytest.mark.parametrize("flag", ["--prefix-caching-hash", "--prefix-caching-hash-al", "prefix_caching"])
def test_a_shortened_flag_name_is_the_same_setting(flag: str) -> None:
    # vLLM's command line (argparse, allow_abbrev) reads these as --prefix-caching-hash-algo.
    assert engine_guard.refused_value(flag, "xxhash")
    assert engine_guard.refused_value(flag, "sha256") is None
    assert engine_guard.refused_value("--", "xxhash") is None


@pytest.mark.parametrize(("value", "reason"), [
    ("ipc_cache", "pickled Python objects"), (" IPC_Cache ", "pickled Python objects"),
    ("modelexpress", "ModelExpress server"),
])
def test_a_weight_loader_outside_the_model_store_is_refused(value: str, reason: str) -> None:
    for flag in ("--load-format", "load_format", "--load-form"):
        why = engine_guard.refused_value(flag, value)
        assert why and why.startswith("load_format") and reason in why
    assert engine_guard.refused_settings({"load_format": value, "max_model_len": 1024}) == [why]
    assert "load_format" not in engine_guard.without_refused({"load_format": value})


@pytest.mark.parametrize("value", ["shm", " SHM "])
def test_the_shared_memory_multimodal_cache_is_refused(value: str) -> None:
    from faden_backend.services.llm.service import _refuse_engine_values  # noqa: PLC0415

    for flag in ("--mm-processor-cache-type", "mm_processor_cache_type", "--mm-processor-cache-t"):
        why = engine_guard.refused_value(flag, value)
        assert why and why.startswith("mm_processor_cache_type") and "pickled Python objects" in why
    assert engine_guard.refused_settings({"mm_processor_cache_type": value, "max_model_len": 1024}) == [why]
    assert "mm_processor_cache_type" not in engine_guard.without_refused({"mm_processor_cache_type": value})
    with pytest.raises(ValueError, match="mm_processor_cache_type"):
        _refuse_engine_values({"extra_args": ["--mm-processor-cache-type", value.strip()]})
    assert engine_guard.refused_value("mm_processor_cache_type", "lru") is None


@pytest.mark.parametrize("value", ["auto", "safetensors", "pt", "npcache", "tensorizer", "runai_streamer", None])
def test_the_other_weight_loaders_pass(value: str | None) -> None:
    assert engine_guard.refused_value("load_format", value) is None


def test_refused_arguments_leave_the_command_line_in_both_spellings() -> None:
    kept, why = engine_guard.split_refused_arguments([
        "--prefix-caching-hash-algo", "xxhash", "--enforce-eager",
        "--prefix-caching-hash-algo=xxhash_cbor", "--prefix-caching-hash-algo", "sha256_cbor", "--max-num-seqs", "8",
    ])
    assert kept == ["--enforce-eager", "--prefix-caching-hash-algo", "sha256_cbor", "--max-num-seqs", "8"]
    assert len(why) == 2


def test_the_compiler_leaves_out_a_refused_value_saved_earlier() -> None:
    kwargs = compiler._engine_kwargs(
        engine_config={"prefix_caching_hash_algo": "xxhash", "max_model_len": 1024},
        tensor_parallel_size=None,
        pipeline_parallel_size=None,
    )
    assert "prefix_caching_hash_algo" not in kwargs
    assert kwargs["max_model_len"] == 1024


def test_a_recipe_cannot_choose_it() -> None:
    config, dropped = recipes.args_to_config(
        ["--prefix-caching-hash-algo", "xxhash", "--tool-call-parser", "hermes"]
    )
    assert "prefix_caching_hash_algo" not in config
    assert "--prefix-caching-hash-algo xxhash" in dropped
    assert config["tool_call_parser"] == "hermes"


def test_a_container_runtime_cannot_be_saved_with_it() -> None:
    from faden_backend.services.llm.service import _refuse_engine_values  # noqa: PLC0415

    with pytest.raises(ValueError, match="prefix_caching_hash_algo"):
        _refuse_engine_values({"engine_args": {"prefix-caching-hash-algo": "xxhash"}})
    with pytest.raises(ValueError, match="prefix_caching_hash_algo"):
        _refuse_engine_values({"extra_args": ["--prefix-caching-hash-algo=xxhash_cbor"]})
    with pytest.raises(ValueError, match="load_format"):
        _refuse_engine_values({"extra_args": ["--load-format", "ipc_cache"]})
    _refuse_engine_values({"engine_args": {"prefix-caching-hash-algo": "sha256"}, "extra_args": ["--enforce-eager"]})
    _refuse_engine_values(None)


def test_console_offers_the_same_choices() -> None:
    """The console leaves these choices out from its own copy; it must not drift from the guard."""
    listed = json.loads((REPO_ROOT / "frontend/app/lib/engine/refusedChoices.json").read_text(encoding="utf-8"))
    assert {key: sorted(values) for key, values in listed.items()} == {
        key: sorted(values) for key, values in engine_guard.REFUSED_VALUES.items()
    }


async def test_not_even_a_superuser_may_save_it(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    superuser = User(
        email=f"su-{uuid.uuid4().hex}@test.local", hashed_password="x",
        is_verified=True, is_active=True, is_superuser=True,
    )
    dbsession.add(superuser)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    env = await _cluster(dbsession, "guard-hash")
    model_id = await make_model(dbsession)

    def body(**engine: Any) -> dict:
        return {"environment_id": str(env.id), "model_id": str(model_id),
                "name": f"dep-{uuid.uuid4().hex[:8]}", "spec": _spec(**engine)}

    refused = await client.post(f"{API}/deployments", json=body(prefix_caching_hash_algo="xxhash"))
    assert refused.status_code == 409, refused.text
    assert "prefix_caching_hash_algo" in refused.json()["detail"]
    created = await client.post(f"{API}/deployments", json=body(prefix_caching_hash_algo="sha256_cbor"))
    assert created.status_code == 201, created.text


# ── the API: operator against superuser ─────────────────────────────────


async def _operator(dbsession: AsyncSession, fastapi_app: FastAPI) -> User:
    rbac = RbacDAO(dbsession)
    await rbac.seed_defaults()
    user = User(
        email=f"operator-{uuid.uuid4().hex}@test.local", hashed_password="x",
        is_verified=True, is_active=True, is_superuser=False,
    )
    dbsession.add(user)
    await dbsession.flush()
    await rbac.assign_role(user.id, (await rbac.get_role_by_name("operator")).id)
    fastapi_app.dependency_overrides[current_active_user] = lambda: user
    return user


async def _cluster(dbsession: AsyncSession, name: str) -> Any:
    from faden_backend.db.dao.inference_dao import EnvironmentDAO  # noqa: PLC0415

    cp = await ControlPlaneDAO(dbsession).create(name=f"cp-{name}", driver="ray")
    env = await EnvironmentDAO(dbsession).create(control_plane_id=cp.id, name=name)
    await dbsession.flush()
    return env


async def test_an_operator_cannot_create_a_deployment_that_runs_repository_code(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _operator(dbsession, fastapi_app)
    env = await _cluster(dbsession, "guard-create")
    model_id = await make_model(dbsession)

    def body(**engine: Any) -> dict:
        return {"environment_id": str(env.id), "model_id": str(model_id),
                "name": f"dep-{uuid.uuid4().hex[:8]}", "spec": _spec(**engine)}

    refused = await client.post(f"{API}/deployments", json=body(trust_remote_code=True))
    assert refused.status_code == 403, refused.text
    assert "trust_remote_code" in refused.json()["detail"]

    assert (await client.post(f"{API}/deployments", json=body(max_model_len=4096))).status_code == 201


async def test_an_operator_cannot_add_it_by_editing(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _operator(dbsession, fastapi_app)
    env = await _cluster(dbsession, "guard-edit")
    model_id = await make_model(dbsession)
    created = await client.post(f"{API}/deployments", json={
        "environment_id": str(env.id), "model_id": str(model_id), "name": "dep-edit", "spec": _spec(max_model_len=1024),
    })
    assert created.status_code == 201, created.text
    dep_id = created.json()["id"]

    refused = await client.patch(f"{API}/deployments/{dep_id}", json={"spec": _spec(allowed_local_media_path="/")})
    assert refused.status_code == 403, refused.text
    # Nothing was written.
    assert "allowed_local_media_path" not in (await client.get(f"{API}/deployments/{dep_id}")).json()["spec"]["engine"]["config"]


async def test_a_superuser_may_set_it_and_an_operator_may_keep_editing_around_it(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    superuser = User(
        email=f"su-{uuid.uuid4().hex}@test.local", hashed_password="x",
        is_verified=True, is_active=True, is_superuser=True,
    )
    dbsession.add(superuser)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: superuser
    env = await _cluster(dbsession, "guard-super")
    model_id = await make_model(dbsession)
    created = await client.post(f"{API}/deployments", json={
        "environment_id": str(env.id), "model_id": str(model_id), "name": "dep-su",
        "spec": _spec(trust_remote_code=True, max_model_len=1024),
    })
    assert created.status_code == 201, created.text
    dep_id = created.json()["id"]

    await _operator(dbsession, fastapi_app)
    same = await client.patch(f"{API}/deployments/{dep_id}", json={"spec": _spec(trust_remote_code=True, max_model_len=2048)})
    assert same.status_code == 200, same.text
    other = await client.patch(f"{API}/deployments/{dep_id}", json={"spec": _spec(trust_remote_code=True, scheduler_cls="a.B")})
    assert other.status_code == 403


async def test_a_spec_env_var_that_moves_the_hub_is_refused_up_front(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _operator(dbsession, fastapi_app)
    env = await _cluster(dbsession, "guard-env")
    model_id = await make_model(dbsession)
    for name in ("HF_ENDPOINT", "HF_MODULES_CACHE", "VLLM_PLUGINS", "VLLM_ALLOWED_LOCAL_MEDIA_PATH", "HF_TOKEN"):
        spec = good_spec(extensions={"env_vars": {name: "x"}})
        r = await client.post(f"{API}/deployments", json={
            "environment_id": str(env.id), "model_id": str(model_id), "name": f"d-{name.lower().replace('_', '-')}", "spec": spec,
        })
        assert r.status_code == 409, (name, r.text)
    ok = good_spec(extensions={"env_vars": {"VLLM_LOGGING_LEVEL": "INFO"}})
    r = await client.post(f"{API}/deployments", json={
        "environment_id": str(env.id), "model_id": str(model_id), "name": "d-ok", "spec": ok,
    })
    assert r.status_code == 201, r.text


def test_the_compiler_refuses_the_same_env_vars() -> None:
    spec = compiler.parse_inference_deployment_spec(good_spec(extensions={"env_vars": {"HF_ENDPOINT": "http://x"}}))
    with pytest.raises(compiler.DeploymentValidationError):
        compiler.validate_spec(spec)


# ── cluster settings ────────────────────────────────────────────────────


MACHINES = ["10.0.0.5", "gpu-1.lan"]


def test_node_env_vars_cannot_name_rays_security_settings() -> None:
    for name in ("RAY_AUTH_MODE", "RAY_AUTH_TOKEN_PATH", "RAY_USE_TLS", "RAY_TLS_CA_CERT", "CUDA_VISIBLE_DEVICES"):
        with pytest.raises(EnvironmentConfigRefused, match=name):
            check_environment_config({"node_env_vars": {name: "x"}}, machine_addresses=MACHINES)
    check_environment_config({"node_env_vars": {"NCCL_DEBUG": "INFO"}}, machine_addresses=MACHINES)


def test_the_reserved_names_match_the_agent_s() -> None:
    """The agent is its own package, so the list is written twice: keep it one list."""
    import re  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    from faden_backend.services.inference.drivers.ray.schemas import RESERVED_ENV_KEYS  # noqa: PLC0415

    agent = Path(__file__).resolve().parents[2] / "agent" / "faden_agent" / "ray" / "env_policy.py"
    if not agent.exists():
        pytest.skip("the agent package is not next to the backend here")
    block = re.search(r"RESERVED_ENV_KEYS = frozenset\(\{(.*?)\}\)", agent.read_text(encoding="utf-8"), re.S)
    assert block is not None
    assert set(re.findall(r'"([A-Z_]+)"', block.group(1))) == set(RESERVED_ENV_KEYS)


@pytest.mark.parametrize("key", ["serve_http_host", "dashboard_host"])
def test_a_host_must_be_loopback_or_one_of_the_clusters_machines(key: str) -> None:
    for fine in ("127.0.0.1", "::1", "localhost", "10.0.0.5", "GPU-1.lan", "[::1]"):
        check_environment_config({key: fine}, machine_addresses=MACHINES)
    for bad in ("attacker.example", "203.0.113.9", "0.0.0.0", "", "10.0.0.50"):
        with pytest.raises(EnvironmentConfigRefused, match=key):
            check_environment_config({key: bad}, machine_addresses=MACHINES)


def test_a_host_the_cluster_already_has_is_left_alone() -> None:
    check_environment_config(
        {"serve_http_host": "203.0.113.9", "head_port": 7000},
        machine_addresses=MACHINES, previous={"serve_http_host": "203.0.113.9"},
    )


def test_an_old_config_with_extra_ray_start_args_still_loads() -> None:
    config = RayEnvironmentConfig.model_validate({"extra_ray_start_args": {"--x": "1"}, "head_port": 7000})
    assert config.head_port == 7000
    assert not hasattr(config, "extra_ray_start_args")


async def test_the_api_refuses_a_serve_host_that_is_not_the_clusters(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _operator(dbsession, fastapi_app)
    cp = await ControlPlaneDAO(dbsession).create(name="cp-host", driver="ray")
    await dbsession.flush()

    r = await client.post(f"{API}/environments", json={
        "control_plane_id": str(cp.id), "name": "e1", "config": {"serve_http_host": "attacker.example"},
    })
    assert r.status_code == 409, r.text
    assert "serve_http_host" in r.json()["detail"]

    r = await client.post(f"{API}/environments", json={
        "control_plane_id": str(cp.id), "name": "e2", "config": {"node_env_vars": {"RAY_AUTH_MODE": "disabled"}},
    })
    assert r.status_code == 409 and "RAY_AUTH_MODE" in r.json()["detail"]

    r = await client.post(f"{API}/environments", json={"control_plane_id": str(cp.id), "name": "e3"})
    assert r.status_code == 201, r.text
    env_id = r.json()["id"]
    r = await client.patch(f"{API}/environments/{env_id}", json={"config": {"dashboard_host": "0.0.0.0"}})
    assert r.status_code == 409, r.text
    r = await client.patch(f"{API}/environments/{env_id}", json={"config": {"dashboard_host": "127.0.0.1"}})
    assert r.status_code == 200, r.text


async def test_a_pinned_host_that_is_not_the_clusters_is_not_followed_at_deploy_time(
    dbsession: AsyncSession,
) -> None:
    """A cluster saved before the API refused it keeps the value; the driver stops using it."""
    from types import SimpleNamespace  # noqa: PLC0415

    from faden_backend.services.inference.drivers.ray import deployment as dep  # noqa: PLC0415

    env = await _cluster(dbsession, "guard-runtime")
    env.config_json = {"serve_http_host": "203.0.113.9", "serve_open_listener": True}
    await dbsession.flush()
    manager = dep.RayDeploymentManager()
    facts = SimpleNamespace(environment=env, serve_host_refused=False)

    await manager._check_pinned_serve_host(dbsession, facts)

    assert facts.serve_host_refused is True
    assert manager._environment_config(facts).serve_http_host is None
    assert manager._serve_options(facts)["http_options"]["host"] == dep._WILDCARD_BIND


def test_console_lists_the_same_superuser_only_settings():
    """The console locks these for an operator from its own copy; it must not drift from the guard."""
    listed = json.loads((REPO_ROOT / "frontend/app/lib/engine/superuserOnly.json").read_text(encoding="utf-8"))
    assert sorted(listed) == sorted(engine_guard.CODE_SETTINGS)


# ── The allow-list ────────────────────────────────────────────────────


def _review() -> dict[str, Any]:
    path = REPO_ROOT / "backend/tests/fixtures/vllm_0_31_settings.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_every_vllm_0_31_setting_was_reviewed_once() -> None:
    review = _review()
    reviewed = [*review["open"], *review["checked"], *review["reserved"]]
    assert len(reviewed) == len(set(reviewed)) == 312


def test_the_tuning_settings_are_the_reviewed_open_ones() -> None:
    assert sorted(engine_guard.TUNING_SETTINGS) == sorted(_review()["open"])
    assert engine_guard._BY_NAME <= engine_guard.TUNING_SETTINGS  # noqa: SLF001


def test_each_reviewed_checked_setting_has_a_rule() -> None:
    by_runtime = {"config", "model_tag"}  # the container runtime's rules (runtime_guard)
    for name in _review()["checked"]:
        assert name in engine_guard.OPERATOR_SETTINGS - engine_guard.TUNING_SETTINGS or name in by_runtime, name


@pytest.mark.parametrize("value", [True, False, 1, "x"], ids=["on", "off", "number", "text"])
def test_each_reviewed_reserved_setting_is_a_superusers(value: Any) -> None:
    for name in _review()["reserved"]:
        assert name not in engine_guard.OPERATOR_SETTINGS, name
        if value is False and name in engine_guard.SWITCHES:
            continue  # switching it off is fine for anyone
        assert engine_guard.problems(name, value), (name, value)


def test_console_lists_the_settings_an_operator_may_set() -> None:
    """The console locks every other setting for an operator; its copy must not drift from the guard."""
    listed = json.loads((REPO_ROOT / "frontend/app/lib/engine/operatorSettings.json").read_text(encoding="utf-8"))
    assert listed == sorted(engine_guard.OPERATOR_SETTINGS)


def test_a_picture_models_own_settings_are_open() -> None:
    from faden_backend.services.inference.drivers.ray import compiler  # noqa: PLC0415

    assert engine_guard._PICTURE_SETTINGS == compiler.IMAGE_SETTINGS  # noqa: SLF001
    assert engine_guard._PICTURE_ENGINE == compiler.IMAGE_ENGINE  # noqa: SLF001
    picture = {"size": "1024x1024", "guidance_scale": 4.0, "num_inference_steps": 9, "dtype": "bfloat16"}
    engine_guard.check_spec(good_spec(engine={"name": "diffusers", "config": picture}))
    with pytest.raises(engine_guard.EngineSettingsRefused):
        engine_guard.check_spec(good_spec(engine={"name": "vllm", "config": {"size": "1024x1024"}}))


# ── the stamp: what a superuser approved (ASVS 5.0 V8.3.1) ──────────────


def _stamped(**engine: Any) -> dict:
    spec = _spec(**engine)
    engine_guard.approve_spec(spec, previous=None, superuser=True, by="su-1")
    return spec


def test_a_superusers_save_stamps_what_only_a_superuser_may_set() -> None:
    spec = _spec(trust_remote_code=True, max_model_len=4096)
    approved = engine_guard.approve_spec(spec, previous=None, superuser=True, by="su-1")
    assert approved == ["engine.config.trust_remote_code"]
    stamp = spec["engine"][engine_guard.APPROVAL]
    assert stamp["by"] == "su-1"
    assert list(stamp["settings"]) == ["engine.config.trust_remote_code"]
    assert engine_guard.unapproved(spec) == []


def test_nothing_to_approve_leaves_no_stamp() -> None:
    spec = _spec(max_model_len=4096)
    spec["engine"][engine_guard.APPROVAL] = {"settings": {}, "by": "someone"}
    assert engine_guard.approve_spec(spec, previous=None, superuser=True, by="su-1") == []
    assert engine_guard.APPROVAL not in spec["engine"]


def test_an_operator_keeps_the_stamp_of_what_stays() -> None:
    before = _stamped(trust_remote_code=True, max_model_len=1024)
    after = _spec(trust_remote_code=True, max_model_len=2048)
    assert engine_guard.approve_spec(after, previous=before, superuser=False, by="op-1") == []
    assert after["engine"][engine_guard.APPROVAL]["by"] == "su-1"
    assert engine_guard.unapproved(after) == []


def test_an_operator_may_remove_an_approved_setting() -> None:
    before = _stamped(trust_remote_code=True)
    after = _spec(max_model_len=2048)
    assert engine_guard.approve_spec(after, previous=before, superuser=False, by="op-1") == []
    assert engine_guard.APPROVAL not in after["engine"]


def test_an_operator_cannot_change_an_approved_setting() -> None:
    before = _stamped(allowed_local_media_path="/models/media")
    with pytest.raises(engine_guard.EngineSettingsRefused):
        engine_guard.approve_spec(
            _spec(allowed_local_media_path="/"), previous=before, superuser=False, by="op-1",
        )


def test_an_operator_cannot_keep_a_setting_no_superuser_approved() -> None:
    before = _spec(trust_remote_code=True)  # saved before the stamp existed
    with pytest.raises(engine_guard.EngineSettingsUnapproved) as refused:
        engine_guard.approve_spec(_spec(trust_remote_code=True), previous=before, superuser=False, by="op-1")
    assert refused.value.reasons == ["engine.config.trust_remote_code"]
    assert "removed" in str(refused.value)


def test_a_stamp_sent_with_a_save_counts_for_nothing() -> None:
    before = _spec(trust_remote_code=True)
    forged = _stamped(trust_remote_code=True)  # a stamp that matches, copied into the request
    with pytest.raises(engine_guard.EngineSettingsUnapproved):
        engine_guard.approve_spec(forged, previous=before, superuser=False, by="op-1")


def test_a_value_changed_after_the_approval_is_unapproved() -> None:
    spec = _stamped(allowed_local_media_path="/models/media")
    spec["engine"]["config"]["allowed_local_media_path"] = "/"
    assert engine_guard.unapproved(spec) == ["engine.config.allowed_local_media_path"]


def test_a_model_outside_the_store_needs_the_stamp_too() -> None:
    spec = good_spec(artifacts={"source": "local_path", "root_path": "/srv/other/model"})
    assert engine_guard.unapproved(spec) == ["artifacts.root_path"]
    engine_guard.approve_spec(spec, previous=None, superuser=True, by="su-1")
    assert engine_guard.unapproved(spec) == []


def test_a_picture_model_needs_no_stamp() -> None:
    spec = good_spec(engine={"name": "diffusers", "config": {"size": "1024x1024", "guidance_scale": 4.0}})
    assert engine_guard.held(spec) == {}


def test_the_notice_hides_secrets_inside_a_value() -> None:
    spec = _spec(
        model_loader_extra_config={"endpoint": "https://user:pw@store.example/m", "auth_token": "abc", "n": 2},
        speculative_config='{"model": "s3://key:sec@bucket/draft", "num_speculative_tokens": 3}',
    )
    shown = engine_guard.unapproved_settings(spec)
    loader = shown["engine.config.model_loader_extra_config"]
    assert loader is not None and "pw" not in loader and "abc" not in loader
    assert json.loads(loader) == {"auth_token": "***", "endpoint": "https://***@store.example/m", "n": 2}
    speculative = json.loads(str(shown["engine.config.speculative_config"]))
    assert speculative == {"model": "s3://***@bucket/draft", "num_speculative_tokens": 3}
    # A tokenizer or a count of tokens is no secret.
    assert engine_guard.unapproved_settings(_spec(tokenizer_revision="v2")) == {"engine.config.tokenizer_revision": "v2"}


def test_the_notice_shows_each_value_but_not_a_secret() -> None:
    spec = _spec(trust_remote_code=True, hf_token="hf_secret", allowed_local_media_path="/srv")
    assert engine_guard.unapproved_settings(spec) == {
        "engine.config.allowed_local_media_path": "/srv",
        "engine.config.hf_token": None,
        "engine.config.trust_remote_code": "true",
    }


async def _superuser(dbsession: AsyncSession, fastapi_app: FastAPI) -> User:
    user = User(
        email=f"su-{uuid.uuid4().hex}@test.local", hashed_password="x",
        is_verified=True, is_active=True, is_superuser=True,
    )
    dbsession.add(user)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: user
    return user


async def _approvals(dbsession: AsyncSession, deployment_id: str) -> list[Any]:
    from sqlalchemy import select

    from faden_backend.db.models.containers import AuditEvent
    from faden_backend.services.inference.service import SETTINGS_APPROVED

    rows = await dbsession.scalars(
        select(AuditEvent).where(AuditEvent.action == SETTINGS_APPROVED, AuditEvent.target_id == deployment_id),
    )
    return list(rows)


async def test_a_superusers_approval_is_recorded_and_an_operator_keeps_it(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    superuser = await _superuser(dbsession, fastapi_app)
    env = await _cluster(dbsession, "stamp-audit")
    model_id = await make_model(dbsession)
    created = await client.post(f"{API}/deployments", json={
        "environment_id": str(env.id), "model_id": str(model_id), "name": f"dep-{uuid.uuid4().hex[:8]}",
        "spec": _spec(trust_remote_code=True, max_model_len=1024),
    })
    assert created.status_code == 201, created.text
    dep_id = created.json()["id"]
    stamp = created.json()["spec"]["engine"][engine_guard.APPROVAL]
    assert stamp["by"] == str(superuser.id)
    events = await _approvals(dbsession, dep_id)
    assert [(e.actor_id, json.loads(e.metadata_json)) for e in events] == [
        (superuser.id, {"settings": ["engine.config.trust_remote_code"]}),
    ]

    await _operator(dbsession, fastapi_app)
    kept = await client.patch(f"{API}/deployments/{dep_id}", json={"spec": _spec(trust_remote_code=True, max_model_len=2048)})
    assert kept.status_code == 200, kept.text
    assert kept.json()["spec"]["engine"][engine_guard.APPROVAL]["by"] == str(superuser.id)
    assert len(await _approvals(dbsession, dep_id)) == 1, "an operator's save approves nothing"


async def test_an_operator_cannot_save_a_deployment_no_superuser_approved(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    from faden_backend.db.models.inference import InferenceDeployment

    await _operator(dbsession, fastapi_app)
    env = await _cluster(dbsession, "stamp-legacy")
    model_id = await make_model(dbsession)
    created = await client.post(f"{API}/deployments", json={
        "environment_id": str(env.id), "model_id": str(model_id), "name": f"dep-{uuid.uuid4().hex[:8]}",
        "spec": _spec(max_model_len=1024),
    })
    assert created.status_code == 201, created.text
    dep_id = created.json()["id"]
    row = await dbsession.get(InferenceDeployment, uuid.UUID(dep_id))
    row.spec_json = _spec(trust_remote_code=True, max_model_len=1024)  # as saved before the stamp existed
    await dbsession.flush()

    refused = await client.patch(f"{API}/deployments/{dep_id}", json={"spec": _spec(trust_remote_code=True, max_model_len=1024)})
    assert refused.status_code == 403, refused.text
    assert "engine.config.trust_remote_code" in refused.json()["detail"]
    removed = await client.patch(f"{API}/deployments/{dep_id}", json={"spec": _spec(max_model_len=1024)})
    assert removed.status_code == 200, removed.text


async def test_the_notice_names_each_deployment_no_superuser_approved(dbsession: AsyncSession) -> None:
    from faden_backend.db.models.inference import InferenceDeployment
    from faden_backend.services import deployment_settings_notice

    env = await _cluster(dbsession, "stamp-notice")
    model_id = await make_model(dbsession)
    legacy = f"legacy-{uuid.uuid4().hex[:8]}"
    approved = f"approved-{uuid.uuid4().hex[:8]}"
    dbsession.add(InferenceDeployment(
        environment_id=env.id, model_id=model_id, name=legacy, spec_json=_spec(trust_remote_code=True, hf_token="hf_x"),
    ))
    dbsession.add(InferenceDeployment(
        environment_id=env.id, model_id=model_id, name=approved, spec_json=_stamped(trust_remote_code=True),
    ))
    await dbsession.flush()

    found = await deployment_settings_notice.notices(dbsession)
    assert [(n.code, n.severity) for n in found] == [("deployment_settings_unapproved", "warning")]
    names = str(found[0].params["names"])
    assert f"{legacy} (engine.config.hf_token; engine.config.trust_remote_code: true)" in names
    assert approved not in names
    assert "hf_x" not in names


def test_the_notice_has_a_text_in_every_language() -> None:
    for lang in ("en", "de", "fr", "es", "zh"):
        texts = json.loads((REPO_ROOT / "backend" / "i18n" / lang / "common.json").read_text(encoding="utf-8"))
        assert "{{names}}" in texts["notices"]["deployment_settings_unapproved"], lang


async def test_the_preview_names_what_an_administrators_save_would_approve(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    await _superuser(dbsession, fastapi_app)
    env = await _cluster(dbsession, "stamp-preview")
    model_id = await make_model(dbsession)
    held = _spec(trust_remote_code=True, allowed_local_media_path="/models/media", max_model_len=1024)

    new = await client.post(f"{API}/deployments/approval-preview", json={"spec": held})
    assert new.status_code == 200, new.text
    assert new.json() == {"settings": [
        {"name": "engine.config.allowed_local_media_path", "value": "/models/media"},
        {"name": "engine.config.trust_remote_code", "value": "true"},
    ]}

    created = await client.post(f"{API}/deployments", json={
        "environment_id": str(env.id), "model_id": str(model_id), "name": f"dep-{uuid.uuid4().hex[:8]}", "spec": held,
    })
    assert created.status_code == 201, created.text
    dep_id = created.json()["id"]

    async def preview(spec: dict) -> list[str]:
        answer = await client.post(f"{API}/deployments/approval-preview", json={"spec": spec, "deployment_id": dep_id})
        assert answer.status_code == 200, answer.text
        return [setting["name"] for setting in answer.json()["settings"]]

    assert await preview(_spec(trust_remote_code=True, allowed_local_media_path="/models/media", max_model_len=2048)) == []
    changed = _spec(trust_remote_code=True, allowed_local_media_path="/models/other")
    assert await preview(changed) == ["engine.config.allowed_local_media_path"]
    # Nothing was saved.
    after = (await client.get(f"{API}/deployments/{dep_id}")).json()
    assert after["spec"]["engine"]["config"]["allowed_local_media_path"] == "/models/media"

    missing = await client.post(
        f"{API}/deployments/approval-preview", json={"spec": held, "deployment_id": str(uuid.uuid4())},
    )
    assert missing.status_code == 404

    # A value is shown as the notice shows it: secrets inside it hidden.
    secret = _spec(model_loader_extra_config={"endpoint": "https://user:pw@store.example/m", "auth_token": "abc"})
    shown = (await client.post(f"{API}/deployments/approval-preview", json={"spec": secret})).json()["settings"]
    assert len(shown) == 1 and shown[0]["name"] == "engine.config.model_loader_extra_config"
    assert json.loads(shown[0]["value"]) == {"auth_token": "***", "endpoint": "https://***@store.example/m"}


async def test_the_preview_needs_the_right_to_read_deployments(
    client: AsyncClient, fastapi_app: FastAPI, dbsession: AsyncSession
) -> None:
    nobody = User(
        email=f"nobody-{uuid.uuid4().hex}@test.local", hashed_password="x",
        is_verified=True, is_active=True, is_superuser=False,
    )
    dbsession.add(nobody)
    await dbsession.flush()
    fastapi_app.dependency_overrides[current_active_user] = lambda: nobody
    refused = await client.post(f"{API}/deployments/approval-preview", json={"spec": _spec(trust_remote_code=True)})
    assert refused.status_code == 403
