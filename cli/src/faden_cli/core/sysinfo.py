"""System resource detection and scalability tuning calculator.

Uses ``psutil`` to detect host hardware (CPU cores, RAM) and derives
optimal worker counts, DB pool sizes, and message-queue pool sizes
for all Fadenstack services.

The control plane is sized to use only a fraction of the host
(``DEFAULT_RESOURCE_PCT``, default 25 %) so that the majority of
CPU and RAM remain available for inference engines (vLLM, etc.)
and other workloads.
"""

from __future__ import annotations

import math
import os
import platform
import shutil
import subprocess
from dataclasses import dataclass, field

import psutil

# ── Resource budget ───────────────────────────────────────────────
# Percentage of total host resources reserved for the Fadenstack
# control plane.  The remainder is left for inference / ML workloads.
DEFAULT_RESOURCE_PCT: float = 0.25

# ── Service classification ────────────────────────────────────────
# Heavy services handle high-volume request traffic or CPU-bound work.
# Light services are low-traffic or background-only.

HEAVY_SERVICES = ("backend", "gateway", "pii")
LIGHT_SERVICES: tuple[str, ...] = ()
ALL_SERVICES = HEAVY_SERVICES + LIGHT_SERVICES

# Services whose PostgreSQL pool the CLI sizes. PII has pool settings but
# opens no connection: its database layer is unused.
DB_SERVICES = ("backend", "gateway")

# Services that use a RabbitMQ connection pool.
RABBIT_SERVICES = ("backend", "gateway")

# ── Pools: per worker process, whatever the number of workers ─────
# Each worker process keeps its own pools. They were sized by the worker
# count too -- 3 connections per worker, as many again on demand -- so what a
# service could open grew with the square of its workers: 24 at 8 cores, 96 at
# 16, 384 at 32, per service, past any Postgres.
DB_POOL_PER_WORKER = 5
DB_OVERFLOW_PER_WORKER = {"dev": 10, "prod": 5}
RABBIT_POOL_PER_WORKER = 2
RABBIT_CHANNELS_PER_WORKER = 10

# ── Postgres connections ──────────────────────────────────────────
#: Processes of the backend worker container (taskiq's default), each with
#: the backend's pool.
BACKEND_TASK_WORKERS = 2
#: Services with pools the CLI does not size: 1 worker x (5 + 10).
UNTUNED_CONNECTIONS = {"mcp": 15, "skills": 15, "provenance": 15}
#: Langfuse's web and worker, migrations, backups, psql.
CONNECTION_HEADROOM = 100
#: The shared compose file's default; tuning never goes below it.
MIN_MAX_CONNECTIONS = 250

# ── Memory: what each part takes (docker stats, release VM, 2026-09-28) ──
# Sized by CPU alone, a 7 GB server got two of everything: a model download
# took the task worker to 2.3 GB, swap filled, the kernel killed the worker,
# the web backend's supervisor replaced a child that had stopped answering,
# and at last the VM stopped answering at all. So the workers are cut to
# what the memory holds. Measured after start-up with every module on; PII
# loads its language models in each web worker and in its task worker.
#: The operating system and Docker, and some page cache to breathe: 1 GB plus 5 %.
OS_RESERVE_MB = 1024
OS_RESERVE_PCT = 0.05
#: The services that run once whatever the sizing: the gateway's task worker
#: ~440, ClickHouse ~290, Postgres ~250, Alloy ~210, the web app ~190,
#: Grafana ~180, the console ~150, Loki, RabbitMQ (capped at 512), MinIO,
#: Prometheus, Redis, nginx.
FIXED_MB = 2100
#: One worker process of each service ``faden tune`` sizes.
PER_WORKER_MB = {"backend": 200, "gateway": 290, "pii": 1024}
#: PII with a local model (GLiNER, GLiNER2) in place of the built-in English detector, while it loads and works.
LOCAL_PII_MB = 3072
#: The optional modules' own processes. Core PII has one HTTP owner and no task worker. Provenance keeps the
#: picture watermark's model loaded in three worker processes (two mark, one checks), whether or not a picture
#: ever comes: 1300 MB after its start, 1520 at its peak, 1610 after two days (docker stats, 2026-12-25).
MODULE_MB = {"mcp": 110, "skills": 90, "pii": 0, "provenance": 1500}
#: One process of the backend's task worker (taskiq), before any download.
TASK_WORKER_MB = 160
#: The share of a host's memory kept for the models it runs, when its GPU has no memory of its own and the host
#: is a machine of its own server too (one NVIDIA DGX Spark running everything). vLLM asks for its share of all
#: of the memory (the compiler's default for one model alone is 0.80); with 0.70 for models, the stack, the
#: operating system and the page cache keep about a quarter. ``faden tune --model-reserve-pct`` changes it.
UNIFIED_MODEL_RESERVE_PCT = 0.70
#: More than this would leave the stack too little to start.
MAX_MODEL_RESERVE_PCT = 0.90
# ── One Mac: the server in Docker Desktop, the models outside it ──
#: The share of a Mac's memory macOS lets the GPU wire (its working set), in percent.
METAL_WORKING_SET_PCT = 81
#: Slack left in the working set, by RAM band. The same figures and function as the backend's
#: (services/marketplace/fit.py), which the CLI cannot import; a test compares the two.
GIB = 1024**3
METAL_RESERVE_BYTES = {36: 3 * GIB, 64: 4 * GIB, 128: 6 * GIB}
#: How long ``docker info`` may take: a Docker Desktop that hangs must not hang a deploy.
DOCKER_INFO_TIMEOUT_SEC = 5
#: A model download holds up to one xet range (64 MB) per range it fetches at once.
XET_RANGE_MB = 64
#: Ranges fetched at once: fewer on a small server, never so few a download crawls.
MIN_DOWNLOAD_RANGES, MAX_DOWNLOAD_RANGES = 4, 32


# ── System snapshot ───────────────────────────────────────────────


@dataclass(frozen=True)
class SystemInfo:
    """Point-in-time snapshot of host hardware resources."""

    physical_cores: int
    logical_cores: int
    total_ram_bytes: int
    #: On a Mac, what Docker Desktop's VM has, which is all the containers get. None elsewhere, or unknown.
    docker_ram_bytes: int | None = None
    docker_cpus: int | None = None
    #: A Mac with Apple Silicon, where models run outside Docker in the same memory.
    apple_silicon: bool = False
    #: Any Mac, Intel ones too: the containers get only what Docker Desktop's VM has.
    mac: bool = False

    @property
    def total_ram_gb(self) -> float:
        return round(self.total_ram_bytes / (1024**3), 1)


def metal_reserve_bytes(unified_bytes: int) -> int:
    """The slack kept inside the working set of a Mac with *unified_bytes* of memory."""
    if unified_bytes < 48 * GIB:
        return METAL_RESERVE_BYTES[36]
    if unified_bytes < 96 * GIB:
        return METAL_RESERVE_BYTES[64]
    return METAL_RESERVE_BYTES[128]


def apple_silicon() -> bool:
    """Whether this is a Mac with Apple Silicon, also when asked by an x86_64 Python running under Rosetta."""
    if platform.system() != "Darwin":
        return False
    if platform.machine() == "arm64":
        return True
    try:
        answer = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "sysctl.proc_translated"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return answer.stdout.strip() == "1"


def docker_desktop_resources() -> tuple[int, int] | None:
    """On a Mac, the memory in bytes and the CPUs of Docker's VM, from ``docker info``.

    None on other hosts, and when Docker is missing, fails, takes too long or answers something else: sizing
    then counts the whole host.
    """
    docker = shutil.which("docker") if platform.system() == "Darwin" else None
    if not docker:
        return None
    try:
        answer = subprocess.run(  # noqa: S603
            [docker, "info", "--format", "{{.MemTotal}} {{.NCPU}}"],
            capture_output=True, text=True, timeout=DOCKER_INFO_TIMEOUT_SEC, check=False,
        )
        memory, cpus = (int(word) for word in answer.stdout.split())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    # A daemon that is off can still exit 0, with nothing but zeros.
    if answer.returncode != 0 or memory <= 0 or cpus <= 0:
        return None
    return memory, cpus


def detect_system() -> SystemInfo:
    """Return a :class:`SystemInfo` snapshot of the current host."""
    docker_ram, docker_cpus = docker_desktop_resources() or (None, None)
    return SystemInfo(
        physical_cores=psutil.cpu_count(logical=False) or os.cpu_count() or 1,
        logical_cores=psutil.cpu_count(logical=True) or os.cpu_count() or 1,
        total_ram_bytes=psutil.virtual_memory().total,
        docker_ram_bytes=docker_ram,
        docker_cpus=docker_cpus,
        apple_silicon=apple_silicon(),
        mac=platform.system() == "Darwin",
    )


def effective_threads() -> int:
    """Logical CPUs usable by this process, constrained by affinity and quota."""
    from pathlib import Path

    available = psutil.cpu_count(logical=True) or os.cpu_count() or 1
    try:
        available = min(available, len(psutil.Process().cpu_affinity()))
    except (AttributeError, NotImplementedError, OSError, psutil.Error):
        pass
    for quota_path, period_path in (
        (Path("/sys/fs/cgroup/cpu.max"), None),
        (Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"), Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")),
    ):
        try:
            if period_path is None:
                quota, period = quota_path.read_text().split()
            else:
                quota, period = quota_path.read_text(), period_path.read_text()
            if quota.strip() != "max" and int(quota) > 0:
                available = min(available, max(1, int(quota) // int(period)))
        except (OSError, ValueError, ZeroDivisionError):
            continue
    return max(1, available)


def pii_threads(available: int, *, gpu: bool = False) -> int:
    """The PII model's threads: on a GPU a quarter of the CPU threads (at most 2: the GPU does the work); on a CPU
    half of them (at most 8), as the CPU check's time is the model's inference (measured 19 Nov 2026 on an 8-thread
    server: 10,000 characters in 6.5 s with 2 threads, 4.4 s with 4, 4.3 s with 8; a second session gained nothing)."""
    return min(2, max(1, available // 4)) if gpu else min(8, max(1, available // 2))


# ── Tune profile ─────────────────────────────────────────────────


@dataclass
class TuneProfile:
    """Computed scalability parameters for all services."""

    profile: str  # "dev" or "prod"
    system: SystemInfo
    resource_pct: float = DEFAULT_RESOURCE_PCT

    # Per-service worker counts (service name → count).
    workers: dict[str, int] = field(default_factory=dict)

    # DB pool sizes (service name → pool_size).
    db_pool_size: dict[str, int] = field(default_factory=dict)
    db_max_overflow: dict[str, int] = field(default_factory=dict)

    # RabbitMQ pool sizes (service name → pool_size).
    rabbit_pool_size: dict[str, int] = field(default_factory=dict)
    rabbit_channel_pool_size: dict[str, int] = field(default_factory=dict)

    #: Optional modules switched on ("pii", "mcp", "skills", "provenance"): they take memory.
    modules: frozenset[str] = frozenset()
    #: Conservative process RAM allowance; neural models have a separate GPU budget.
    pii_memory_mb: int = 1024
    #: Processes of the backend's task worker (taskiq ``--workers``).
    task_workers: int = BACKEND_TASK_WORKERS
    #: Ranges a model download fetches at once (``HF_XET_NUM_CONCURRENT_RANGE_GETS``).
    download_ranges: int = MAX_DOWNLOAD_RANGES
    #: Workers the CPU budget allowed, before the memory had its say.
    cpu_workers: int = 0
    #: The share of the host's memory kept for models running on this host (``UNIFIED_MODEL_RESERVE_PCT``).
    model_reserve_pct: float = 0.0

    # ── Prefix map ────────────────────────────────────────────
    _ENV_PREFIX: dict[str, str] = field(
        default_factory=lambda: {
            "backend": "FADEN_BACKEND_",
            "gateway": "FADEN_GATEWAY_",
            "pii": "FADEN_PII_",
        },
        repr=False,
    )

    @property
    def budget_cores(self) -> int:
        """Number of CPU cores allocated to the control plane."""
        return max(1, int(self.cores * self.resource_pct))

    @property
    def cores(self) -> int:
        """The cores the stack can run on: the host's, or fewer when Docker's VM has fewer."""
        return min(self.system.physical_cores, self.system.docker_cpus or self.system.physical_cores)

    def db_connections(self) -> dict[str, int]:
        """What each database client can open at its peak: workers x (kept + on demand)."""
        per_worker = {svc: self.db_pool_size[svc] + self.db_max_overflow[svc] for svc in DB_SERVICES}
        peaks = {svc: self.workers[svc] * per_worker[svc] for svc in DB_SERVICES}
        peaks["backend-worker"] = self.task_workers * per_worker["backend"]
        peaks.update(UNTUNED_CONNECTIONS)
        return peaks

    @property
    def memory_budget_mb(self) -> int:
        """The memory Fadenstack may take on this host: all of it but the OS reserve and the models' share."""
        total_mb = (self.system.docker_ram_bytes or self.system.total_ram_bytes) // (1024**2)
        return max(0, int(total_mb - OS_RESERVE_MB - total_mb * OS_RESERVE_PCT - total_mb * self.model_reserve_pct))

    @property
    def model_reserve_mb(self) -> int:
        """The memory kept for models running on this host."""
        return int(self.system.total_ram_bytes // (1024**2) * self.model_reserve_pct)

    @property
    def mac_model_memory_bytes(self) -> int | None:
        """On an Apple Silicon Mac, what models may take: the GPU's working set less Docker's VM and a slack.

        None on any other host, and while Docker's memory is unknown.
        """
        host = self.system
        if not host.apple_silicon or not host.docker_ram_bytes:
            return None
        working_set = host.total_ram_bytes * METAL_WORKING_SET_PCT // 100
        return max(0, working_set - host.docker_ram_bytes - metal_reserve_bytes(host.total_ram_bytes))

    def memory_mb(self) -> dict[str, int]:
        """What each part takes at its sizing, in MB: at rest, and a download under way."""
        parts = {"services that run once": FIXED_MB}
        for module in sorted(self.modules):
            parts[f"{module} module"] = MODULE_MB.get(module, 0)
        for svc in ALL_SERVICES:
            if svc == "pii" and "pii" not in self.modules:
                continue
            parts[f"{svc} x{self.workers[svc]}"] = self.workers[svc] * (self.pii_memory_mb if svc == "pii" else PER_WORKER_MB[svc])
        parts[f"task worker x{self.task_workers}"] = self.task_workers * TASK_WORKER_MB
        parts["a model download"] = self.download_ranges * XET_RANGE_MB
        return parts

    @property
    def memory_short_mb(self) -> int:
        """How much more memory the smallest sizing needs than this host has; 0 when it fits."""
        return max(0, sum(self.memory_mb().values()) - self.memory_budget_mb)

    def _fit_memory(self) -> None:
        """Cut the workers, then the task worker, then the download's ranges, to what the memory holds."""
        def rest(workers: int, task_workers: int) -> int:
            per_set = sum(
                PER_WORKER_MB[svc] for svc in ALL_SERVICES if svc != "pii"
            )
            modules = sum(MODULE_MB.get(m, 0) for m in self.modules)
            pii = self.pii_memory_mb if "pii" in self.modules else 0
            return FIXED_MB + modules + pii + workers * per_set + task_workers * TASK_WORKER_MB

        budget = self.memory_budget_mb
        smallest_download = MIN_DOWNLOAD_RANGES * XET_RANGE_MB
        workers = max(self.workers.values()) if self.workers else 1
        while workers > 1 and rest(workers, self.task_workers) + smallest_download > budget:
            workers -= 1
        if rest(workers, self.task_workers) + smallest_download > budget:
            self.task_workers = 1
        for svc in HEAVY_SERVICES:
            self.workers[svc] = min(self.workers[svc], workers)
        # A quarter of what is left may go to a download, in whole ranges.
        left = budget - rest(workers, self.task_workers)
        self.download_ranges = max(MIN_DOWNLOAD_RANGES, min(MAX_DOWNLOAD_RANGES, left // 4 // XET_RANGE_MB))

    @property
    def max_connections(self) -> int:
        """Postgres ``max_connections`` for them all, with headroom, in steps of 50."""
        needed = sum(self.db_connections().values()) + CONNECTION_HEADROOM
        return max(MIN_MAX_CONNECTIONS, math.ceil(needed / 50) * 50)

    def to_env_dict(self) -> dict[str, str]:
        """Flatten into a dict of ``FADEN_*`` env var → value."""
        env: dict[str, str] = {
            "POSTGRES_MAX_CONNECTIONS": str(self.max_connections),
            # What deploy and upgrade tune with again.
            "FADEN_TUNE_PROFILE": self.profile,
            "FADEN_TUNE_RESOURCE_PCT": str(self.resource_pct),
            "FADEN_TUNE_MODEL_RESERVE_PCT": str(self.model_reserve_pct),
            # Sized by the memory (see ``_fit_memory``).
            "FADEN_BACKEND_TASK_WORKERS": str(self.task_workers),
            "FADEN_BACKEND_DOWNLOAD_RANGES": str(self.download_ranges),
        }

        if self.mac_model_memory_bytes is not None:
            env["FADEN_BACKEND_MODEL_MEMORY_BYTES"] = str(self.mac_model_memory_bytes)

        for svc in ALL_SERVICES:
            pfx = self._ENV_PREFIX[svc]
            env[f"{pfx}WORKERS_COUNT"] = str(self.workers[svc])

        for svc in DB_SERVICES:
            pfx = self._ENV_PREFIX[svc]
            env[f"{pfx}DB_POOL_SIZE"] = str(self.db_pool_size[svc])
            env[f"{pfx}DB_MAX_OVERFLOW"] = str(self.db_max_overflow[svc])

        for svc in RABBIT_SERVICES:
            pfx = self._ENV_PREFIX[svc]
            env[f"{pfx}RABBIT_POOL_SIZE"] = str(self.rabbit_pool_size[svc])
            env[f"{pfx}RABBIT_CHANNEL_POOL_SIZE"] = str(
                self.rabbit_channel_pool_size[svc],
            )

        return env


# ── Calculator ────────────────────────────────────────────────────


def calculate_tune_profile(
    profile: str = "dev",
    system: SystemInfo | None = None,
    *,
    resource_pct: float = DEFAULT_RESOURCE_PCT,
    modules: frozenset[str] | set[str] = frozenset(),
    pii_backend: str = "presidio",
    model_reserve_pct: float = 0.0,
) -> TuneProfile:
    """Calculate optimal scalability parameters for *profile*.

    Parameters
    ----------
    profile
        ``"dev"`` for conservative local defaults, ``"prod"`` for
        production-grade sizing.
    system
        Pre-detected system info.  If ``None``, :func:`detect_system`
        is called automatically.
    resource_pct
        Fraction (0.0–1.0) of host CPU to allocate to the control
        plane.  Only affects the ``"prod"`` profile.  Defaults to
        :data:`DEFAULT_RESOURCE_PCT` (25 %).
    modules
        The optional modules switched on (``pii``, ``mcp``, ``skills``, ``provenance``):
        they take memory, and PII's workers are counted only with it on.
    model_reserve_pct
        The share of the host's memory kept for models that run on this host in the same
        memory (a GPU with no memory of its own); 0 counts all of it for the stack.

    The CPU sets the number of workers, and the memory then cuts it to what
    the host holds -- see ``TuneProfile._fit_memory``.
    """
    sys = system or detect_system()
    tp = TuneProfile(profile=profile, system=sys, resource_pct=resource_pct, modules=frozenset(modules),
                     pii_memory_mb=PER_WORKER_MB["pii"] if pii_backend == "presidio" else LOCAL_PII_MB,
                     model_reserve_pct=min(MAX_MODEL_RESERVE_PCT, max(0.0, model_reserve_pct)))

    # Workers: dev keeps things light (1-2); prod scales within the CPU
    # budget (resource_pct of the physical cores, e.g. 2 of 8 at 25 %).
    workers = min(tp.cores, 2) if profile == "dev" else tp.budget_cores
    for svc in HEAVY_SERVICES:
        tp.workers[svc] = 1 if svc == "pii" else max(1, workers)
    for svc in LIGHT_SERVICES:
        tp.workers[svc] = 1
    tp.cpu_workers = max(1, workers)
    tp._fit_memory()

    # Pools: the same per worker process, whatever the number of workers.
    for svc in DB_SERVICES:
        tp.db_pool_size[svc] = DB_POOL_PER_WORKER
        tp.db_max_overflow[svc] = DB_OVERFLOW_PER_WORKER.get(profile, DB_OVERFLOW_PER_WORKER["prod"])
    for svc in RABBIT_SERVICES:
        tp.rabbit_pool_size[svc] = RABBIT_POOL_PER_WORKER
        tp.rabbit_channel_pool_size[svc] = RABBIT_CHANNELS_PER_WORKER

    return tp
