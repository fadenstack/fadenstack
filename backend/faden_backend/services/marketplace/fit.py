"""Will a model run on a cluster, and how -- asked before anything is downloaded.

The estimate is the one vLLM itself has to satisfy at start-up: on every
accelerator of a copy,

    weights / TP  +  KV cache for the context / TP  +  runtime overhead
        <=  gpu_memory_utilization x the accelerator's memory

where TP is the tensor-parallel size (how many accelerators one copy spans).
The smallest TP that satisfies it is the plan; a TP larger than the cluster has
accelerators means the model is too large for it.

It is an estimate, and says so: the overhead is a flat allowance for the CUDA
context, activations and graphs, and the KV cache is computed for full
attention (sliding-window models need less); a latent-attention model's
compressed cache is counted as it is, whole on every accelerator of a copy. It
errs on the side of "needs more", never on "fits".

Two numbers are kept apart on purpose:

* **fits** -- the cluster's accelerators are big enough, when they are free;
* **fits now** -- enough of them are free at this moment. A GPU already
  holding another model is capacity the operator has, but not today.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Any

GIB = 1024**3

#: Per-accelerator allowance for what is not weights or KV cache: the CUDA
#: context, activation buffers and captured graphs. vLLM's own profiling run
#: measures this; a flat allowance keeps the estimate on the safe side.
OVERHEAD_BYTES = int(1.5 * GIB)

#: The most of an accelerator's memory a single engine is planned to use.
#: Above this, drivers and anything else on the card have nowhere to go.
MAX_UTILIZATION = 0.90

#: The least worth suggesting: below this the KV cache is too small to serve
#: more than a request or two.
MIN_UTILIZATION = 0.10

#: The context the fit is judged at when the operator has not chosen one: long
#: enough for real conversations, short enough that every model is judged on
#: its weights rather than on a 128K window nobody asked for.
DEFAULT_CONTEXT = 8192

#: Tensor-parallel sizes vLLM supports well.
TP_SIZES = (1, 2, 4, 8, 16)

#: Parallel sequences a hybrid model (Mamba or linear-attention layers) is
#: planned for. vLLM keeps a recurrent-state block per sequence and will not
#: start when it may run more than its memory holds -- its default is 256, and
#: Qwen3.8-27B on a 35 % share of a GB10 had room for 148. Suggested as
#: ``max_num_seqs``, and the state of that many counted in what a copy needs.
RECURRENT_SEQUENCES = 32


@dataclass
class Gpu:
    name: str
    total_bytes: int
    #: Free right now, as the machine last reported; ``None`` when not reported.
    free_bytes: int | None = None


@dataclass
class Machine:
    node_id: str
    name: str
    gpus: list[Gpu] = field(default_factory=list)


@dataclass
class ClusterHardware:
    environment_id: str
    name: str
    status: str
    machines: list[Machine] = field(default_factory=list)
    #: vLLM version the cluster's runtime carries, when known.
    vllm_version: str | None = None
    #: What the runtime can load (``compat.RuntimeSupport``); not sent to the console.
    runtime: Any = field(default=None, repr=False)
    #: A Mac: ``{"working_set_bytes", "unified_bytes", "estimated"}`` from the node's ``metal``
    #: capability. Its memory is one pool, so it is planned by :func:`plan_metal`, not per GPU.
    metal: dict[str, Any] | None = None
    #: The room the server's machine has left where a new model lands on it
    #: (``drivers.ray.machine_caps.room_beside_server``), else None.
    beside_server: dict[str, Any] | None = None

    @property
    def gpus(self) -> list[Gpu]:
        return [gpu for machine in self.machines for gpu in machine.gpus]

    @property
    def accelerator_name(self) -> str | None:
        gpus = self.gpus
        return gpus[0].name if gpus else None

    def to_dict(self) -> dict[str, Any]:
        gpus = self.gpus
        data = asdict(self)
        data.pop("runtime", None)
        data["gpu_count"] = len(gpus)
        data["gpu_bytes"] = min((g.total_bytes for g in gpus), default=None)
        data["accelerator"] = self.accelerator_name
        return data


@dataclass
class ModelNeeds:
    """What serving a model takes, independent of where."""

    weights_bytes: int | None
    kv_bytes_per_token: int | None
    max_context: int | None
    attention_heads: int | None = None
    kv_heads: int | None = None
    #: A picture model runs on one device (or a share of one): no tensor parallelism.
    single_device: bool = False
    #: A hybrid model: vLLM keeps a recurrent-state block per sequence.
    recurrent: bool = False
    #: That state, per sequence, in bytes (``None`` when the config does not say).
    state_bytes_per_sequence: int | None = None
    #: Latent attention (DeepSeek, Kimi): every accelerator of a copy holds the
    #: whole cache, so splitting the copy does not divide it.
    kv_replicated: bool = False


@dataclass
class Fit:
    """How a model runs on one cluster, or why it does not."""

    #: ``fits`` / ``too_large`` / ``unknown`` / ``no_accelerators``
    status: str
    #: Accelerators one copy spans (tensor parallel), or a fraction of one.
    gpus_per_copy: float | None = None
    tensor_parallel: int | None = None
    #: Copies the cluster holds when its accelerators are free.
    copies: int = 0
    #: Copies it holds with what is free right now.
    copies_now: int = 0
    context: int | None = None
    #: The longest context a copy holds at the planned size (capped at the model's own).
    max_context: int | None = None
    needed_bytes_per_gpu: int | None = None
    gpu_bytes: int | None = None
    weights_bytes: int | None = None
    kv_bytes_per_token: int | None = None
    suggested_gpu_memory_utilization: float | None = None
    #: A copy of a small model can share an accelerator with others.
    shareable: bool = False
    #: For a hybrid model, the parallel sequences the plan holds the state of (vLLM's ``max_num_seqs``).
    max_num_seqs: int | None = None
    #: Machine-readable reasons, for the interface to put into words.
    notes: list[str] = field(default_factory=list)
    #: A Mac (see :func:`plan_metal`): the numbers behind the share, for the console to show.
    metal: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _round_up(value: float, step: float = 0.05) -> float:
    return round(math.ceil(value / step - 1e-9) * step, 2)


def per_gpu_bytes(needs: ModelNeeds, *, tp: int, context: int, kv_bytes_per_token: int | None,
                  sequences: int = 0) -> int:
    """Memory one accelerator of a TP-way copy needs at *context* tokens, with *sequences* recurrent states."""
    weights = needs.weights_bytes or 0
    kv = (kv_bytes_per_token or 0) * context
    state = (needs.state_bytes_per_sequence or 0) * sequences
    kv_share = kv if needs.kv_replicated else kv / tp
    return math.ceil(weights / tp + kv_share + state / tp) + OVERHEAD_BYTES


def kv_dtype_bytes_for(dtype: Any) -> int:
    """Bytes per KV element when the engine runs at *dtype* (float32 doubles the cache; the rest are 16-bit)."""
    return 4 if str(dtype or "").lower() in {"float32", "float", "fp32"} else 2


def plan(needs: ModelNeeds, hardware: ClusterHardware, *, context: int | None = None,
         kv_dtype_bytes: int = 2, allow_sharing: bool = True, sequences: int | None = None) -> Fit:
    """The smallest shape that runs *needs* on *hardware*, or why none does."""
    if hardware.metal:
        return plan_metal(needs, hardware.metal, context=context, kv_dtype_bytes=kv_dtype_bytes,
                          sequences=sequences)
    gpus = hardware.gpus
    if not gpus:
        return Fit(status="no_accelerators", notes=["no_accelerators"])
    if not needs.weights_bytes:
        return Fit(status="unknown", notes=["size_unknown"])

    notes: list[str] = []
    kv_per_token = needs.kv_bytes_per_token
    if kv_per_token is not None and kv_dtype_bytes != 2:
        kv_per_token = kv_per_token * kv_dtype_bytes // 2
    if kv_per_token is None and not needs.single_device:
        # No architecture to size the cache from: allow a fifth of the weights
        # for it, as a flat margin, and say the context figure is a guess. A
        # picture model has no context cache; the fifth is its working memory.
        notes.append("kv_estimated")
    ctx = context or min(needs.max_context or DEFAULT_CONTEXT, DEFAULT_CONTEXT)
    if needs.max_context and ctx > needs.max_context:
        notes.append("context_over_model_max")

    gpu_bytes = min(g.total_bytes for g in gpus)
    budget = MAX_UTILIZATION * gpu_bytes
    # vLLM needs a state block for every sequence it may run before it starts at all.
    sequences = RECURRENT_SEQUENCES if needs.recurrent else 0
    state_bytes = (needs.state_bytes_per_sequence or 0) * sequences

    def need(tp: int) -> int:
        if kv_per_token is None:
            return math.ceil((needs.weights_bytes * 1.2 + state_bytes) / tp) + OVERHEAD_BYTES
        return per_gpu_bytes(needs, tp=tp, context=ctx, kv_bytes_per_token=kv_per_token, sequences=sequences)

    chosen: int | None = None
    for tp in TP_SIZES:
        if tp > len(gpus) or (needs.single_device and tp > 1):
            break
        if needs.attention_heads and needs.attention_heads % tp:
            continue  # vLLM splits attention heads evenly across the copy
        if need(tp) <= budget:
            chosen = tp
            break
    if chosen is None:
        biggest = 1 if needs.single_device else max((tp for tp in TP_SIZES if tp <= len(gpus)), default=1)
        return Fit(
            status="too_large",
            needed_bytes_per_gpu=need(biggest),
            gpu_bytes=gpu_bytes,
            weights_bytes=needs.weights_bytes,
            kv_bytes_per_token=kv_per_token,
            context=ctx,
            notes=[*notes, "too_large"],
        )

    needed = need(chosen)
    # Room for more than one conversation: the KV cache for the context plus
    # eight 4K conversations, whichever is larger, within the planned ceiling.
    headroom_tokens = max(ctx, 8 * 4096)
    if kv_per_token is not None:
        wanted = per_gpu_bytes(
            needs, tp=chosen, context=headroom_tokens, kv_bytes_per_token=kv_per_token, sequences=sequences,
        )
    else:
        wanted = needed
    utilization = min(MAX_UTILIZATION, max(MIN_UTILIZATION, _round_up(wanted * 1.1 / gpu_bytes)))
    utilization = max(utilization, _round_up(needed / gpu_bytes))
    utilization = min(utilization, MAX_UTILIZATION)

    shareable = allow_sharing and chosen == 1 and utilization <= 0.5
    gpus_per_copy: float = utilization if shareable else float(chosen)
    if shareable:
        copies = sum(int(1 // utilization) for _ in gpus)
        copies_now = sum(
            int((g.free_bytes if g.free_bytes is not None else g.total_bytes) / gpu_bytes // utilization)
            for g in gpus
        )
    else:
        copies = len(gpus) // chosen
        # vLLM refuses to start unless the memory it is told to use is free.
        free_gpus = [g for g in gpus if g.free_bytes is None or g.free_bytes >= utilization * g.total_bytes]
        copies_now = len(free_gpus) // chosen
    if copies_now < 1:
        notes.append("busy_now")

    max_context = None
    if kv_per_token:
        room = MAX_UTILIZATION * gpu_bytes * chosen - needs.weights_bytes - OVERHEAD_BYTES * chosen - state_bytes
        # A latent cache is held whole on each of the copy's accelerators.
        max_context = max(0, int(room // (kv_per_token * (chosen if needs.kv_replicated else 1))))
        if needs.max_context:
            max_context = min(max_context, needs.max_context)

    return Fit(
        status="fits",
        gpus_per_copy=round(gpus_per_copy, 2),
        tensor_parallel=chosen,
        copies=copies,
        copies_now=copies_now,
        context=ctx,
        max_context=max_context,
        needed_bytes_per_gpu=needed,
        gpu_bytes=gpu_bytes,
        weights_bytes=needs.weights_bytes,
        kv_bytes_per_token=kv_per_token,
        suggested_gpu_memory_utilization=utilization,
        shareable=shareable,
        max_num_seqs=sequences or None,
        notes=notes,
    )


def quick_needs(weights: int | None, *, single_device: bool = False) -> ModelNeeds:
    """Needs from the weights alone, for a list where no config has been read."""
    return ModelNeeds(
        weights_bytes=weights, kv_bytes_per_token=None, max_context=None, single_device=single_device,
    )


# ---------------------------------------------------------------------------
# Apple silicon: one pool of unified memory, the Metal working set R.
# ---------------------------------------------------------------------------

#: Version of the constants below; bump it when measured margins change.
METAL_PROFILE = "metal-v1"

#: Most of R one engine is told to use (``--gpu-memory-utilization`` is a fraction of R).
METAL_MAX_UTILIZATION = 0.95

#: Parallel sequences planned for, tried in this order until the cache fits.
METAL_SEQUENCES = (8, 4, 2, 1)
#: The same on a Mac that also runs the server. macOS takes an idle engine's memory back, and the first answer after a
#: pause waits until it is returned: measured on a 64 GB M5 Pro (Qwen3-0.6B, 32k context), 60 s idle, 1.0-1.3 s with
#: room for eight, 0.3 s for four, at three fifths of the memory in use. Eight chats at once then share four places.
METAL_SEQUENCES_WITH_SERVER = (4, 2, 1)

#: The context the plan starts from and the least it will shrink to.
METAL_DEFAULT_CONTEXT = 32768
METAL_MIN_CONTEXT = 4096

#: Slack inside R kept for foreign GPU use and MLX buffers, by RAM band (the ~19 % outside R
#: already holds the OS, the agent, the proxy and the engine's Python process).
METAL_RESERVE_BYTES = {36: 3 * GIB, 64: 4 * GIB, 128: 6 * GIB}
#: The least unified memory worth planning on.
METAL_MIN_UNIFIED_BYTES = 24 * GIB


def metal_reserve_bytes(unified_bytes: int) -> int:
    """The slack kept inside R for a Mac with *unified_bytes* of memory."""
    if unified_bytes < 48 * GIB:
        return METAL_RESERVE_BYTES[36]
    if unified_bytes < 96 * GIB:
        return METAL_RESERVE_BYTES[64]
    return METAL_RESERVE_BYTES[128]


def metal_ceiling_share(working_set: int, unified_bytes: int, model_budget_bytes: int | None = None) -> float:
    """The most of R an engine may be given, as a fraction of R: ``min(0.95, 1 - reserve / R)``.

    A Mac that also runs the server leaves a model less (*model_budget_bytes*),
    and then the share is at most ``budget / R``.

    Floored to four decimals, the precision the share is sent with, so a plan
    that uses it never takes more than the ceiling and so never eats the
    reserve. Plan and admission both ask this one function.
    """
    if working_set <= 0:
        return 0.0
    unified = unified_bytes or int(working_set / 0.81)
    share = min(METAL_MAX_UTILIZATION, 1 - metal_reserve_bytes(unified) / working_set)
    if model_budget_bytes is not None:
        share = min(share, model_budget_bytes / working_set)
    return math.floor(max(share, 0.0) * 10_000 + 1e-9) / 10_000


def metal_ceiling(working_set: int, unified_bytes: int, model_budget_bytes: int | None = None) -> int:
    """The most of R an engine may be given, in bytes (``metal_ceiling_share x R``)."""
    return int(metal_ceiling_share(working_set, unified_bytes, model_budget_bytes) * working_set)


def plan_metal(needs: ModelNeeds, metal: dict[str, Any], *, context: int | None = None,
               kv_dtype_bytes: int = 2, sequences: int | None = None) -> Fit:
    """How *needs* runs on one Mac, or why it does not (one copy, one machine).

    *metal* is ``{working_set_bytes, unified_bytes, estimated}``, plus
    ``model_budget_bytes`` on a Mac that also runs the server. The memory
    share vLLM-Metal is given covers weights, KV cache and workspace, so the
    budget is what the model needs plus a tenth, within the ceiling.
    """
    working_set = int(metal.get("working_set_bytes") or 0)
    unified = int(metal.get("unified_bytes") or 0) or int(working_set / 0.81)
    estimated = bool(metal.get("estimated"))
    if not working_set:
        return Fit(status="no_accelerators", notes=["no_accelerators"])
    if unified < METAL_MIN_UNIFIED_BYTES:
        return Fit(status="too_large", gpu_bytes=working_set, notes=["too_little_memory"],
                   metal={"working_set_bytes": working_set, "estimated": estimated, "profile": METAL_PROFILE,
                          "min_unified_bytes": METAL_MIN_UNIFIED_BYTES})
    if not needs.weights_bytes:
        return Fit(status="unknown", notes=["size_unknown"])

    notes: list[str] = []
    kv_per_token = needs.kv_bytes_per_token
    if kv_per_token is not None and kv_dtype_bytes != 2:
        kv_per_token = kv_per_token * kv_dtype_bytes // 2
    if kv_per_token is None:
        notes.append("kv_estimated")
    reserve = metal_reserve_bytes(unified)
    model_budget = metal.get("model_budget_bytes")
    ceiling_share = metal_ceiling_share(working_set, unified, model_budget)
    ceiling = metal_ceiling(working_set, unified, model_budget)
    weights = int(needs.weights_bytes)
    wanted_ctx = context or min(needs.max_context or METAL_DEFAULT_CONTEXT, METAL_DEFAULT_CONTEXT)
    if needs.max_context and wanted_ctx > needs.max_context:
        # A start with more context than the model has fails; plan for what it can do.
        wanted_ctx = needs.max_context
        notes.append("context_over_model_max")
    shared = METAL_SEQUENCES if model_budget is None else METAL_SEQUENCES_WITH_SERVER
    seq_options = (RECURRENT_SEQUENCES,) if needs.recurrent else shared
    if sequences and not needs.recurrent:
        seq_options = (int(sequences),)

    def need(ctx: int, seqs: int) -> int:
        state = (needs.state_bytes_per_sequence or 0) * (seqs if needs.recurrent else 0)
        if kv_per_token is None:
            return math.ceil(weights * 1.2 + state) + OVERHEAD_BYTES
        return weights + state + OVERHEAD_BYTES + kv_per_token * ctx * (seqs if not needs.recurrent else 1)

    def minimum(ctx: int, seqs: int) -> int:
        # vLLM starts when one full-length sequence's cache fits.
        state = (needs.state_bytes_per_sequence or 0) * (seqs if needs.recurrent else 0)
        if kv_per_token is None:
            return need(ctx, seqs)
        return weights + state + OVERHEAD_BYTES + kv_per_token * ctx

    chosen: tuple[int, int] | None = None
    ctx = wanted_ctx
    while chosen is None:
        for seqs in seq_options:
            if need(ctx, seqs) <= ceiling:
                chosen = (ctx, seqs)
                break
        if chosen is not None:
            break
        if ctx <= METAL_MIN_CONTEXT:
            break
        ctx = max(METAL_MIN_CONTEXT, ctx // 2)
    if chosen is None:
        # Not even the smallest shape: the minimum start condition at the floor decides what to say.
        floor_ctx = min(wanted_ctx, METAL_MIN_CONTEXT)
        seqs = seq_options[-1]
        if minimum(floor_ctx, seqs) <= ceiling:
            chosen = (floor_ctx, seqs)
    if ceiling_share < MIN_UTILIZATION:
        chosen = None  # the least share worth giving would be more than the ceiling
    metal_info = {
        "working_set_bytes": working_set, "unified_bytes": unified, "estimated": estimated,
        "reserve_bytes": reserve, "ceiling_bytes": ceiling, "profile": METAL_PROFILE,
    }
    if chosen is None:
        return Fit(
            status="too_large", needed_bytes_per_gpu=minimum(min(wanted_ctx, METAL_MIN_CONTEXT), seq_options[-1]),
            gpu_bytes=ceiling, weights_bytes=weights, kv_bytes_per_token=kv_per_token,
            context=wanted_ctx, notes=[*notes, "too_large"], metal=metal_info,
        )

    ctx, seqs = chosen
    needed = need(ctx, seqs)
    budget = min(ceiling, math.ceil(needed * 1.1))
    # Rounded up to four decimals but never past the ceiling (itself a multiple of 0.0001),
    # so the share is admitted and the reserve stays whole.
    utilization = min(math.ceil(budget / working_set * 10_000 - 1e-9) / 10_000, ceiling_share)
    utilization = max(utilization, MIN_UTILIZATION)
    max_context = None
    if kv_per_token:
        room = ceiling - weights - OVERHEAD_BYTES
        max_context = max(0, int(room // kv_per_token))
        if needs.max_context:
            max_context = min(max_context, needs.max_context)
    if ctx < wanted_ctx:
        notes.append("context_reduced")
    if seqs < seq_options[0]:
        notes.append("sequences_reduced")
    metal_info.update({"budget_bytes": budget, "kv_bytes": max(0, needed - weights - OVERHEAD_BYTES)})
    return Fit(
        status="fits", gpus_per_copy=1.0, tensor_parallel=1, copies=1, copies_now=1, context=ctx,
        max_context=max_context, needed_bytes_per_gpu=needed, gpu_bytes=working_set, weights_bytes=weights,
        kv_bytes_per_token=kv_per_token, suggested_gpu_memory_utilization=utilization, shareable=False,
        max_num_seqs=seqs, notes=notes, metal=metal_info,
    )
