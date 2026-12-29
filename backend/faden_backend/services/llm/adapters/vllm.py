"""vLLM provider adapter — MVP engine with multi-vendor GPU support."""

from __future__ import annotations

import logging
import platform
import re
from typing import Any

import httpx

from faden_backend.db.models.llm import (
    ArtifactFormat,
    LLMModel,
    LLMProvider,
    LLMRuntime,
    ModelArtifact,
    ProviderType,
)
from faden_backend.services.gpu.detector import detect_gpus
from faden_backend.services.gpu.types import GpuVendor
from faden_backend.services.llm import runtime_guard
from faden_backend.services.llm.port_bind import LOOPBACK_BIND
from faden_backend.services.llm.base import (
    CompatResult,
    ContainerSpec,
    HealthStatus,
    ProviderAdapter,
)
from faden_backend.services.llm.registry import register_adapter
from faden_backend.settings import settings
from faden_backend.services.tls import default_httpx_verify

log = logging.getLogger(__name__)

# Nanosecond helpers for Docker healthcheck intervals
_SECOND_NS = 1_000_000_000

#: Docker takes only ``[a-zA-Z0-9][a-zA-Z0-9_.-]`` in a container name. The console names a runtime after its
#: model, often a repo id with an owner (``Qwen/Qwen2.5-0.5B-Instruct``), and Docker refused such a container.
_NOT_IN_A_CONTAINER_NAME = re.compile(r"[^a-zA-Z0-9_.-]")


def container_name(runtime_name: str) -> str:
    """The container's name: ``faden-vllm-`` and the runtime's name, each character Docker refuses as ``-``.

    A name Docker already took stays as it was, so the container of an existing runtime keeps its name.
    """
    return "faden-vllm-" + _NOT_IN_A_CONTAINER_NAME.sub("-", runtime_name)

# ── Image selection per GPU vendor ────────────────────────────────────
# vLLM publishes separate container images for CUDA and ROCm.
# The correct image is chosen based on the detected GPU vendor.
_VLLM_IMAGES: dict[GpuVendor, str] = {
    GpuVendor.NVIDIA: settings.default_vllm_image,
    GpuVendor.AMD: settings.default_vllm_rocm_image,
    # Intel and Apple are not supported by vLLM — CPU fallback
}

# vLLM >= 0.7 uses the V1 engine which only supports Flash Attention
# (requires compute capability >= 8.0).  For older NVIDIA GPUs
# (Turing CC 7.5, Volta CC 7.0) we fall back to the legacy image
# that uses the V0 engine with XFormers.
_VLLM_LEGACY_IMAGE = settings.default_vllm_legacy_image

#: The Docker Hub vLLM images are x86_64 only; NVIDIA Arm machines (GB10, Grace) take the NGC build.
_ARM_MACHINES = frozenset({"aarch64", "arm64"})


def on_arm() -> bool:
    """Whether this server runs on Arm: its own Docker then needs an Arm image."""
    return platform.machine().lower() in _ARM_MACHINES


def recommended_image(vendor: GpuVendor) -> str:
    """The vLLM image for a model on this server's own Docker with a GPU of *vendor*."""
    if vendor == GpuVendor.NVIDIA and on_arm():
        return settings.default_vllm_nvidia_arm_image
    return _VLLM_IMAGES.get(vendor, settings.default_vllm_image)


class VLLMAdapter(ProviderAdapter):
    """Maps generic runtime config to vLLM Docker container args."""

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def validate_model(
        self,
        model: LLMModel,
        artifacts: list[ModelArtifact],
    ) -> CompatResult:
        """VLLM works best with safetensors; reject pure GGUF-only models."""
        if not artifacts:
            return CompatResult(compatible=False, reason="No artifacts found for model.")
        formats = {a.format for a in artifacts}
        if formats == {ArtifactFormat.GGUF}:
            return CompatResult(
                compatible=False,
                reason="vLLM does not support GGUF-only models. Use llama.cpp instead.",
            )
        return CompatResult(compatible=True)

    # ------------------------------------------------------------------
    # Container spec
    # ------------------------------------------------------------------

    def build_container_spec(
        self,
        runtime: LLMRuntime,
        provider: LLMProvider,
        model: LLMModel,
        artifacts: list[ModelArtifact],
        model_store_root: str,
        hf_token: str | None = None,
    ) -> ContainerSpec:
        """
        Build a Docker container spec for vLLM.

        The host model store (which doubles as the HuggingFace cache) is
        mounted into the container at ``/root/.cache/huggingface/hub`` so
        vLLM can locate models by their repository ID, matching the
        approach shown in the official vLLM Docker documentation::

            docker run --gpus all \\
                -v ~/.cache/huggingface:/root/.cache/huggingface \\
                --ipc=host -p 8000:8000 \\
                vllm/vllm-openai:latest --model org/model-name

        GPU vendor auto-detection selects the correct container image
        (CUDA vs ROCm) and Docker passthrough mechanism automatically.
        """
        gc: dict[str, Any] = runtime.generic_config or {}
        # Without what nobody may set and without the approval stamp (runtime_guard.for_machine).
        pc: dict[str, Any] = runtime_guard.for_machine(runtime.provider_config)

        # ── GPU vendor detection & image selection ────────────────────
        inventory = detect_gpus()
        gpu_vendor = inventory.primary_vendor
        compute_api = inventory.primary_compute_api

        # Allow explicit override via provider_config
        if vendor_override := pc.get("gpu_vendor"):
            gpu_vendor = GpuVendor(vendor_override)

        # Select the correct vLLM image for the GPU vendor.
        # enforce_eager signals an older GPU (CC < 8.0) that needs the
        # V0 legacy image to avoid the FA2 crash in V1 engine.
        # Off unless set: the console sends it only when "Legacy GPU" is ticked, and its default (on) gave
        # every NVIDIA runtime made without it the legacy image's flags (float16, eager, XFORMERS).
        enforce_eager = gc.get("enforce_eager") is True
        if enforce_eager and gpu_vendor == GpuVendor.NVIDIA:
            default_image = _VLLM_LEGACY_IMAGE
        else:
            default_image = recommended_image(gpu_vendor)
        image = pc.get("image", default_image)

        log.info(
            "vLLM runtime %r: detected GPU vendor=%s, compute=%s, image=%s",
            runtime.name,
            gpu_vendor,
            compute_api,
            image,
        )

        # ── Model argument — pass the HF repo ID directly ────────────
        # We explicitly set ENTRYPOINT to ["vllm", "serve"] so the
        # container command is deterministic regardless of image version
        # (older images used CMD ["serve"], newer ones bake "serve" into
        # ENTRYPOINT).  CMD then carries only the flags.
        # The legacy image's `vllm serve` (v0.6.6) takes the model only as its first argument and exits on
        # `--model` alone ("the following arguments are required: model_tag"); the other images keep `--model`.
        model_name = model.hf_repo_id or str(model.id)
        entrypoint = ["vllm", "serve"]
        cmd = [model_name] if image == _VLLM_LEGACY_IMAGE else ["--model", model_name]

        # Generic config → vLLM flags
        if max_model_len := gc.get("max_model_len"):
            cmd += ["--max-model-len", str(max_model_len)]
        # Legacy GPUs (CC < 8.0) don't support bfloat16; default to float16
        # when enforce_eager is set and the user hasn't specified a dtype.
        dtype = gc.get("dtype") or ("float16" if enforce_eager else None)
        if dtype:
            cmd += ["--dtype", dtype]
        if gpu_mem := gc.get("gpu_memory_utilization"):
            cmd += ["--gpu-memory-utilization", str(gpu_mem)]
        if tp := gc.get("tensor_parallel_size"):
            cmd += ["--tensor-parallel-size", str(tp)]
        # Legacy mode runs inside Docker Desktop (WSL2) which typically has
        # only ~4 GiB of RAM.  Default to 1 GiB swap to avoid OOM during
        # model loading; the user can override by setting swap_space explicitly.
        swap_space = gc.get("swap_space")
        if swap_space is None and enforce_eager:
            swap_space = 1
        if swap_space is not None:
            cmd += ["--swap-space", str(swap_space)]
        if gc.get("enable_metrics"):
            cmd += ["--enable-metrics"]

        # CPU-only mode when no supported GPU is found
        if gpu_vendor in (GpuVendor.UNKNOWN, GpuVendor.APPLE) or not inventory.has_gpu:
            cmd += ["--device", "cpu"]
            log.warning(
                "No supported GPU for vLLM (vendor=%s). Running in CPU-only mode.",
                gpu_vendor,
            )

        # ── Enforce eager mode ────────────────────────────────────────
        # enforce_eager is resolved earlier (before image selection).
        # Add the CLI flag here; legacy image handles the rest.
        # Also disable ZMQ-based frontend multiprocessing: Docker Desktop
        # (WSL2) does not support epoll on ZMQ IPC sockets, causing a
        # ZMQError: Operation not supported crash right after model load.
        if enforce_eager:
            cmd += ["--enforce-eager", "--disable-frontend-multiprocessing"]

        # ── Structured engine args from provider_config ─────────────
        # The frontend wizard sends a dict of {flag: value} pairs under
        # provider_config.engine_args.  These are CLI flags without the
        # leading --.  We skip any flag already set by the legacy
        # generic_config handling above to avoid argparse duplication.
        #
        # Flags removed in newer vLLM versions — skip them for the
        # latest image to avoid "unrecognized arguments" crashes.
        # The legacy image (v0.6.6) still supports them.
        is_legacy_image = image == _VLLM_LEGACY_IMAGE
        _LEGACY_ONLY_FLAGS = {"task"}  # --task removed after v0.7.x

        # Values nobody may choose (runtime_guard.refused), saved before the
        # save refused them, are left out: the engine starts on its default.
        engine_args: dict[str, Any] = dict(pc.get("engine_args") or {})
        if engine_args:
            existing = {c.lstrip("-") for c in cmd if c.startswith("--")}
            for flag, value in engine_args.items():
                if not isinstance(flag, str) or not flag.replace("-", "").isalnum():
                    continue  # skip invalid flag names
                if flag in existing:
                    continue  # already set by generic_config
                if flag in _LEGACY_ONLY_FLAGS and not is_legacy_image:
                    continue  # flag removed in latest vLLM
                if isinstance(value, bool):
                    if value:
                        cmd.append(f"--{flag}")
                    elif not is_legacy_image:
                        # An explicit "off" for a flag vLLM turns on by itself
                        # (prefix caching, chunked prefill).  Every boolean
                        # since v0.9 takes the --no- form; the legacy image
                        # has store_true flags only, where absent is off.
                        cmd.append(f"--no-{flag}")
                else:
                    cmd += [f"--{flag}", str(value)]

        # Provider overlay → extra args (raw passthrough)
        if extra_args := pc.get("extra_args"):
            cmd += [str(arg) for arg in extra_args]

        # Host port — pick from config or let Docker assign. On the loopback
        # address only: vLLM asks no credential of a caller (port_bind.py).
        host_port = str(gc.get("host_port", "0"))
        ports = {
            "8000/tcp": [{"HostIp": LOOPBACK_BIND, "HostPort": host_port}],
        }

        # ── Volume mount — expose the HF cache to the container ──────
        # model_store_root IS the HF cache (standard layout with
        # models--org--model/snapshots/...).  We mount it into the
        # container and set HF_HUB_CACHE so vLLM resolves models there.
        # It is a bind source as the host's Docker reads it: a host path or a volume's name
        # (services/llm/store_mount.py). Read-only unless the model's own code may fetch files (below).
        hf_cache_mount = "/data/hf-cache"

        # GPU devices
        gpu_devices = gc.get("gpu_devices", "all")

        # ── Environment ───────────────────────────────────────────────
        # Check if trust-remote-code is enabled — models with custom code
        # (e.g. Jina, Qwen) may need to fetch tokenizer/processor files
        # at startup even when the weights are cached locally.
        trust_remote = bool(engine_args.get("trust-remote-code", False))
        # The store holds every model on this server: a model's code may change it only when it is let fetch
        # files at all (ASVS 5.0 V13.2.2).
        volumes = [f"{model_store_root}:{hf_cache_mount}" + ("" if trust_remote else ":ro")]

        env: list[str] = [
            # Point HuggingFace at our mounted cache directory
            f"HF_HUB_CACHE={hf_cache_mount}",
            # vLLM reports usage statistics to its makers unless told not to
            # (the certified runtime images set the same).
            "VLLM_NO_USAGE_STATS=1",
            "DO_NOT_TRACK=1",
        ]
        if trust_remote:
            # Allow network access for custom-code models so transformers
            # can fetch tokenizer/processor scripts not in the cache.
            env += ["HF_HUB_OFFLINE=0", "TRANSFORMERS_OFFLINE=0"]
            # Only a container allowed onto the network gets the token: an
            # offline one cannot use it, and a container's environment is
            # readable by anyone who can inspect it. It stays there until the
            # container is recreated (a stop and a start): a token removed or
            # replaced under Settings does not reach a running container.
            if hf_token:
                env.append(f"HF_TOKEN={hf_token}")
            else:
                log.warning(
                    "Runtime %r uses --trust-remote-code but no Hugging Face token is "
                    "configured. Download of custom model code may fail.",
                    runtime.name,
                )
        else:
            # Prevent vLLM from attempting downloads inside the container
            env += ["HF_HUB_OFFLINE=1", "TRANSFORMERS_OFFLINE=1"]
        if gc.get("log_level"):
            env.append(f"VLLM_LOG_LEVEL={gc['log_level']}")

        # Keep XFORMERS hint for the V0 fallback path (if V1 is
        # disabled externally or by a future vLLM version).
        if enforce_eager:
            env.append("VLLM_ATTENTION_BACKEND=XFORMERS")

        # ROCm-specific environment variables
        if gpu_vendor == GpuVendor.AMD:
            env.append("HSA_OVERRIDE_GFX_VERSION=11.0.0")  # Broad gfx compatibility
            if tp_val := gc.get("tensor_parallel_size"):
                # ROCm needs explicit visible device ordering for TP
                env.append(f"HIP_VISIBLE_DEVICES={','.join(str(i) for i in range(int(tp_val)))}")

        # Healthcheck
        healthcheck = {
            "Test": ["CMD-SHELL", "curl -sf http://localhost:8000/health || exit 1"],
            "Interval": 30 * _SECOND_NS,
            "Timeout": 10 * _SECOND_NS,
            "Retries": 5,
            "StartPeriod": 120 * _SECOND_NS,  # vLLM takes time to load models
        }

        labels = {
            "faden.service": "llm-runtime",
            "faden.runtime_id": str(runtime.id),
            "faden.provider": "vllm",
            "faden.gpu_vendor": gpu_vendor.value,
        }

        return ContainerSpec(
            image=image,
            name=container_name(runtime.name),
            cmd=cmd,
            entrypoint=entrypoint,
            env=env or None,
            ports=ports,
            volumes=volumes,
            gpu_devices=gpu_devices if inventory.has_gpu else None,
            gpu_vendor=gpu_vendor if inventory.has_gpu else None,
            ipc_mode="host",
            healthcheck=healthcheck,
            labels=labels,
        )

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------

    async def get_health(self, runtime: LLMRuntime) -> HealthStatus:
        """Hit the vLLM ``/health`` endpoint."""
        if not runtime.endpoint_url:
            return HealthStatus(healthy=False, detail="No endpoint URL configured")
        try:
            async with httpx.AsyncClient(verify=default_httpx_verify(), timeout=5.0) as client:
                resp = await client.get(f"{runtime.endpoint_url}/health")
                if resp.status_code == 200:
                    return HealthStatus(healthy=True)
                return HealthStatus(healthy=False, detail=f"HTTP {resp.status_code}")
        except Exception as exc:
            return HealthStatus(healthy=False, detail=str(exc))

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------

    def default_capabilities(self) -> dict[str, Any]:
        inventory = detect_gpus()
        return {
            "supports_gpu": True,
            "supports_openai_compat": True,
            "supports_embeddings": True,
            "supports_quant": True,
            "artifact_formats": ["safetensors"],
            "gpu_vendor": inventory.primary_vendor.value,
            "gpu_compute_api": inventory.primary_compute_api.value,
            "gpu_count": inventory.device_count,
            "recommended_image": recommended_image(inventory.primary_vendor),
        }

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_model_dir(
        model: LLMModel,
        artifacts: list[ModelArtifact],
        model_store_root: str,
    ) -> str:
        """Determine the host-side model directory for imported (non-HF) models."""
        if artifacts:
            from pathlib import Path  # noqa: PLC0415

            first_path = Path(artifacts[0].path)
            parent = str(first_path.parent)
            if parent and parent != ".":
                return parent

        return f"{model_store_root}/imports/{model.id}"


# Self-register on import
register_adapter(ProviderType.VLLM, VLLMAdapter)
