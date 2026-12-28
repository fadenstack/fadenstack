"""The model marketplace: facts from the Hub, fit on a cluster, suggested settings, hosting.

The hardware in these tests is the DGX Spark pair as its agents report it
(two GB10s, 124 610 MiB each, one holding a model), and the models are real
Hub entries with their real sizes, so the verdicts are the ones an operator
on that pair would see.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.services.marketplace import facts, fit, hub, recipes, settings
from faden_backend.services.marketplace.hardware import cluster_hardware, gpus_from_utilization
from faden_backend.services.marketplace.host import HostError, HostRequest, build_spec

GB10_MIB = 124_610
GIB = 1024**3

QWEN3_8B_CONFIG = {
    "architectures": ["Qwen3ForCausalLM"], "model_type": "qwen3", "hidden_size": 4096, "num_attention_heads": 32,
    "num_key_value_heads": 8, "head_dim": 128, "num_hidden_layers": 36, "max_position_embeddings": 40960,
    "torch_dtype": "bfloat16",
}


def dgx_pair(*, busy_first: bool = True) -> fit.ClusterHardware:
    utilization = [
        {"gpu": {"count": 1, "devices": [{"name": "NVIDIA GB10", "memory_total_mib": GB10_MIB,
                                          "memory_used_mib": 104_000 if busy_first else 7_000}]}},
        {"gpu": {"count": 1, "devices": [{"name": "NVIDIA GB10", "memory_total_mib": GB10_MIB,
                                          "memory_used_mib": 6_949}]}},
    ]
    return fit.ClusterHardware(
        environment_id="env-dgx", name="dgx-pair", status="ready",
        machines=[fit.Machine(node_id=f"n{i}", name=f"spark-{i}", gpus=gpus_from_utilization(u))
                  for i, u in enumerate(utilization)],
        vllm_version="0.27.1",
    )


def one_gpu(mib: int = 24_576) -> fit.ClusterHardware:
    return fit.ClusterHardware(
        environment_id="env-ws", name="workstation", status="ready",
        machines=[fit.Machine(node_id="w", name="ws", gpus=[fit.Gpu("TITAN RTX", mib * 1024**2, mib * 1024**2)])],
    )


# ── facts ────────────────────────────────────────────────────────────────


def test_weights_are_sized_from_the_dtype_breakdown_and_unknown_stays_unknown() -> None:
    assert facts.weights_bytes({"BF16": 8_190_735_360}) == 16_381_470_720
    assert facts.weights_bytes({"BF16": 1000, "F32": 10}) == 2040
    assert facts.weights_bytes({}) is None
    assert facts.weights_bytes({"Q4_K": 5}) is None, "a dtype we cannot size is not a guess"


def test_quantization_is_read_from_config_first_then_the_name() -> None:
    assert facts.detect_quantization("x/y", [], {"quantization_config": {"quant_method": "awq"}}, {}) == "awq"
    assert facts.detect_quantization("RedHatAI/Llama-3.1-8B-Instruct-FP8", [], {}, {}) == "fp8"
    assert facts.detect_quantization("nvidia/Qwen3-8B-NVFP4", [], {}, {}) == "nvfp4"
    assert facts.detect_quantization("Qwen/Qwen3-8B", ["safetensors"], {}, {"BF16": 1}) is None


def test_capabilities() -> None:
    caps = facts.detect_capabilities(repo_id="Qwen/Qwen3-8B", pipeline_tag="text-generation", tags=[],
                                     architectures=["Qwen3ForCausalLM"], chat_template="{% if tools %}...")
    assert caps == ["tools", "reasoning"]
    caps = facts.detect_capabilities(repo_id="Qwen/Qwen3-Embedding-0.6B", pipeline_tag="feature-extraction",
                                     tags=["sentence-transformers"], architectures=[], chat_template="tools")
    assert "embedding" in caps and "tools" not in caps and "reasoning" not in caps
    caps = facts.detect_capabilities(repo_id="Qwen/Qwen3-VL-8B-Instruct", pipeline_tag="image-text-to-text",
                                     tags=[], architectures=["Qwen3VLForConditionalGeneration"], chat_template=None)
    assert "vision" in caps


def test_architecture_from_config_sizes_the_kv_cache() -> None:
    arch = facts.architecture_from_config(QWEN3_8B_CONFIG)
    assert (arch.num_layers, arch.num_kv_heads, arch.head_dim, arch.max_context) == (36, 8, 128, 40960)
    assert arch.kv_bytes_per_token() == 2 * 36 * 8 * 128 * 2  # 147 456 bytes per token
    vlm = facts.architecture_from_config({"model_type": "gemma3", "text_config": {
        "num_hidden_layers": 62, "num_attention_heads": 32, "num_key_value_heads": 16, "head_dim": 128}})
    assert vlm.num_layers == 62 and vlm.kv_bytes_per_token() is not None
    assert facts.architecture_from_config({"auto_map": {"AutoModel": "x"}}).needs_remote_code


def test_a_hub_entry_becomes_a_card() -> None:
    card = hub.card_from_dict({
        "id": "Qwen/Qwen3-8B", "downloads": 12_522_822, "likes": 2039, "pipeline_tag": "text-generation",
        "tags": ["safetensors", "qwen3", "license:apache-2.0"], "gated": False,
        "safetensors_parameters": {"BF16": 8_190_735_360},
        "config": {"architectures": ["Qwen3ForCausalLM"], "model_type": "qwen3",
                   "tokenizer_config": {"chat_template": "{%- if tools %}<tools>{% endif %}"}},
        "card": {"license": "apache-2.0"}, "siblings": [],
    })
    assert card["params_b"] == 8.19 and card["weights_bytes"] == 16_381_470_720
    assert card["runnable"] and card["format"] == "safetensors" and card["task"] == "chat"
    assert set(card["capabilities"]) == {"tools", "reasoning"}
    gguf = hub.card_from_dict({"id": "unsloth/Qwen3-8B-GGUF", "tags": ["gguf"], "pipeline_tag": "text-generation"})
    assert gguf["runnable"] is False and gguf["not_runnable_reason"] == "gguf"
    assert gguf["weights_bytes"] is None, "no size is unknown, never zero"


def _packed(repo: str, parameters: dict[str, int], quantization: dict[str, Any], *tags: str) -> dict[str, Any]:
    """A card as the search gets it: dtype counts and no file sizes."""
    return hub.card_from_dict({"id": repo, "pipeline_tag": "text-generation", "tags": list(tags),
                               "safetensors_parameters": parameters, "config": {"quantization_config": quantization}})


@pytest.mark.parametrize(("repo", "parameters", "quantization", "tags", "files_gb"), [
    ("Qwen/Qwen3-14B-AWQ", {"I32": 13_212_057_600, "BF16": 1_556_249_600}, {"bits": 4, "quant_method": "awq"}, (), 9.98),
    ("Qwen/Qwen2.5-7B-Instruct-GPTQ-Int8", {"I32": 6_525_288_448, "F16": 1_090_199_552},
     {"bits": 8, "quant_method": "gptq"}, (), 8.86),
    ("nvidia/Qwen3-8B-NVFP4", {"U8": 6_945_767_424, "BF16": 1_244_967_936}, {"quant_method": "modelopt"}, (), 6.40),
    ("mlx-community/Qwen3-14B-4bit", {"U32": 14_767_882_240, "BF16": 424_960}, {"bits": 4}, ("mlx",), 8.31),
    ("mlx-community/Qwen3-8B-8bit", {"U32": 8_190_427_136, "BF16": 308_224}, {"bits": 8}, ("mlx",), 8.70),
])
def test_packed_weights_are_sized_by_their_bits(repo: str, parameters: dict[str, int], quantization: dict[str, Any],
                                                tags: tuple[str, ...], files_gb: float) -> None:
    """Found live: the Hub counts weights, not elements, so Qwen3-14B-AWQ was 56 GB and "too large"."""
    assert _packed(repo, parameters, quantization, *tags)["weights_bytes"] / 1e9 == pytest.approx(files_gb, rel=0.08)


def test_an_mlx_checkpoint_is_named_by_its_bits() -> None:
    card = _packed("mlx-community/Qwen3-14B-4bit", {"U32": 14_767_882_240}, {"bits": 4}, "mlx")
    assert (card["format"], card["quantization"], card["params_b"]) == ("mlx", "int4", 14.0)
    by_name = _packed("mlx-community/Qwen3-8B-6bit", {"U32": 8_190_427_136}, {}, "mlx")
    assert by_name["quantization"] == "int6" and by_name["weights_bytes"] < 7e9
    assert _packed("mlx-community/Qwen3-0.6B-bf16", {"BF16": 596_049_920}, {}, "mlx")["quantization"] is None
    assert _packed("unsloth/Qwen3-14B-bnb-4bit", {"U8": 1}, {}, "safetensors")["quantization"] == "bitsandbytes"


def _groups(*widths: int) -> dict[str, Any]:
    return {"quant_method": "compressed-tensors", "format": "pack-quantized",
            "config_groups": {f"group_{i}": {"weights": {"num_bits": w}} for i, w in enumerate(widths)}}


@pytest.mark.parametrize(("repo", "quantization", "label", "bits"), [
    ("Qwen/Qwen2.5-7B-Instruct-GPTQ-Int8", {"quant_method": "gptq"}, "gptq", 8),
    ("x/Llama-3-8B-W8A16", _groups(), "int4", 8),
    ("x/Llama-3-8B-W4A16", _groups(), "int4", 4),
    ("x/Llama-3-8B-Int4", {}, "int4", 4),
    ("x/Llama-3-8B", _groups(8), "int4", 8),
    ("x/Llama-3-8B", _groups(4), "int4", 4),
    ("x/Llama-3-8B", _groups(4, 8), "int4", 8),
    ("x/Llama-3-8B", _groups(16), "int4", None),
    ("x/Llama-3-8B", _groups(), "int4", None),
    ("x/Llama-3-8B", {"quant_method": "modelopt"}, "int4", None),
    ("x/Llama-3-8B", {"quant_method": "gptq"}, "gptq", None),
    ("x/Llama-3-8B", {"quant_method": "gptq", "bits": True}, "gptq", None),
    ("x/Llama-3-8B", {"quant_method": "bitsandbytes"}, "bitsandbytes", None),
    ("x/Llama-3-8B", {"quant_method": "bitsandbytes", "load_in_8bit": True}, "bitsandbytes", 8),
    ("x/Llama-3-8B", {"quant_method": "bitsandbytes", "load_in_4bit": True}, "bitsandbytes", 4),
    ("x/Llama-3-8B", {"quant_method": "awq"}, "awq", 4),
    ("x/Llama-3-8B-NVFP4", {}, "nvfp4", 4),
    ("x/Checkpoint8-v2.8", {"quant_method": "gptq"}, "gptq", None),
    ("int8/Llama-3-8B", {"quant_method": "gptq"}, "gptq", None),
])
def test_the_bits_of_a_weight_are_never_guessed_too_low(repo: str, quantization: dict[str, Any], label: str,
                                                        bits: int | None) -> None:
    assert facts.weight_bits(repo, {"quantization_config": quantization}, label) == bits


def test_packed_weights_of_eight_bits_or_unknown_width_are_not_halved() -> None:
    counts = {"I32": 8_000_000_000}
    assert _packed("x/Llama-3-8B", counts, _groups(8))["weights_bytes"] == 8_500_000_000
    assert _packed("x/Llama-3-8B", counts, _groups())["weights_bytes"] is None
    assert _packed("x/Llama-3-8B", counts, {"quant_method": "gptq"})["weights_bytes"] is None


def test_the_readme_summary_is_the_first_real_paragraph() -> None:
    text = "---\nlicense: mit\n---\n# Title\n\n[![badge](x)](y)\n\nShort.\n\n" \
           "Qwen3 is the latest generation of large language models in the Qwen series, offering dense and MoE models.\n"
    assert hub.readme_summary(text).startswith("Qwen3 is the latest generation")


# ── fit ──────────────────────────────────────────────────────────────────


def qwen3_8b_needs() -> fit.ModelNeeds:
    arch = facts.architecture_from_config(QWEN3_8B_CONFIG)
    return fit.ModelNeeds(weights_bytes=16_381_470_720, kv_bytes_per_token=arch.kv_bytes_per_token(),
                          max_context=40960, attention_heads=32)


def test_an_8b_model_fits_one_gb10_and_says_so_with_the_numbers() -> None:
    plan = fit.plan(qwen3_8b_needs(), dgx_pair())
    assert plan.status == "fits" and plan.tensor_parallel == 1
    assert plan.gpus_per_copy == plan.suggested_gpu_memory_utilization < 1, "small enough to share a GB10"
    assert plan.copies >= 2 and plan.copies_now >= 1
    assert plan.max_context == 40960, "the whole trained context fits"


def test_a_model_bigger_than_one_card_spans_two() -> None:
    llama70 = fit.ModelNeeds(weights_bytes=141_000_000_000, kv_bytes_per_token=2 * 80 * 8 * 128 * 2,
                             max_context=131072, attention_heads=64)
    plan = fit.plan(llama70, dgx_pair(busy_first=False))
    assert plan.status == "fits" and plan.tensor_parallel == 2 and plan.gpus_per_copy == 2
    assert plan.copies == 1
    busy = fit.plan(llama70, dgx_pair(busy_first=True))
    assert busy.status == "fits" and busy.copies_now == 0 and "busy_now" in busy.notes, \
        "fits the pair, but not while the other model holds a card"


def test_too_large_and_unknown_are_said_plainly() -> None:
    huge = fit.ModelNeeds(weights_bytes=400 * 10**9, kv_bytes_per_token=100_000, max_context=None)
    plan = fit.plan(huge, one_gpu())
    assert plan.status == "too_large" and plan.needed_bytes_per_gpu > plan.gpu_bytes
    assert fit.plan(fit.ModelNeeds(None, None, None), one_gpu()).status == "unknown"
    empty = fit.ClusterHardware("e", "empty", "ready", machines=[fit.Machine("n", "n", [])])
    assert fit.plan(qwen3_8b_needs(), empty).status == "no_accelerators"


def test_tensor_parallel_respects_attention_heads() -> None:
    odd = fit.ModelNeeds(weights_bytes=40 * 10**9, kv_bytes_per_token=10_000, max_context=8192, attention_heads=3)
    four = fit.ClusterHardware("e", "4", "ready", machines=[
        fit.Machine("n", "n", [fit.Gpu("A", 24 * GIB, 24 * GIB) for _ in range(4)])])
    assert fit.plan(odd, four).status == "too_large", "3 heads split over 2 or 4 cards is not possible"


# ── suggested settings ──────────────────────────────────────────────────


def test_suggested_parsers_are_ones_the_runtime_registers() -> None:
    cases = {
        "Qwen/Qwen3-8B": ("hermes", "qwen3"),
        "Qwen/Qwen3-4B-Instruct-2507": ("hermes", None),
        "Qwen/Qwen3-Coder-30B-A3B-Instruct": ("qwen3_coder", None),
        "meta-llama/Llama-3.1-8B-Instruct": ("llama3_json", None),
        "openai/gpt-oss-20b": ("openai", "openai_gptoss"),
        "deepseek-ai/DeepSeek-R1-Distill-Qwen-14B": ("hermes", "deepseek_r1"),
        "microsoft/Phi-4-mini-instruct": ("phi4_mini_json", None),
    }
    for repo, (tool, reasoning) in cases.items():
        assert settings.tool_parser_for(repo) == tool, repo
        assert settings.reasoning_parser_for(repo) == reasoning, repo
    for pattern, parser in settings._TOOL_RULES:  # noqa: SLF001
        assert parser in settings.TOOL_PARSERS, pattern
    for pattern, parser in settings._REASONING_RULES:  # noqa: SLF001
        assert not parser or parser in settings.REASONING_PARSERS, pattern


def test_suggestions_for_a_chat_and_an_embedding_model() -> None:
    plan = fit.plan(qwen3_8b_needs(), dgx_pair())
    chat = settings.suggest({"repo_id": "Qwen/Qwen3-8B", "capabilities": ["tools", "reasoning"],
                             "max_context": 40960}, plan)
    assert chat["config"]["tool_call_parser"] == "hermes" and chat["config"]["enable_auto_tool_choice"]
    assert chat["config"]["reasoning_parser"] == "qwen3"
    assert chat["config"]["max_model_len"] == 32768, "capped by default below the trained 40960"
    assert chat["config"]["gpu_memory_utilization"] == plan.suggested_gpu_memory_utilization
    embed = settings.suggest({"repo_id": "Qwen/Qwen3-Embedding-0.6B", "capabilities": ["embedding"],
                              "architecture": "Qwen3ForCausalLM"}, None)
    assert embed["config"] == {"runner": "pooling", "convert": "embed"}


# ── the spec hosting writes ─────────────────────────────────────────────


def _request(**over: Any) -> HostRequest:
    base = dict(repo_id="Qwen/Qwen3-8B", environment_id=uuid.uuid4(), name="qwen3-8b", alias="qwen3-8b",
                copies=1, gpus_per_copy=1, engine_config={"max_model_len": 32768})
    base.update(over)
    return HostRequest(**base)


@pytest.mark.parametrize("gpus, extra", [(1, {}), (2, {"topology": {"tensor_parallel_size": 2}}), (0.3, {})])
def test_host_specs_compile_for_ray(gpus: float, extra: dict[str, Any]) -> None:
    from faden_backend.services.inference.drivers.ray.compiler import compile_deployment

    spec = build_spec(_request(gpus_per_copy=gpus, engine_config={"gpu_memory_utilization": 0.5,
                                                                   "tensor_parallel_size": 8}))
    for key, value in extra.items():
        assert spec[key] == value
    assert "tensor_parallel_size" not in spec["engine"]["config"], "the copy's shape comes from the form"
    if gpus < 1:
        assert spec["engine"]["config"]["gpu_memory_utilization"] == 0.3, "a shared card is not over-claimed"
    compiled = compile_deployment(spec_data=spec, model_display_name="Qwen3-8B", model_source="huggingface",
                                  hf_repo_id="Qwen/Qwen3-8B")
    llm = compiled["llm_configs"][0]
    assert llm["engine_kwargs"]["gpu_memory_utilization"] == min(0.5, gpus)
    env_vars = (llm.get("runtime_env") or {}).get("env_vars") or {}
    if gpus < 1:
        # vLLM's Ray executor must ask for the share, or its worker never fits the bundle.
        assert env_vars["VLLM_RAY_PER_WORKER_GPUS"] == str(gpus)
    else:
        assert "VLLM_RAY_PER_WORKER_GPUS" not in env_vars


def test_whether_the_model_sees_goes_in_the_service_and_never_changes_what_ray_runs() -> None:
    from faden_backend.services.inference.drivers.ray.compiler import compile_deployment

    seeing = build_spec(_request(vision=True))
    unknown = build_spec(_request())
    assert seeing["service"]["vision"] is True
    assert "vision" not in unknown["service"]

    def compiled(spec: dict[str, Any]) -> Any:
        return compile_deployment(spec_data=spec, model_display_name="Qwen3-8B", model_source="huggingface",
                                  hf_repo_id="Qwen/Qwen3-8B")

    # The serving config is what the driver hashes: the same config, no restart when it is set later.
    assert compiled(seeing) == compiled(unknown)


def test_a_shared_card_is_not_over_claimed_by_vllms_default() -> None:
    spec = build_spec(_request(gpus_per_copy=0.25, engine_config={}))
    assert spec["engine"]["config"]["gpu_memory_utilization"] == 0.25
    whole = build_spec(_request(gpus_per_copy=1, engine_config={}))
    assert "gpu_memory_utilization" not in whole["engine"]["config"]


@pytest.mark.parametrize("edited", [{}, {"gpu_memory_utilization": 0.9}, {"gpu_memory_utilization": "lots"}])
def test_a_shared_card_stays_capped_after_the_spec_is_edited(edited: dict[str, Any]) -> None:
    """The cap holds in the compiler, not only in the host form: an engine edit
    from the deployment page or the API that clears or raises the share is
    capped all the same, so the copy cannot crowd the others on its card.
    """
    from faden_backend.services.inference.drivers.ray.compiler import compile_deployment

    spec = build_spec(_request(gpus_per_copy=0.25, engine_config={}))
    spec["engine"]["config"] = dict(edited)
    compiled = compile_deployment(spec_data=spec, model_display_name="Qwen3-8B", model_source="huggingface",
                                  hf_repo_id="Qwen/Qwen3-8B")
    assert compiled["llm_configs"][0]["engine_kwargs"]["gpu_memory_utilization"] == 0.25


def test_host_refuses_impossible_shapes() -> None:
    with pytest.raises(HostError):
        build_spec(_request(gpus_per_copy=1.5))
    with pytest.raises(HostError):
        build_spec(_request(gpus_per_copy=0))


# ── the API, with the Hub replaced ──────────────────────────────────────


@pytest.fixture()
def fake_hub(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    hub.clear_cache()
    state: dict[str, Any] = {"online": True, "downloads": []}
    card = hub.card_from_dict({
        "id": "Qwen/Qwen3-8B", "pipeline_tag": "text-generation", "tags": [], "downloads": 5,
        "safetensors_parameters": {"BF16": 8_190_735_360},
        "config": {"architectures": ["Qwen3ForCausalLM"], "tokenizer_config": {"chat_template": "tools"}},
    })

    async def search(self: Any, query: str = "", **_: Any) -> list[dict[str, Any]]:
        if not state["online"]:
            raise hub.HubUnavailable("no route to host")
        return [dict(card)]

    async def cards_for(self: Any, repos: list[str]) -> dict[str, dict[str, Any]]:
        if not state["online"]:
            raise hub.HubUnavailable("no route to host")
        return {"Qwen/Qwen3-8B": dict(card)} if "Qwen/Qwen3-8B" in repos else {}

    async def detail(self: Any, repo_id: str) -> dict[str, Any]:
        if not state["online"]:
            raise hub.HubUnavailable("no route to host")
        arch = facts.architecture_from_config(QWEN3_8B_CONFIG)
        return {**card, "architecture_facts": arch.to_dict(), "max_context": 40960,
                "kv_bytes_per_token": arch.kv_bytes_per_token(), "needs_remote_code": False, "files": []}

    async def recipe_for(repo_id: str, *, accelerator: str | None = None, **_: Any) -> Any:
        data = state.get("recipe")
        return recipes.parse_recipe(data, accelerator=accelerator) if data else None

    monkeypatch.setattr(hub.HubClient, "search", search)
    monkeypatch.setattr(hub.HubClient, "cards_for", cards_for)
    monkeypatch.setattr(hub.HubClient, "detail", detail)
    monkeypatch.setattr(recipes, "recipe_for", recipe_for)
    return state


@pytest.fixture()
def authed(fastapi_app: FastAPI) -> FastAPI:
    from unittest.mock import MagicMock

    from faden_backend.db.models.users import User, current_active_user

    user = MagicMock(spec=User)
    user.id, user.is_active, user.is_superuser, user.is_verified = uuid.uuid4(), True, True, True
    fastapi_app.dependency_overrides[current_active_user] = lambda: user
    return fastapi_app


async def _dgx_cluster(dbsession: AsyncSession) -> str:
    from faden_backend.db.dao.node_control_dao import NodeControlDAO
    from faden_backend.db.models.inference import (
        InferenceControlPlane, InferenceEnvironment, InferenceEnvironmentNode,
    )
    from faden_backend.db.models.node_control import InfraNode

    plane = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:6]}", driver="ray", status="pending", config_json={})
    dbsession.add(plane)
    await dbsession.flush()
    env = InferenceEnvironment(control_plane_id=plane.id, name=f"dgx-{uuid.uuid4().hex[:6]}", status="ready",
                               desired_state="running", config_json={}, capabilities_json={}, observed_status_json={})
    dbsession.add(env)
    await dbsession.flush()
    for used in (104_000, 6_949):
        node = InfraNode(agent_id=f"spark-{uuid.uuid4().hex[:6]}", host="10.0.0.1", status="healthy",
                         capabilities_json={"machine": "aarch64", "gpu_vendor": "nvidia", "gpu_count": 1})
        dbsession.add(node)
        await dbsession.flush()
        dbsession.add(InferenceEnvironmentNode(environment_id=env.id, node_id=node.id, role="worker"))
        await NodeControlDAO(dbsession).upsert_inventory_snapshot(
            node_id=node.id, inventory_json={},
            utilization_json={"gpu": {"devices": [{"name": "NVIDIA GB10", "memory_total_mib": GB10_MIB,
                                                   "memory_used_mib": used}]}},
        )
    await dbsession.commit()
    return str(env.id)


@pytest.mark.anyio
async def test_search_and_detail_answer_with_fit(authed: FastAPI, client: AsyncClient, dbsession: AsyncSession,
                                                 fake_hub: dict[str, Any]) -> None:
    env_id = await _dgx_cluster(dbsession)
    r = await client.get("/api/llm/marketplace/search", params={"q": "qwen", "cluster_id": env_id})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["hub"] == "online" and body["items"][0]["fit"]["status"] == "fits"

    r = await client.get("/api/llm/marketplace/models/Qwen/Qwen3-8B", params={"cluster_id": env_id})
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["fits"][env_id]["tensor_parallel"] == 1
    assert detail["suggested"]["config"]["tool_call_parser"] == "hermes"
    assert detail["local"] is None


@pytest.mark.anyio
async def test_mlx_weights_are_for_a_mac_and_nothing_else(
    authed: FastAPI, client: AsyncClient, dbsession: AsyncSession, fake_hub: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Found live: the Help says MLX models work on a Mac, and the console offered none of them there."""
    from faden_backend.db.models.inference import InferenceDeployment
    from faden_backend.web.api.llm.dependencies import get_llm_service

    class _Llm:
        async def start_download(self, *a: Any, **kw: Any) -> Any:
            raise AssertionError("nothing may be downloaded")

    authed.dependency_overrides[get_llm_service] = lambda: _Llm()
    dgx = await _dgx_cluster(dbsession)
    hardware = [
        *await cluster_hardware(dbsession),
        fit.ClusterHardware(environment_id=str(uuid.uuid4()), name="mac", status="ready", machines=[], metal={
            "working_set_bytes": 55_662_788_608, "unified_bytes": 64 * 2**30, "estimated": False}),
    ]
    mac = hardware[-1].environment_id

    async def both(_session: Any) -> list[fit.ClusterHardware]:
        return hardware

    mlx = _packed("mlx-community/Qwen3-14B-4bit", {"U32": 14_767_882_240, "BF16": 424_960}, {"bits": 4}, "mlx")

    async def search(self: Any, query: str = "", **_: Any) -> list[dict[str, Any]]:
        return [dict(mlx)]

    async def detail(self: Any, repo_id: str) -> dict[str, Any]:
        return {**mlx, "architecture_facts": {}, "max_context": 40960, "kv_bytes_per_token": 163_840, "files": []}

    monkeypatch.setattr("faden_backend.web.api.llm.marketplace.cluster_hardware", both)
    monkeypatch.setattr(hub.HubClient, "search", search)
    monkeypatch.setattr(hub.HubClient, "detail", detail)

    async def seen(cluster: str) -> list[dict[str, Any]]:
        r = await client.get("/api/llm/marketplace/search", params={"q": "mlx", "cluster_id": cluster})
        assert r.status_code == 200, r.text
        d = await client.get(f"/api/llm/marketplace/models/{mlx['repo_id']}", params={"cluster_id": cluster})
        assert d.status_code == 200, d.text
        return [r.json()["items"][0], d.json()["model"]]

    for card in await seen(mac):
        assert card["runnable"] is True and card["not_runnable_reason"] is None
    assert (await seen(mac))[0]["fit"]["status"] == "fits"
    for card in await seen(dgx):
        assert card["runnable"] is False and card["not_runnable_reason"] == "mlx"

    r = await client.post("/api/llm/marketplace/host", json={
        "repo_id": mlx["repo_id"], "environment_id": dgx, "name": "mlx-on-dgx", "copies": 1, "gpus_per_copy": 1})
    assert r.status_code == 409 and "Apple silicon" in r.text
    assert not (await dbsession.execute(select(InferenceDeployment))).scalars().all(), "nothing is downloaded or created"


@pytest.mark.anyio
async def test_a_catalogue_entry_is_not_a_copy_on_this_server(
    authed: FastAPI, client: AsyncClient, dbsession: AsyncSession, fake_hub: dict[str, Any],
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A takeover adds a catalogue entry for a model only the machines have.

    The wizard read the entry as "this server already keeps this model", and
    the deployment failed on the machines for want of the files.
    """
    from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
    from faden_backend.settings import settings as app_settings

    monkeypatch.setattr(app_settings, "model_store_root", str(tmp_path))
    dbsession.add(LLMModel(display_name="Qwen3-8B", source=ModelSource.HUGGINGFACE,
                           status=ModelStatus.AVAILABLE, hf_repo_id="Qwen/Qwen3-8B"))
    await dbsession.commit()

    r = await client.get("/api/llm/marketplace/models/Qwen/Qwen3-8B")
    assert r.status_code == 200, r.text
    assert r.json()["local"]["status"] == "available"
    assert r.json()["local"]["on_server"] is False

    blobs = tmp_path / "models--Qwen--Qwen3-8B" / "blobs"
    blobs.mkdir(parents=True)
    r = await client.get("/api/llm/marketplace/models/Qwen/Qwen3-8B")
    assert r.json()["local"]["on_server"] is False, "an empty folder is not a copy"

    (blobs / "0123abcd").write_bytes(b"weights")
    r = await client.get("/api/llm/marketplace/models/Qwen/Qwen3-8B")
    assert r.json()["local"]["on_server"] is True


@pytest.mark.anyio
async def test_offline_is_an_answer_not_an_error(authed: FastAPI, client: AsyncClient, dbsession: AsyncSession,
                                                 fake_hub: dict[str, Any]) -> None:
    fake_hub["online"] = False
    r = await client.get("/api/llm/marketplace/search", params={"q": "qwen"})
    assert r.status_code == 200 and r.json() == {**r.json(), "hub": "offline", "items": []}
    r = await client.get("/api/llm/marketplace/recommended")
    assert r.status_code == 200
    body = r.json()
    assert body["hub"] == "offline" and len(body["items"]) >= 10, "the curated list still shows"


@pytest.mark.anyio
async def test_hosting_keeps_the_model_and_creates_the_deployment(
    authed: FastAPI, client: AsyncClient, dbsession: AsyncSession, fake_hub: dict[str, Any],
) -> None:
    from faden_backend.db.models.inference import InferenceDeployment
    from faden_backend.db.models.llm import LLMModel
    from faden_backend.web.api.llm.dependencies import get_llm_service

    env_id = await _dgx_cluster(dbsession)
    started: list[str] = []

    class _Llm:
        async def start_download(self, model_dao: Any, job_dao: Any, *, hf_repo_id: str, **kw: Any) -> Any:
            from faden_backend.db.models.llm import ModelSource, ModelStatus

            started.append(hf_repo_id)
            model = await model_dao.create(display_name=kw.get("display_name") or hf_repo_id,
                                           source=ModelSource.HUGGINGFACE, hf_repo_id=hf_repo_id,
                                           hf_revision=None, tags=kw.get("tags"), status=ModelStatus.DOWNLOADING)
            return model, await job_dao.create(model.id)

    authed.dependency_overrides[get_llm_service] = lambda: _Llm()
    r = await client.post("/api/llm/marketplace/host", json={
        "repo_id": "Qwen/Qwen3-8B", "environment_id": env_id, "name": "qwen3-8b", "alias": "qwen3-8b",
        "copies": 1, "gpus_per_copy": 0.3,
        "engine_config": {"tool_call_parser": "hermes", "enable_auto_tool_choice": True, "max_model_len": 32768},
    })
    assert r.status_code == 201, r.text
    body = r.json()
    assert started == ["Qwen/Qwen3-8B"] and body["download"] == "started"
    dep = (await dbsession.execute(
        select(InferenceDeployment).where(InferenceDeployment.id == uuid.UUID(body["deployment_id"])),
    )).scalar_one()
    assert dep.spec_json["resources"]["replica"]["gpus"] == 0.3
    assert dep.spec_json["engine"]["config"]["tool_call_parser"] == "hermes"
    assert dep.spec_json["service"]["alias"] == "qwen3-8b"
    model = (await dbsession.execute(select(LLMModel).where(LLMModel.id == dep.model_id))).scalar_one()
    assert model.hf_repo_id == "Qwen/Qwen3-8B"

    r = await client.post("/api/llm/marketplace/host", json={
        "repo_id": "Qwen/Qwen3-8B", "environment_id": env_id, "name": "Bad Name", "copies": 1, "gpus_per_copy": 1,
    })
    assert r.status_code == 422


def test_a_modelopt_checkpoint_is_named_by_what_it_holds() -> None:
    """The list answer says "modelopt" (the tool) without the algorithm; the name says NVFP4."""
    config = {"quantization_config": {"quant_method": "modelopt"}}
    assert facts.detect_quantization("nvidia/Qwen3.8-27B-NVFP4", [], config, None) == "nvfp4"
    assert facts.detect_quantization("nvidia/Some-Model", [], config, None) == "modelopt"


# ── vLLM's own recipes ──────────────────────────────────────────────────

GPT_OSS_RECIPE = {
    "hf_id": "openai/gpt-oss-120b",
    "meta": {"title": "GPT-OSS"},
    "model": {"min_vllm_version": "0.10.1", "context_length": 131072, "base_args": []},
    "features": {
        "tool_calling": {"args": ["--tool-call-parser", "openai", "--enable-auto-tool-choice"]},
        "spec_decoding": {"description": "EAGLE3", "args": [
            "--speculative-config", '{"model":"nvidia/gpt-oss-120b-Eagle3-v3","num_speculative_tokens":7}']},
    },
    "opt_in_features": ["spec_decoding"],
    "hardware_overrides": {
        "blackwell": {"extra_args": ["--quantization-config.moe.activation", "mxfp8"]},
        "hopper": {"extra_args": ["--async-scheduling", "--no-enable-prefix-caching",
                                  "--max-num-batched-tokens", "8192"]},
    },
}

DEEPSEEK_RECIPE = {
    "hf_id": "deepseek-ai/DeepSeek-R1",
    "model": {"min_vllm_version": "0.12.0", "base_args": ["--trust-remote-code", "--enable-expert-parallel",
                                                           "--tensor-parallel-size", "8"]},
    "features": {
        "tool_calling": {"args": ["--enable-auto-tool-choice", "--tool-call-parser", "deepseek_v3",
                                  "--chat-template", "examples/tool_chat_template_deepseekr1.jinja"]},
        "reasoning": {"args": ["--reasoning-parser", "deepseek_r1"]},
    },
    "opt_in_features": [],
}


def test_a_recipe_becomes_settings_this_server_can_use() -> None:
    recipe = recipes.parse_recipe(DEEPSEEK_RECIPE)
    # The recipe asks for --trust-remote-code (the model's own Python code); a recipe never switches
    # that on -- it is listed with what was left out, for a superuser to turn on knowingly.
    assert recipe.config == {
        "enable_expert_parallel": True, "enable_auto_tool_choice": True,
        "tool_call_parser": "deepseek_v3", "reasoning_parser": "deepseek_r1",
    }
    # A path into vLLM's source tree is not in the runtime image; the copy's shape is the fit's.
    assert recipe.dropped == ["--trust-remote-code", "--chat-template examples/tool_chat_template_deepseekr1.jinja"]
    assert recipe.url == "https://recipes.vllm.ai/deepseek-ai/DeepSeek-R1"


def test_a_recipe_keeps_only_what_an_operator_may_set() -> None:
    config, dropped = recipes.args_to_config([
        "--max-logprobs", "20", "--no-enable-prefix-caching", "--max-model-len", "8192", "--revision", "main",
    ])
    assert config == {"enable_prefix_caching": False, "max_model_len": 8192}
    assert dropped == ["--max-logprobs 20", "--revision main"]


def test_hardware_overrides_apply_only_to_the_generation_they_were_written_for() -> None:
    assert recipes.hardware_generation("NVIDIA H200") == "hopper"
    assert recipes.hardware_generation("NVIDIA B200") == "blackwell"
    assert recipes.hardware_generation("NVIDIA GB10") is None, "a DGX Spark is not a B200"
    assert recipes.hardware_generation("AMD Instinct MI300X") == "amd"

    on_h200 = recipes.parse_recipe(GPT_OSS_RECIPE, accelerator="NVIDIA H200")
    assert on_h200.hardware == "hopper"
    assert on_h200.config["enable_prefix_caching"] is False
    assert on_h200.config["max_num_batched_tokens"] == 8192
    on_gb10 = recipes.parse_recipe(GPT_OSS_RECIPE, accelerator="NVIDIA GB10")
    assert on_gb10.hardware is None
    assert on_gb10.config == {"tool_call_parser": "openai", "enable_auto_tool_choice": True}
    # An opt-in needing a JSON argument is offered as it is written, not turned into a setting.
    [spec] = on_gb10.opt_in
    assert spec.name == "spec_decoding" and not spec.usable and spec.config == {}


def test_a_recipe_for_a_newer_vllm_says_so() -> None:
    recipe = recipes.parse_recipe(DEEPSEEK_RECIPE)
    assert recipe.to_dict(vllm_version="0.27.1+93523f72.dev")["runtime_too_old"] is False
    assert recipe.to_dict(vllm_version="0.11.2")["runtime_too_old"] is True


@pytest.mark.anyio
async def test_the_recipe_leads_the_suggestions(authed: FastAPI, client: AsyncClient, dbsession: AsyncSession,
                                                fake_hub: dict[str, Any]) -> None:
    env_id = await _dgx_cluster(dbsession)
    fake_hub["recipe"] = {
        "hf_id": "Qwen/Qwen3-8B",
        "model": {"min_vllm_version": "0.8.5", "context_length": 40960, "base_args": []},
        "features": {"tool_calling": {"args": ["--enable-auto-tool-choice", "--tool-call-parser", "qwen3_xml"]},
                     "reasoning": {"args": ["--reasoning-parser", "qwen3"]}},
        "opt_in_features": [],
    }
    r = await client.get("/api/llm/marketplace/models/Qwen/Qwen3-8B", params={"cluster_id": env_id})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["suggested"]["config"]["tool_call_parser"] == "qwen3_xml"
    assert body["suggested"]["reasons"]["tool_call_parser"] == "recipe"
    assert body["recipe"]["url"] == "https://recipes.vllm.ai/Qwen/Qwen3-8B"
    assert body["recipe"]["runtime_too_old"] is False


@pytest.mark.anyio
async def test_recipes_offline_are_no_recipe(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    recipes.clear_cache()

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        assert await recipes.recipe_for("Qwen/Qwen3-8B", client=client) is None
    recipes.clear_cache()



# ── whether the cluster's runtime can load it, before the download ──────

#: A model type no runtime in the catalogue knows. The real case was ``qwen4_exp`` (saved with Transformers
#: 5.16.0.dev0) on a runtime with Transformers 5.14.1; the runtimes since know it, and the verdict must
#: not depend on which runtime is the catalogue's default.
FUTURE_EXP_CONFIG = {
    "model_type": "qwen9_exp", "architectures": ["Qwen9ExpForConditionalGeneration"],
    "transformers_version": "9.0.0.dev0",
    "text_config": {"num_hidden_layers": 48, "hidden_size": 4096, "num_attention_heads": 32, "num_key_value_heads": 4},
}


@pytest.mark.anyio
async def test_a_model_the_runtime_cannot_load_is_refused_before_any_download(
    authed: FastAPI, client: AsyncClient, dbsession: AsyncSession, fake_hub: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """nvidia/Qwen3.8-Flash-Next-NVFP4: 132.7 GB on two DGX Sparks, then "Transformers does not recognize this architecture"."""
    from faden_backend.web.api.llm.dependencies import get_llm_service

    async def detail(self: Any, repo_id: str) -> dict[str, Any]:
        arch = facts.architecture_from_config(FUTURE_EXP_CONFIG)
        return {"repo_id": repo_id, "name": repo_id.split("/")[-1], "capabilities": ["chat"], "task": "chat",
                "runnable": True, "weights_bytes": 132_700_000_000, "architecture_facts": arch.to_dict(),
                "max_context": 262144, "kv_bytes_per_token": arch.kv_bytes_per_token(), "needs_remote_code": False,
                "files": []}

    monkeypatch.setattr(hub.HubClient, "detail", detail)
    env_id = await _dgx_cluster(dbsession)
    started: list[str] = []

    class _Llm:
        async def start_download(self, *a: Any, hf_repo_id: str, **kw: Any) -> Any:
            started.append(hf_repo_id)
            raise AssertionError("nothing may be downloaded")

    authed.dependency_overrides[get_llm_service] = lambda: _Llm()

    r = await client.get("/api/llm/marketplace/models/nvidia/Qwen3.8-Flash-Next-NVFP4")
    verdict = r.json()["compatibility"][env_id]
    assert verdict["status"] == "cannot_run" and verdict["code"] == "model_type_unknown"
    assert "qwen9_exp" in verdict["message"] and "9.0.0.dev0" in verdict["message"]
    assert verdict["transformers_version"]
    assert f"Transformers {verdict['transformers_version']}" in verdict["message"]  # the runtime's own

    r = await client.post("/api/llm/marketplace/host", json={
        "repo_id": "nvidia/Qwen3.8-Flash-Next-NVFP4", "environment_id": env_id, "name": "qwen3-8-flash-next-nvfp4",
        "copies": 1, "gpus_per_copy": 2, "engine_config": {},
    })
    assert r.status_code == 409 and "qwen9_exp" in r.json()["detail"]
    assert started == []


@pytest.mark.anyio
async def test_a_model_the_runtime_knows_is_said_to_run(
    authed: FastAPI, client: AsyncClient, dbsession: AsyncSession, fake_hub: dict[str, Any],
) -> None:
    env_id = await _dgx_cluster(dbsession)
    r = await client.get("/api/llm/marketplace/models/Qwen/Qwen3-8B")
    assert r.json()["compatibility"][env_id]["status"] == "runs"
    assert "runtime" not in r.json()["clusters"][0], "hundreds of names are not sent to the console"


# ── the fit checks what a recipe sets; latent attention; split vision encoders (0.7.1) ──


DEEPSEEK_V3_CONFIG = {
    "architectures": ["DeepseekV3ForCausalLM"], "model_type": "deepseek_v3", "hidden_size": 7168,
    "num_attention_heads": 128, "num_key_value_heads": 128, "num_hidden_layers": 61, "kv_lora_rank": 512,
    "qk_rope_head_dim": 64, "max_position_embeddings": 163840,
}


def test_a_latent_attention_cache_is_sized_as_it_is_and_held_whole_by_each_accelerator() -> None:
    arch = facts.architecture_from_config(DEEPSEEK_V3_CONFIG)
    # One compressed vector per layer, not keys and values per head: 70 KB a token, not 1.75 MB.
    assert arch.kv_bytes_per_token() == 61 * (512 + 64) * 2
    needs = fit.ModelNeeds(weights_bytes=8 * 10**9, kv_bytes_per_token=arch.kv_bytes_per_token(),
                           max_context=163840, attention_heads=128, kv_replicated=True)
    one = fit.per_gpu_bytes(needs, tp=1, context=8192, kv_bytes_per_token=needs.kv_bytes_per_token)
    two = fit.per_gpu_bytes(needs, tp=2, context=8192, kv_bytes_per_token=needs.kv_bytes_per_token)
    kv = needs.kv_bytes_per_token * 8192
    assert one - two == pytest.approx(needs.weights_bytes / 2, abs=2), "only the weights are divided"
    assert two >= kv, "each accelerator holds the whole cache"
    four = fit.ClusterHardware("e", "4", "ready", machines=[
        fit.Machine("n", "n", [fit.Gpu("A", 80 * GIB, 80 * GIB) for _ in range(4)])])
    split = fit.plan(needs, four, allow_sharing=False)
    assert split.status == "fits" and split.max_context is not None
    room = fit.MAX_UTILIZATION * 80 * GIB * split.tensor_parallel - needs.weights_bytes \
        - fit.OVERHEAD_BYTES * split.tensor_parallel
    assert split.max_context == min(163840, int(room // (needs.kv_bytes_per_token * split.tensor_parallel)))


def _suggestion(config: dict[str, Any], reason: str = "recipe") -> dict[str, Any]:
    return {"config": dict(config), "reasons": dict.fromkeys(config, reason)}


def test_the_fit_checks_the_memory_values_a_recipe_sets() -> None:
    whole = fit.plan(qwen3_8b_needs(), one_gpu(), allow_sharing=False)
    assert whole.status == "fits" and whole.max_context is not None
    # A context the copy cannot hold comes back to what it holds.
    too_long = settings.reconcile(_suggestion({"max_model_len": 10**7}), whole)
    assert too_long["config"]["max_model_len"] <= whole.max_context
    assert too_long["reasons"]["max_model_len"] == "memory"
    # More than the planned ceiling, or less than the weights need, comes back too.
    greedy = settings.reconcile(_suggestion({"gpu_memory_utilization": 0.97}), whole)
    assert greedy["config"]["gpu_memory_utilization"] == fit.MAX_UTILIZATION
    meagre = settings.reconcile(_suggestion({"gpu_memory_utilization": 0.1}), whole)
    assert meagre["config"]["gpu_memory_utilization"] > 0.1 and meagre["reasons"]["gpu_memory_utilization"] == "fit"
    # A copy sharing its card does not take more than its share.
    shared = fit.plan(qwen3_8b_needs(), dgx_pair())
    assert shared.shareable
    crowd = settings.reconcile(_suggestion({"gpu_memory_utilization": 0.9}), shared)
    assert crowd["config"]["gpu_memory_utilization"] == shared.suggested_gpu_memory_utilization
    assert crowd["reasons"]["gpu_memory_utilization"] == "shared_gpu"
    # Values we tested ourselves, and values that already fit, are left as they are.
    curated = settings.reconcile(_suggestion({"gpu_memory_utilization": 0.97}, reason="curated"), whole)
    assert curated["config"]["gpu_memory_utilization"] == 0.97
    fine = settings.reconcile(_suggestion({"max_model_len": 4096}), whole)
    assert fine["config"]["max_model_len"] == 4096 and fine["reasons"]["max_model_len"] == "recipe"


def test_a_recipes_parallel_sequences_are_checked_for_a_hybrid_model() -> None:
    hybrid = fit.ModelNeeds(weights_bytes=20 * 10**9, kv_bytes_per_token=50_000, max_context=262144,
                            recurrent=True, state_bytes_per_sequence=400 * 1024**2)
    plan = fit.plan(hybrid, one_gpu(48 * 1024), allow_sharing=False)
    assert plan.status == "fits" and plan.max_num_seqs == fit.RECURRENT_SEQUENCES
    many = settings.reconcile(_suggestion({"max_num_seqs": 256}), plan, hybrid)
    assert many["config"]["max_num_seqs"] == fit.RECURRENT_SEQUENCES
    assert many["reasons"]["max_num_seqs"] == "recurrent_state"
    few = settings.reconcile(_suggestion({"max_num_seqs": 40}), plan, hybrid)
    assert few["config"]["max_num_seqs"] == 40, "forty states fit beside the weights"


def test_automatic_tool_choice_without_a_parser_is_left_out() -> None:
    lonely = settings.reconcile(_suggestion({"enable_auto_tool_choice": True}), None)
    assert "enable_auto_tool_choice" not in lonely["config"]
    paired = settings.reconcile(_suggestion({"enable_auto_tool_choice": True, "tool_call_parser": "hermes"}), None)
    assert paired["config"]["enable_auto_tool_choice"] is True


def test_a_recipe_parser_the_runtime_does_not_register_is_left_out() -> None:
    config, dropped = recipes.args_to_config(["--enable-auto-tool-choice", "--tool-call-parser", "no_such_parser",
                                              "--reasoning-parser", "qwen3"])
    assert config == {"enable_auto_tool_choice": True, "reasoning_parser": "qwen3"}
    assert dropped == ["--tool-call-parser no_such_parser"]
    # Parsers vLLM 0.31 added are known.
    assert recipes.args_to_config(["--tool-call-parser", "deepseek_v41"])[0] == {"tool_call_parser": "deepseek_v41"}


def test_a_split_copy_keeps_a_vision_encoder_whole_on_each_accelerator() -> None:
    from faden_backend.services.inference.drivers.ray.compiler import compile_deployment

    split = build_spec(_request(gpus_per_copy=2, engine_config={}))
    assert split["engine"]["config"]["mm_encoder_tp_mode"] == "data", "not known whether it sees: set"
    seeing = build_spec(_request(gpus_per_copy=2, engine_config={}, vision=True))
    assert seeing["engine"]["config"]["mm_encoder_tp_mode"] == "data"
    blind = build_spec(_request(gpus_per_copy=2, engine_config={}, vision=False))
    assert "mm_encoder_tp_mode" not in blind["engine"]["config"]
    chosen = build_spec(_request(gpus_per_copy=2, engine_config={"mm_encoder_tp_mode": "weights"}, vision=True))
    assert chosen["engine"]["config"]["mm_encoder_tp_mode"] == "weights", "the operator's choice stands"
    whole = build_spec(_request(gpus_per_copy=1, engine_config={}, vision=True))
    assert "mm_encoder_tp_mode" not in whole["engine"]["config"], "nothing to split on one accelerator"
    compiled = compile_deployment(spec_data=seeing, model_display_name="Qwen3-VL", model_source="huggingface",
                                  hf_repo_id="Qwen/Qwen3-VL-8B-Instruct")
    assert compiled["llm_configs"][0]["engine_kwargs"]["mm_encoder_tp_mode"] == "data"


@pytest.mark.parametrize("config", [{"quantization_config": ["bits", 4]}, {"quantization_config": "awq"}, ["not", "a dict"]])
def test_a_config_in_another_form_is_no_quantization_config(config: Any) -> None:
    assert facts.weight_bits("org/Model-7B", config, None) is None
    assert facts.detect_quantization("org/Model-7B", [], config, None) is None


@pytest.mark.anyio()
@pytest.mark.parametrize("content", ['[{"model_type": "x"}]', '"a text"'])
async def test_a_config_that_is_no_object_counts_as_no_config(
    content: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    """ASVS 5.0 V2.2.1: the repository's author wrote config.json; the detail view still opens."""
    import json
    from unittest.mock import MagicMock

    assert facts.architecture_from_config(json.loads(content)) == facts.Architecture()
    path = tmp_path / "config.json"
    path.write_text(content, encoding="utf-8")
    api = MagicMock()
    api.model_info.return_value = {"id": "org/odd", "siblings": [{"rfilename": "config.json", "size": 9}]}
    monkeypatch.setattr(hub.hub_guard, "require", lambda: None)
    monkeypatch.setattr("huggingface_hub.hf_hub_download", lambda *args, **kwargs: str(path))
    monkeypatch.setattr(hub.HubClient, "_api", lambda self: api)
    monkeypatch.setattr(hub, "_cache", hub._Cache())
    detail = await hub.HubClient().detail("org/odd")
    assert detail["max_context"] is None
