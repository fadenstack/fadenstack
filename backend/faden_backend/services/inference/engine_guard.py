"""Which engine settings of a deployment only a superuser may set.

``engine.config`` reaches vLLM as keyword arguments on the GPU machines
(``drivers/ray/compiler.py``), and operators -- a role an administrator can hand
to anyone -- may write it. Most of vLLM's arguments tune performance. Some do
more than that:

* they run code the model repository or the setting brings along
  (``trust_remote_code``), or import a named class (``scheduler_cls``,
  ``logits_processors``, the KV connectors ...);
* they read or write files on the machine outside the model store
  (``allowed_local_media_path``, ``tokenizer``, ``chat_template`` as a path ...);
* they send traffic or credentials somewhere else (``otlp_traces_endpoint``,
  ``hf_token``).

An operator may not set those. A superuser may, and the console says what each
one means before it lets them. The rule is an allow-list (deny by default): an
operator may set the settings that only tune the engine (``TUNING_SETTINGS``)
and the ones whose value this module checks. Any other setting, one a later
vLLM adds included, is for a superuser until it is reviewed and listed.

An operator who edits a deployment a superuser set up keeps the settings that
were already there: the console sends the whole spec back, and refusing the
unchanged part would make the deployment uneditable.

This runs where the deployment is saved (``DeploymentService``), because the
reconciler that compiles it has no user. A superuser's save stamps what only a
superuser may set (``APPROVAL``: a digest of each such setting, by whom, when).
A save by anyone else keeps the stamp of what stays unchanged, and may remove
what it covers, but adds and changes nothing. The reconciler applies a
deployment only when the stamp covers every such setting as it stands
(``unapproved``), so one saved before the stamp existed does not start again
until a superuser saves it (ASVS 5.0 V8.3.1). Every save goes through
:func:`approve_spec`, which drops a stamp the request carries: only the server
writes one.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from faden_backend.settings import settings

#: Settings that run code, import a class, hand the engine a credential, or send,
#: write or log data where it does not go otherwise, with what each one does.
#: Superuser only, whatever the value (a switch in ``SWITCHES`` may be switched off).
CODE_SETTINGS: dict[str, str] = {
    "trust_remote_code": "runs the Python code that ships inside the model's repository on the GPU machines",
    "scheduler_cls": "imports and runs a named Python class as the engine's scheduler",
    "logits_processors": "imports and runs named Python classes on every token",
    "io_processor_plugin": "loads a named plugin into the engine",
    "tool_parser_plugin": "loads a Python file as a tool-call parser",
    "reasoning_parser_plugin": "loads a Python file as a reasoning parser",
    "worker_cls": "imports and runs a named Python class as the engine's worker",
    "worker_extension_cls": "imports a named Python class into every worker",
    "distributed_executor_backend": "can name a Python class to run the engine's workers",
    "model_class_overrides": "replaces the class that implements the model",
    "kv_transfer_config": "loads a KV-cache connector, which can be an imported module",
    "ec_transfer_config": "loads an encoder-cache connector, which can be an imported module",
    "kv_events_config": "publishes KV-cache events to an address",
    "weight_transfer_config": "loads weights through a connector",
    "model_loader_extra_config": "hands the weight loader URIs and options of its own",
    "additional_config": "passes free-form options to platform plugins",
    "hf_token": "puts a Hugging Face credential into the stored deployment",
    "otlp_traces_endpoint": "sends request traces to an address",
    "ssl_keyfile": "reads a private key from a file on the machine",
    "ssl_certfile": "reads a certificate from a file on the machine",
    "ssl_ca_certs": "reads certificates from a file on the machine",
    "allowed_local_media_path": "lets requests read files from a directory on the machine",
    # Checked against vLLM 0.31 (``logger.py``, ``config/logging.py``): the file is
    # handed to Python's ``logging.config.dictConfig``, which imports and calls the
    # factories it names.
    "log_config_file": (
        "loads a Python logging configuration from a file, which can import and run named Python callables"
    ),
    "logging_config": (
        "can load a Python logging configuration from a file, which can import and run named Python callables"
    ),
    # Personal data stays out of logs: vLLM's request logger writes each prompt
    # (``entrypoints/serve/utils/request_logger.py``).
    "enable_log_requests": "writes each request's prompt to the engine's log",
    "enable_log_outputs": "writes each answer to the engine's log",
    "enable_trace_replay": "lets each request choose the tokens the model returns",
    "profiler_config": "writes profiler traces to a directory on the machine",
    "master_addr": "connects the engine's workers to the address it names",
    "data_parallel_address": "connects the engine's data-parallel ranks to the address it names",
    "watermark_config": (
        "switches off the text watermark that marks this model's answers as AI-generated "
        "(EU AI Act Art. 50(2)); the installation's own key is used otherwise, never one in the deployment"
    ),
}

#: Where a superuser's save keeps its stamp in a deployment's spec: ``engine.superuser_approval``.
APPROVAL = "superuser_approval"

#: Settings that take a model reference or a file. A repository id is fine for an
#: operator; a path or a URL is only fine inside the model store.
PATH_SETTINGS: dict[str, str] = {
    "model": "the model to load",
    "tokenizer": "the tokenizer to load",
    "hf_config_path": "the model configuration to load",
    "download_dir": "the directory weights are loaded from",
    "generation_config": "the generation configuration folder",
    "chat_template": "the chat template file",
    "lora_modules": "adapter files",
    "mm_encoder_fp8_scale_path": "a scale file to read",
    "mm_encoder_fp8_scale_save_path": "a file to write",
    "speculative_model": "the draft model to load",
    "spec_model": "the draft model to load",
    "qlora_adapter_name_or_path": "an adapter to load",
}

#: Settings in ``CODE_SETTINGS`` that are switches: off is fine for anyone.
SWITCHES = frozenset({
    "trust_remote_code", "enable_log_requests", "enable_log_outputs", "enable_trace_replay",
})

#: Switches whose name says "disable": switching them off turns on what they
#: disable. ``disable_log_requests`` is gone from vLLM 0.31, but an older engine
#: image still reads ``--no-disable-log-requests`` as "log every prompt".
INVERTED_SWITCHES: dict[str, str] = {
    "disable_log_requests": "switched off writes each request's prompt to the engine's log",
}

#: Settings that only some values make superuser only, each with those values and why.
#: DEBUG (and NOTSET, which lets it through) writes request contents, prompts
#: included, to the log (vLLM 0.31 ``entrypoints/chat_utils.py``); logs hold no
#: personal data.
VALUE_SETTINGS: dict[str, dict[str, str]] = {
    "log_level": dict.fromkeys(
        ("debug", "notset"), "writes request contents, prompts included, to the engine's log",
    ),
    # The API server's own log: uvicorn's trace level logs the request traffic.
    "uvicorn_log_level": dict.fromkeys(
        ("debug", "trace"), "writes request traffic to the server's log",
    ),
}

#: Keys of a nested setting that only a superuser may set, whatever the value:
#: vLLM 0.31's ``config/compilation.py``. A compile cache is read back with
#: ``pickle.loads`` (``compilation/caching.py``), so one in the model store, where
#: a downloaded repository lands, would run what that repository brings.
_NESTED_GUARDED_KEYS: dict[str, dict[str, str]] = {
    "compilation_config": {
        "cache_dir": "loads compiled code from a directory, which vLLM unpickles",
        "debug_dump_path": "writes debug files to a path on the machine",
        "inductor_passes": "imports and runs named Python functions",
    },
}

#: Values nobody may choose, superusers included, each with the reason
#: (``REFUSED_VALUES`` below lists them). The console leaves the same choices
#: out (``frontend/app/lib/engine/refusedChoices.json``, a test compares the two).
#:
#: - The prefix-cache key decides which cached text a request may reuse, and on
#:   a shared server it must come from a cryptographic hash (ASVS 5.0 V11.4.1).
#:   xxHash is not one. vLLM's default is sha256.
#: - The weights come from the model store (ASVS 5.0 V15.3.1 for what is
#:   deserialised, V13.2.4 for where it is fetched from). Checked against vLLM
#:   0.31's loaders: ``ipc_cache`` unpickles what a local process sends
#:   (``weight_cache/protocol.py``), ``modelexpress`` fetches from a server.
#:   ``tensorizer`` and ``runai_streamer`` reach another store only through
#:   ``model_loader_extra_config`` or a model address, which are checked already.
#: - The multimodal processor cache stays in the process (``lru``, vLLM's default).
#:   Checked against vLLM 0.31: its shared-memory cache (``shm``) passes the
#:   cached inputs between processes as pickled Python objects
#:   (``shm_object_storage.py``; ASVS 5.0
#:   V15.3.1). Review this when the runtime's vLLM changes.
REFUSED_WHY: dict[str, dict[str, str]] = {
    "prefix_caching_hash_algo": dict.fromkeys(
        ("xxhash", "xxhash_cbor"),
        "is not a cryptographic hash, so requests could share cached text; "
        "leave it unset (sha256) or choose sha256_cbor",
    ),
    "load_format": {
        "ipc_cache": "takes the weights from a local process, which sends them as pickled Python objects; "
                     "leave it unset (auto) to load them from the model store",
        "modelexpress": "fetches the weights from a ModelExpress server; "
                        "leave it unset (auto) to load them from the model store",
    },
    "mm_processor_cache_type": {
        "shm": "passes cached multimodal inputs between processes as pickled Python objects; "
               "leave it unset (lru) to keep the cache in the process",
    },
}
REFUSED_VALUES: dict[str, frozenset[str]] = {setting: frozenset(why) for setting, why in REFUSED_WHY.items()}

#: Settings whose value is a JSON object: their nested keys and strings are
#: looked at as well.
_NESTED = frozenset({
    "attention_config", "compilation_config", "default_chat_template_kwargs", "default_mm_loras",
    "diffusion_config", "fault_tolerance_config", "hf_overrides", "kernel_config", "limit_mm_per_prompt",
    "media_io_kwargs", "mm_processor_kwargs", "override_generation_config", "pooler_config",
    "quantization_config", "reasoning_config", "speculative_config", "structured_outputs_config",
})

#: Settings that only tune the engine: memory, batching and scheduling, parallel
#: sizes, kernels and backends, data types, quantization, vLLM's own parsers, the
#: answer's format and metrics. Anyone who may edit a deployment may set them. Every
#: other setting is a superuser's (deny by default, ASVS 5.0 V8.2.1) unless a rule
#: above checks its value; one that a later vLLM adds stays a superuser's until it is
#: reviewed. The review of vLLM 0.31's settings is ``tests/fixtures/vllm_0_31_settings.json``.
#: Left out on purpose: ``revision``, ``code_revision`` and ``tokenizer_revision`` (another
#: revision of the repository; models come from the model store) and ``device_ids``
#: (devices other than the ones Ray gave the copy).
TUNING_SETTINGS: frozenset[str] = frozenset({
    "aggregate_engine_logging", "all2all_backend", "allow_deprecated_quantization",
    "anthropic_disabled_thinking_effort", "api_server_count", "async_scheduling", "attention_backend",
    "block_size", "chat_template_content_format", "cohere_format", "cohere_is_reasoning_model",
    "config_format", "convert", "cp_kv_cache_interleave_size", "cpu_distributed_timeout_seconds",
    "cpu_offload_gb", "cpu_offload_params", "cudagraph_capture_sizes", "cudagraph_metrics",
    "data_parallel_backend", "data_parallel_external_lb", "data_parallel_hybrid_lb",
    "data_parallel_rank", "data_parallel_size", "data_parallel_size_local", "data_parallel_start_rank",
    "dbo_decode_token_threshold", "dbo_prefill_token_threshold", "dcp_comm_backend",
    "dcp_kv_cache_interleave_size", "dcp_q_replicate", "decode_context_parallel_size",
    "disable_cascade_attn", "disable_chunked_mm_input", "disable_custom_all_reduce",
    "disable_hybrid_kv_cache_manager", "disable_log_stats", "disable_nccl_for_dp_synchronization",
    "disable_sliding_window", "distributed_timeout_seconds", "dp_sync_interval", "dtype",
    "enable_auto_tool_choice", "enable_batch_sharded_sampling", "enable_chunked_prefill",
    "enable_cumem_allocator", "enable_dbo", "enable_ep_weight_filter", "enable_eplb",
    "enable_expert_parallel", "enable_flash_late_interaction", "enable_force_include_usage",
    "enable_lora", "enable_mamba_cache_stochastic_rounding", "enable_mamba_shared_prefix_checkpoint",
    "enable_mfu_metrics", "enable_mixed_moe_lora_format", "enable_moe_shared_loras",
    "enable_per_request_metrics", "enable_prefix_caching", "enable_prompt_tokens_details",
    "enable_return_routed_experts", "enable_server_load_tracking", "enable_tower_connector_lora",
    "enforce_eager", "exclude_tools_when_tool_choice_none", "expert_placement_strategy",
    "fail_on_environ_validation", "fully_sharded_loras", "gdn_prefill_backend",
    "gpu_memory_utilization", "interleave_mm_strings", "kda_decode_backend", "kda_prefill_backend",
    "kv_cache_dtype", "kv_cache_dtype_skip_layers", "kv_cache_memory_bytes", "kv_cache_metrics",
    "kv_cache_metrics_sample", "kv_offloading_size", "kv_sharing_fast_prefill", "language_model_only",
    "linear_backend", "logprobs_mode", "long_prefill_token_threshold",
    "long_prefill_token_threshold_adaptive", "lora_dtype", "lora_target_modules", "mamba_backend",
    "mamba_block_size", "mamba_cache_dtype", "mamba_cache_mode", "mamba_cache_philox_rounds",
    "mamba_ssm_cache_dtype", "mamba_ssu_algorithm", "max_cpu_loras", "max_cudagraph_capture_size",
    "max_lora_cls_labels", "max_lora_rank", "max_loras", "max_model_len", "max_num_active_seqs",
    "max_num_batched_tokens", "max_num_queued_reqs", "max_num_queued_tokens",
    "max_num_scheduled_tokens", "max_num_seqs", "max_parallel_loading_workers",
    "mm_device_do_normalize", "mm_encoder_attn_backend", "mm_encoder_attn_dtype",
    "mm_encoder_fp8_scale_save_margin", "mm_encoder_only", "mm_encoder_tp_mode", "mm_hasher_algorithm",
    "mm_ipc_gpu_memory_gb", "mm_processor_cache_gb", "mm_processor_cache_type", "mm_processor_device",
    "mm_shm_cache_max_object_size_mb", "mm_tensor_ipc", "model_impl", "moe_backend", "nnodes",
    "node_rank", "num_gpu_blocks_override", "numa_bind", "numa_bind_cpus", "numa_bind_nodes",
    "offload_backend", "offload_group_size", "offload_num_in_group", "offload_params",
    "offload_prefetch_step", "optimization_level", "per_request_spec_decode_metrics",
    "performance_mode", "pipeline_parallel_size", "prefill_context_parallel_size",
    "prefill_schedule_interval", "prefix_cache_retention_interval", "prefix_match_unit", "quantization",
    "reasoning_parser", "renderer_num_workers", "replayssm_buffer_len", "response_role",
    "return_sampling_mask", "return_tokens_as_token_ids", "runner", "safetensors_load_strategy",
    "safetensors_prefetch_block_size", "safetensors_prefetch_num_threads", "scheduler_reserve_full_isl",
    "scheduling_policy", "seed", "served_model_name", "shutdown_timeout", "skip_mm_profiling",
    "sparse_indexer_topk_backend", "spec_method", "spec_tokens", "specialize_active_lora",
    "sse_keep_alive_interval", "stream_interval", "swa_bounded_replay", "tensor_parallel_size",
    "tokenizer_mode", "tool_call_parser", "tool_strict_level", "ubatch_size", "use_fp64_gumbel",
    "use_replayssm", "use_tqdm_on_load", "video_pruning_method", "video_pruning_rate", "watermark",
})

#: Tuning settings that choose one of vLLM's own implementations by name: a backend,
#: a parser, a data type. The value is a plain name, never a module path, a class or a
#: file (ASVS 5.0 V2.2.1).
_BY_NAME = frozenset({
    "all2all_backend", "anthropic_disabled_thinking_effort", "attention_backend",
    "chat_template_content_format", "cohere_format", "config_format", "convert", "data_parallel_backend",
    "dcp_comm_backend", "dtype", "expert_placement_strategy", "gdn_prefill_backend", "kda_decode_backend",
    "kda_prefill_backend", "kv_cache_dtype", "linear_backend", "logprobs_mode", "lora_dtype", "mamba_backend",
    "mamba_cache_dtype", "mamba_cache_mode", "mamba_ssm_cache_dtype", "mamba_ssu_algorithm",
    "mm_encoder_attn_backend", "mm_encoder_attn_dtype", "mm_encoder_tp_mode", "mm_hasher_algorithm",
    "mm_processor_cache_type", "mm_tensor_ipc", "model_impl", "moe_backend", "offload_backend",
    "optimization_level", "performance_mode", "quantization", "reasoning_parser", "runner",
    "safetensors_load_strategy", "scheduling_policy", "sparse_indexer_topk_backend", "spec_method",
    "tokenizer_mode", "tool_call_parser", "tool_strict_level", "video_pruning_method",
})
_PLAIN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_+-]*$")

#: Everything an operator may set: the tuning settings, and the settings whose value
#: is checked (the console locks every other one for an operator).
OPERATOR_SETTINGS: frozenset[str] = (
    TUNING_SETTINGS | frozenset(PATH_SETTINGS) | frozenset(VALUE_SETTINGS) | frozenset(INVERTED_SWITCHES)
    | _NESTED | frozenset(REFUSED_VALUES)
)

#: A picture model (``engine.name: diffusers``) runs in the runtime's image app, not vLLM.
#: Its engine settings are these alone: the compiler refuses any other
#: (``drivers/ray/compiler.py``, ``IMAGE_SETTINGS``, kept equal by a test).
_PICTURE_ENGINE = "diffusers"
_PICTURE_SETTINGS = frozenset({"dtype", "num_inference_steps", "guidance_scale", "size", "max_pixels"})

#: A nested key that names code to import or a file to read, whatever it is nested in.
#: (``auto_map`` is how a model's configuration points at repository code.)
_NESTED_CODE_KEY = re.compile(r"(_module_path|_module|_cls|_class|_plugin|_script)$|^auto_map$")

_LOCAL_PATH_START = re.compile(r"^(/|\\|~|\.|[A-Za-z]:)")

#: Where a model lives on a machine: the server's store, and where the runtime
#: container mounts it.
_CONTAINER_MODEL_STORE = "/models"


def _norm(key: str) -> str:
    return key.strip().lstrip("-").replace("-", "_")


def is_path_like(value: Any) -> bool:
    """Whether *value* names a file or a URL rather than a hub repository id."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    return bool(text) and (bool(_LOCAL_PATH_START.match(text)) or "://" in text or "\\" in text or ".." in text.split("/"))


def store_roots() -> list[str]:
    roots = [posixpath.normpath(str(settings.model_store_root).replace("\\", "/")), _CONTAINER_MODEL_STORE]
    return [r for r in roots if r and r != "."]


def in_model_store(value: str) -> bool:
    """Whether *value* is a path inside the model store (no ``..``, no URL)."""
    text = value.strip().replace("\\", "/")
    if "://" in text or ".." in text.split("/") or text.startswith("~"):
        return False
    path = posixpath.normpath(text)
    return any(path == root or path.startswith(root.rstrip("/") + "/") for root in store_roots())


def _as_object(value: Any) -> Any:
    """A JSON setting kept as text, read into the object it holds (text that is not JSON stays text)."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _walk(value: Any) -> Iterable[tuple[str | None, Any]]:
    """Every (key, leaf) of a nested value; the key is ``None`` for a list item."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(item, (Mapping, list)):
                yield str(key), item  # the container itself, for key checks
                yield from _walk(item)
            else:
                yield str(key), item
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (Mapping, list)):
                yield from _walk(item)
            else:
                yield None, item


def problems(key: str, value: Any) -> list[str]:
    """What is wrong with one engine setting for an operator, as sentences; empty when nothing."""
    name = _norm(key)
    if name in CODE_SETTINGS or name in INVERTED_SWITCHES:
        return _code_problems(name, value)
    if name in VALUE_SETTINGS:
        why = VALUE_SETTINGS[name].get(str(value).strip().lower()) if isinstance(value, str) else None
        return [f"{name} {value.strip()} {why}"] if why else []
    if name in PATH_SETTINGS:
        return _path_problems(name, value)
    if name in _NESTED:
        return _nested_problems(name, value)
    return _tuning_problems(name, value)


def _code_problems(name: str, value: Any) -> list[str]:
    """A setting of ``CODE_SETTINGS`` or ``INVERTED_SWITCHES``: a switch only when it is on."""
    if name in INVERTED_SWITCHES:
        on = value is True or str(value).strip().lower() in ("true", "1")
        return [] if on else [f"{name} {INVERTED_SWITCHES[name]}"]
    if name in SWITCHES and value in (False, None, "false", "False", 0):
        return []  # switching it off is always fine
    return [f"{name} {CODE_SETTINGS[name]}"]


def _plain(leaf: Any) -> bool:
    if leaf is None or isinstance(leaf, (bool, int, float)):
        return True
    return isinstance(leaf, str) and (not leaf.strip() or bool(_PLAIN_NAME.match(leaf.strip())))


def _tuning_problems(name: str, value: Any) -> list[str]:
    """A setting without a rule of its own: open only on the list of tuning settings (deny by default)."""
    if name in REFUSED_VALUES:
        return []  # its weak values are refused for everyone (``refused_settings``)
    if name not in TUNING_SETTINGS:
        return [f"{name} is not one of the engine's tuning settings"]
    if name not in _BY_NAME:
        return []
    leaves = value if isinstance(value, list) else [value]
    return [
        f"{name} {leaf!r} is not a plain name: only vLLM's own choices are open to everyone"
        for leaf in leaves if not _plain(leaf)
    ]


def _path_problems(name: str, value: Any) -> list[str]:
    """The paths or URLs outside the model store that a model or file setting names."""
    out: list[str] = []
    leaves = [leaf for _, leaf in _walk(_as_object(value))] if isinstance(_as_object(value), (Mapping, list)) else [value]
    for leaf in leaves:
        if name == "chat_template" and isinstance(leaf, str) and ("\n" in leaf or "{%" in leaf or "{{" in leaf):
            continue  # a template written out, not a file
        if is_path_like(leaf) and not in_model_store(str(leaf)):
            out.append(f"{name} ({PATH_SETTINGS[name]}) is {leaf!r}, which is outside the model store")
    return out


def _nested_problems(name: str, value: Any) -> list[str]:
    """What is wrong with the keys and strings inside a setting whose value is a JSON object."""
    out: list[str] = []
    keys = _NESTED_GUARDED_KEYS.get(name, {})
    for nested_key, leaf in _walk(_as_object(value)):
        if nested_key in keys:
            out.append(f"{name}.{nested_key} {keys[nested_key]}")
        elif name == "compilation_config" and nested_key == "backend" and "." in str(leaf):
            out.append(f"{name}.backend {leaf!r} imports a named Python function as the compiler")
        elif nested_key and _NESTED_CODE_KEY.search(nested_key):
            out.append(f"{name}.{nested_key} names code to load or a file to read")
        elif isinstance(leaf, str) and is_path_like(leaf) and not in_model_store(leaf):
            out.append(f"{name} refers to {leaf!r}, which is outside the model store")
    return out


def guarded_settings(config: Mapping[str, Any] | None, previous: Mapping[str, Any] | None = None) -> dict[str, list[str]]:
    """The settings of *config* an operator may not set, with why; ones unchanged from *previous* pass."""
    previous = {_norm(k): v for k, v in (previous or {}).items()}
    found: dict[str, list[str]] = {}
    for key, value in (config or {}).items():
        why = problems(key, value)
        if why and not (_norm(key) in previous and previous[_norm(key)] == value):
            found[_norm(key)] = why
    return found


def refused_value(key: str, value: Any) -> str | None:
    """Why nobody may give *key* this *value* (see ``REFUSED_VALUES``), or ``None``.

    vLLM's command line takes a flag's name shortened (``--prefix-caching-hash``
    for ``--prefix-caching-hash-algo``), so a key the refused setting's name
    starts with counts as that setting.
    """
    name = _norm(str(key))
    if not name or not isinstance(value, str):
        return None
    chosen = value.strip().lower()
    for setting, reasons in REFUSED_WHY.items():
        if setting.startswith(name) and chosen in reasons:
            return f"{setting} {value.strip()!r} {reasons[chosen]}"
    return None


def refused_settings(config: Mapping[str, Any] | None) -> list[str]:
    """Why each setting of *config* that nobody may choose is refused."""
    return [why for key, value in (config or {}).items() if (why := refused_value(key, value))]


def without_refused(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """*config* less the values nobody may choose: what saved them earlier starts on vLLM's default."""
    return {key: value for key, value in (config or {}).items() if refused_value(key, value) is None}


def split_refused_arguments(argv: Iterable[Any]) -> tuple[list[str], list[str]]:
    """Command-line arguments less ``--flag value`` or ``--flag=value`` pairs nobody may choose, and why."""
    tokens = [str(item) for item in argv]
    kept: list[str] = []
    reasons: list[str] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token.startswith("--"):
            flag, equals, value = token.partition("=")
            width = 1
            if not equals and i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
                value, width = tokens[i + 1], 2
            why = refused_value(flag, value) if (equals or width == 2) else None
            if why:
                reasons.append(why)
                i += width
                continue
        kept.append(token)
        i += 1
    return kept, reasons


def artifact_problems(artifacts: Mapping[str, Any] | None) -> list[str]:
    """``artifacts.root_path`` outside the model store, for an operator."""
    path = (artifacts or {}).get("root_path")
    if is_path_like(path) and not in_model_store(str(path)):
        return [f"artifacts.root_path is {path!r}, which is outside the model store"]
    return []


class EngineSettingsRefused(Exception):
    """The deployment sets something only a superuser may; the message says what."""

    def __init__(self, reasons: list[str]) -> None:
        self.reasons = reasons
        super().__init__(
            "Only an administrator (superuser) may set this: " + "; ".join(reasons) + "."
        )


class EngineSettingsUnapproved(EngineSettingsRefused):
    """The deployment holds settings only a superuser may set, and no superuser approved them as they are."""

    def __init__(self, names: list[str]) -> None:
        self.reasons = names
        Exception.__init__(
            self,
            "No administrator (superuser) has approved these settings of the deployment, which only an "
            "administrator may set: " + ", ".join(names) + ". It does not start again until an administrator "
            "saves it, or the settings are removed.",
        )


def engine_settings(spec: Mapping[str, Any]) -> dict[str, Any]:
    """``engine.config`` of *spec* as this guard reads it: a picture model's own settings are not vLLM's."""
    engine = spec.get("engine") or {}
    config = dict(engine.get("config") or {})
    if str(engine.get("name") or "").strip().lower() == _PICTURE_ENGINE:
        config = {key: value for key, value in config.items() if key not in _PICTURE_SETTINGS}
    return config


def _digest(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def held(spec: Mapping[str, Any]) -> dict[str, str]:
    """What only a superuser may set in *spec*, each with a digest of its value; empty when nothing."""
    out = {
        f"engine.config.{_norm(key)}": _digest(value)
        for key, value in engine_settings(spec).items() if problems(key, value)
    }
    artifacts = spec.get("artifacts") or {}
    if artifact_problems(artifacts):
        out["artifacts.root_path"] = _digest(artifacts.get("root_path"))
    return out


def _approved(spec: Mapping[str, Any] | None) -> dict[str, Any]:
    stamp = ((spec or {}).get("engine") or {}).get(APPROVAL)
    return dict(stamp) if isinstance(stamp, Mapping) and isinstance(stamp.get("settings"), Mapping) else {}


def unapproved(spec: Mapping[str, Any]) -> list[str]:
    """The settings of *spec* only a superuser may set that no superuser's save approved as they stand."""
    approved = _approved(spec).get("settings") or {}
    return sorted(name for name, digest in held(spec).items() if approved.get(name) != digest)


#: A setting whose value a notice leaves out, as it may be a secret.
#: Inside a value, such keys show as ``***``.
_SECRET_NAME = re.compile(r"token(?!s|izer)|secret|passw|api_?key|credential|private", re.IGNORECASE)
#: The user and password part of an address (``https://user:pass@host``), shown as ``***``.
_USERINFO = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")
_HIDDEN = "***"
_SHOWN_LENGTH = 200


def _without_secrets(value: Any) -> Any:
    """*value* as a notice may show it: keys that may hold a secret and the user part of addresses hidden."""
    if isinstance(value, Mapping):
        return {
            key: _HIDDEN if _SECRET_NAME.search(str(key)) else _without_secrets(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_without_secrets(item) for item in value]
    if isinstance(value, str):
        return _USERINFO.sub(lambda match: match.group("scheme") + _HIDDEN + "@", value)
    return value


def unapproved_settings(spec: Mapping[str, Any]) -> dict[str, str | None]:
    """:func:`unapproved` with each value as text; ``None`` for a setting whose value may be a secret."""
    return shown_values(spec, unapproved(spec))


def shown_values(spec: Mapping[str, Any], names: Iterable[str]) -> dict[str, str | None]:
    """Each of *names* (as :func:`held` names them) with its value in *spec*, as a notice may show it.

    ``None`` for a setting whose name suggests a secret. Inside a value, the
    user part of an address and keys that may hold a secret show as ``***``;
    a long value is cut.
    """
    values: dict[str, Any] = {
        f"engine.config.{_norm(key)}": value for key, value in engine_settings(spec).items()
    }
    values["artifacts.root_path"] = (spec.get("artifacts") or {}).get("root_path")
    shown: dict[str, str | None] = {}
    for name in names:
        if _SECRET_NAME.search(name):
            shown[name] = None
            continue
        value = values.get(name)
        held_object = _as_object(value)  # a JSON setting kept as text is read, so its keys are checked too
        if isinstance(held_object, (Mapping, list)):
            value = held_object
        value = _without_secrets(value)
        text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
        shown[name] = text if len(text) <= _SHOWN_LENGTH else text[: _SHOWN_LENGTH - 1] + "\u2026"
    return shown


def to_approve(spec: Mapping[str, Any], previous: Mapping[str, Any] | None = None) -> list[str]:
    """What a superuser's save of *spec* would approve that *previous* does not hold approved as it is.

    The console names these before an administrator confirms the save.
    """
    approved = _approved(previous).get("settings") or {}
    return sorted(name for name, digest in held(spec).items() if approved.get(name) != digest)


def approve_spec(
    spec: dict[str, Any], *, previous: Mapping[str, Any] | None, superuser: bool, by: str,
) -> list[str]:
    """Stamp *spec* in place with what it needs, or refuse the save; return what a superuser approved.

    A superuser's save stamps every setting only a superuser may set. Anyone
    else's save keeps the stamp of what stays as a superuser approved it, and
    may remove such settings; it raises :class:`EngineSettingsRefused` when it
    adds or changes one, and :class:`EngineSettingsUnapproved` when it keeps
    one no superuser approved (one saved before the stamp existed).
    """
    engine = spec.get("engine")
    if isinstance(engine, dict):
        engine.pop(APPROVAL, None)  # only the server writes one
    now = held(spec)
    if not now:
        return []
    engine = spec.setdefault("engine", {})
    if superuser:
        when = datetime.now(UTC).isoformat(timespec="seconds")
        engine[APPROVAL] = {"settings": now, "by": by, "at": when}
        return sorted(now)
    check_spec(spec, previous=previous)
    before = _approved(previous)
    approved = before.get("settings") or {}
    missing = sorted(name for name, digest in now.items() if approved.get(name) != digest)
    if missing:
        raise EngineSettingsUnapproved(missing)
    engine[APPROVAL] = {**before, "settings": now}
    return []


def check_spec(spec: Mapping[str, Any], *, previous: Mapping[str, Any] | None = None) -> None:
    """Raise :class:`EngineSettingsRefused` when *spec* sets what an operator may not.

    *previous* is the spec the deployment has now (``None`` for a new one):
    whatever it already holds stays.
    """
    reasons: list[str] = []
    engine = engine_settings(spec)
    before = engine_settings(previous or {})
    for key, why in guarded_settings(engine, before).items():
        reasons.extend(f"engine.config.{item}" for item in why)
    artifacts = spec.get("artifacts") or {}
    if (artifacts.get("root_path") != ((previous or {}).get("artifacts") or {}).get("root_path")):
        reasons.extend(artifact_problems(artifacts))
    if reasons:
        raise EngineSettingsRefused(reasons)
