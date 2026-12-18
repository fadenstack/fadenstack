"""Environment variables that reach Ray and the models it serves: the one list.

A cluster's settings (``node_env_vars``) and a deployment's spec
(``extensions.env_vars``) may set the names in ``SETTABLE``. The server itself
sets the names in ``SERVER_SET`` as well. Every other name is refused: a list of
what may pass, not of what may not (ASVS 5.0 V2.2.1).

A name is listed only when its value is a number, a switch, a word from a fixed
set, or the name of a network interface or adapter. No listed name takes a path,
a library, a plugin, a module, a config file, a callable, an address to reach, a
proxy, a cache or a home folder, and none changes TLS, authentication or offline
mode. Each name has a pattern its whole value must match.

The same file is kept, byte for byte, in two places: the backend checks a cluster
or deployment when it is saved and again when it starts
(``faden_backend/services/inference/drivers/ray/runtime_env_names.py``), and the
agent applies it once more on the machine (``faden_agent/ray/runtime_env_names.py``).
A test compares the two. Change both or neither.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class Rule:
    """What one name is for and the values it takes."""

    purpose: str
    #: The whole value must match (``re.fullmatch``).
    pattern: str
    #: Bounds for a whole-number value, when the pattern alone cannot say them.
    low: int | None = None
    high: int | None = None

    def accepts(self, value: object) -> bool:
        """Whether *value* is one this name takes."""
        # A JSON number is taken as its text; anything else that is not text is refused.
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        text = value if isinstance(value, str) else None
        if text is None or re.fullmatch(self.pattern, text) is None:
            return False
        if self.low is not None or self.high is not None:
            number = int(text)
            if self.low is not None and number < self.low:
                return False
            if self.high is not None and number > self.high:
                return False
        return True


_SWITCH = r"[01]"
_WHOLE = r"[0-9]{1,10}"
_DECIMAL = r"[0-9]{1,6}(\.[0-9]{1,3})?"
# An interface or adapter name as NCCL, Gloo and UCX take it. A list may start
# with "^" (all but these) or "=" (exactly these).
_DEVICE = r"[A-Za-z0-9_.-]{1,32}"
_DEVICES = rf"[\^=]?{_DEVICE}(,{_DEVICE}){{0,15}}"
_PORTED = rf"{_DEVICE}(:[0-9]{{1,2}})?"
_PORTED_DEVICES = rf"[\^=]?{_PORTED}(,{_PORTED}){{0,15}}"
_LINK_LEVEL = r"(LOC|NVL|PIX|PXB|PHB|SYS|[0-5])"
_NCCL_SUBSYS = r"(INIT|COLL|P2P|SHM|NET|GRAPH|TUNING|ENV|ALLOC|CALL|PROXY|NVLS|BOOTSTRAP|REG|PROFILE|RAS|ALL)"
_NCCL_ALGO = r"(Ring|Tree|CollNetDirect|CollNetChain|NVLS|NVLSTree|PAT)"
_NCCL_PROTO = r"(LL|LL128|Simple)"
_UCX_TL = r"[a-z][a-z0-9_]{0,15}"
_ALLOC_ITEM = (
    r"(expandable_segments:(True|False)|max_split_size_mb:[0-9]{1,6}"
    r"|garbage_collection_threshold:0?\.[0-9]{1,3}|roundup_power2_divisions:[0-9]{1,2}"
    r"|backend:(native|cudaMallocAsync))"
)

#: Names a cluster's settings and a deployment's spec may set.
SETTABLE: dict[str, Rule] = {
    # NCCL: which network it uses and how hard it tries.
    "NCCL_SOCKET_IFNAME": Rule("network interfaces NCCL uses between machines", _DEVICES),
    "NCCL_IB_HCA": Rule("InfiniBand or RoCE adapters NCCL uses, with optional port", _PORTED_DEVICES),
    "NCCL_IB_GID_INDEX": Rule("RoCE GID index", _WHOLE, 0, 255),
    "NCCL_IB_TC": Rule("InfiniBand traffic class", _WHOLE, 0, 255),
    "NCCL_IB_TIMEOUT": Rule("InfiniBand timeout exponent", _WHOLE, 1, 31),
    "NCCL_IB_RETRY_CNT": Rule("InfiniBand retry count", _WHOLE, 0, 7),
    "NCCL_IB_DISABLE": Rule("switch InfiniBand off", _SWITCH),
    "NCCL_P2P_DISABLE": Rule("switch direct GPU-to-GPU copies off", _SWITCH),
    "NCCL_SHM_DISABLE": Rule("switch shared-memory transport off", _SWITCH),
    "NCCL_NVLS_ENABLE": Rule("switch NVLink SHARP on or off", _SWITCH),
    "NCCL_CUMEM_ENABLE": Rule("switch NCCL's cuMem allocator on or off", _SWITCH),
    "NCCL_NET_GDR_LEVEL": Rule("how close a NIC must be for GPUDirect RDMA", _LINK_LEVEL),
    "NCCL_P2P_LEVEL": Rule("how close two GPUs must be for direct copies", _LINK_LEVEL),
    "NCCL_CROSS_NIC": Rule("whether rings may cross NICs (0, 1 or 2)", r"[012]"),
    "NCCL_BUFFSIZE": Rule("buffer size in bytes", _WHOLE, 65536, 1 << 30),
    "NCCL_SOCKET_NTHREADS": Rule("socket threads per connection", _WHOLE, 1, 16),
    "NCCL_NSOCKS_PERTHREAD": Rule("sockets per thread", _WHOLE, 1, 64),
    "NCCL_MIN_NCHANNELS": Rule("lowest number of channels", _WHOLE, 1, 64),
    "NCCL_MAX_NCHANNELS": Rule("highest number of channels", _WHOLE, 1, 64),
    "NCCL_ALGO": Rule(
        "collective algorithms to use or (with ^) avoid", rf"\^?{_NCCL_ALGO}(,{_NCCL_ALGO}){{0,6}}",
    ),
    "NCCL_PROTO": Rule("protocols to use or (with ^) avoid", rf"\^?{_NCCL_PROTO}(,{_NCCL_PROTO}){{0,2}}"),
    "NCCL_DEBUG": Rule("NCCL log level", r"(VERSION|WARN|INFO|TRACE|ABORT)"),
    "NCCL_DEBUG_SUBSYS": Rule("NCCL log subsystems", rf"\^?{_NCCL_SUBSYS}(,{_NCCL_SUBSYS}){{0,16}}"),
    # UCX and Gloo: the same choice of network, for the transfer engines and torch.
    "UCX_NET_DEVICES": Rule("adapters UCX uses, with optional port", rf"(all|{_PORTED_DEVICES})"),
    "UCX_TLS": Rule("UCX transports to use or (with ^) avoid", rf"\^?{_UCX_TL}(,{_UCX_TL}){{0,15}}"),
    "GLOO_SOCKET_IFNAME": Rule("network interface torch's Gloo uses", _DEVICES),
    # vLLM.
    "VLLM_WSL2_ENABLE_PIN_MEMORY": Rule("allow pinned memory on WSL2", _SWITCH),
    # No DEBUG: vLLM's debug lines can carry request detail, and logs hold no personal data.
    "VLLM_LOGGING_LEVEL": Rule("vLLM log level", r"(INFO|WARNING|ERROR|CRITICAL)"),
    "VLLM_LOG_STATS_INTERVAL": Rule("seconds between vLLM's statistics lines", _DECIMAL),
    "VLLM_ENGINE_ITERATION_TIMEOUT_S": Rule("seconds one engine step may take", _WHOLE, 1, 86400),
    "VLLM_ALLOW_LONG_MAX_MODEL_LEN": Rule("allow a context longer than the model's own", _SWITCH),
    "VLLM_WORKER_MULTIPROC_METHOD": Rule("how vLLM starts worker processes", r"(fork|spawn)"),
    "VLLM_USE_DEEP_GEMM": Rule("switch DeepGEMM kernels on or off", _SWITCH),
    "VLLM_MLA_DISABLE": Rule("switch multi-head latent attention off", _SWITCH),
    # Ray.
    "RAY_memory_monitor_refresh_ms": Rule(
        "Ray memory monitor interval; 0 switches it off", _WHOLE, 0, 600000,
    ),
    "RAY_memory_usage_threshold": Rule(
        "memory share at which Ray stops workers", r"(0?\.[0-9]{1,3}|1(\.0{1,3})?)",
    ),
    "RAY_ROTATION_MAX_BYTES": Rule("size at which a Ray log file rotates", _WHOLE, 1048576, 1 << 34),
    "RAY_ROTATION_BACKUP_COUNT": Rule("rotated Ray log files kept", _WHOLE, 1, 100),
    "RAY_DEDUP_LOGS": Rule("fold repeated log lines from workers", _SWITCH),
    # PyTorch and OpenMP, then each accelerator stack's own switches. ROCm's
    # RCCL reads the NCCL_ names above.
    "PYTORCH_ALLOC_CONF": Rule(
        "PyTorch's accelerator memory allocator options", rf"{_ALLOC_ITEM}(,{_ALLOC_ITEM}){{0,3}}",
    ),
    "PYTORCH_CUDA_ALLOC_CONF": Rule(
        "the same, under its older CUDA name", rf"{_ALLOC_ITEM}(,{_ALLOC_ITEM}){{0,3}}",
    ),
    "OMP_NUM_THREADS": Rule("OpenMP threads per process", _WHOLE, 1, 4096),
    "CUDA_DEVICE_MAX_CONNECTIONS": Rule("hardware work queues per GPU (CUDA)", _WHOLE, 1, 32),
    "CUDA_MODULE_LOADING": Rule("when CUDA loads kernels", r"(LAZY|EAGER)"),
    "RCCL_MSCCL_ENABLE": Rule("switch RCCL's MSCCL algorithms on or off (ROCm)", _SWITCH),
    "HSA_ENABLE_SDMA": Rule("switch ROCm's DMA engines for copies on or off", _SWITCH),
    "HSA_OVERRIDE_GFX_VERSION": Rule(
        "the GPU architecture ROCm assumes", r"[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{1,2}",
    ),
    "ZE_FLAT_DEVICE_HIERARCHY": Rule(
        "how Level Zero presents a multi-tile GPU", r"(FLAT|COMPOSITE|COMBINED)",
    ),
    "ZE_ENABLE_TRACING_LAYER": Rule("switch Level Zero's own tracing layer on or off", _SWITCH),
    "SYCL_CACHE_PERSISTENT": Rule("keep compiled SYCL kernels in the default place", _SWITCH),
}

#: Names only the server sets: from a machine's network binding, the runtime's
#: certified tuning, or Ray's usage reports, which stay off. The agent accepts
#: them; a cluster or deployment may not set them.
SERVER_SET: dict[str, Rule] = {
    "VLLM_HOST_IP": Rule(
        "the machine's own address for vLLM, from its network binding",
        r"([0-9]{1,3}(\.[0-9]{1,3}){3}|[0-9A-Fa-f:]{2,39})",
    ),
    "RAY_USAGE_STATS_ENABLED": Rule("Ray's usage reports: off", r"0"),
    "RAY_USAGE_STATS_REPORT_URL": Rule("Ray's usage report address: none", r"off"),
}

#: What the agent lets through to Ray: both lists.
AGENT_ACCEPTS: dict[str, Rule] = {**SETTABLE, **SERVER_SET}


def refused(env: Mapping[object, object] | None, names: Mapping[str, Rule] = SETTABLE) -> list[str]:
    """The names in *env* that *names* does not list, or whose value it does not accept, sorted."""
    return sorted(
        str(key) for key, value in (env or {}).items()
        if str(key) not in names or not names[str(key)].accepts(value)
    )


def allowed(env: Mapping[object, object] | None, names: Mapping[str, Rule] = SETTABLE) -> dict[str, str]:
    """*env* without the names :func:`refused` lists."""
    drop = set(refused(env, names))
    return {str(key): str(value) for key, value in (env or {}).items() if str(key) not in drop}
