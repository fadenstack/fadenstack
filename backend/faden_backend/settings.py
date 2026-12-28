import enum
import os
import sys
from pathlib import Path
from tempfile import gettempdir
from typing import Any

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict
from yarl import URL

#: Where compose mounts the keys that open content (its ``secrets:``); a service run outside a container has
#: none, and reads them from its environment as before. The environment wins where both have one.
_SECRETS_DIR = Path("/run/secrets")

_CPU_COUNT = os.cpu_count() or 1


def _default_workers() -> int:
    """How many uvicorn workers to run by default.

    One on Windows. There the workers share the supervisor's listening
    socket, and some connections are never accepted by any of them: they sit
    in the supervisor's queue, owned by a process that does not serve, until
    the client gives up. Measured on the dev workstation with four gateway
    workers: in every run of 10-15 bursts of 8 requests, some bursts lost 2-7
    requests outright (no response in 60 s); one worker lost none. An async
    service loses nothing by running one worker in dev, and Linux deployments,
    where sharing a socket works, keep the CPU-based default.
    """
    if sys.platform == "win32":
        return 1
    return min(_CPU_COUNT, 4)

TEMP_DIR = Path(gettempdir())

#: Default location for deployment-owned copies of the node agent.
#:
#: Named rather than inlined so the install endpoint can tell "an operator
#: chose this directory" from "nobody set one" -- only in the second case is
#: it free to prefer a source checkout's build output.
DEFAULT_AGENT_BINARY_DIR = "/srv/faden/agent-binaries"


def _default_model_store_root() -> str:
    """Default model store: the standard HuggingFace hub cache location.

    Mirrors ``huggingface_hub``'s own default (``%LOCALAPPDATA%\\huggingface``
    on Windows when available, ``~/.cache/huggingface`` elsewhere) so an
    unprivileged install owns its model store without a root-owned
    ``/srv`` path. Containerized deployments override this via
    ``FADEN_BACKEND_MODEL_STORE_ROOT`` in their compose env.
    """
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return str(Path(local) / "huggingface")
        return str(Path.home() / "AppData" / "Local" / "huggingface")
    return str(Path.home() / ".cache" / "huggingface")


class LogLevel(enum.StrEnum):
    """Possible log levels."""

    NOTSET = "NOTSET"
    DEBUG = "DEBUG"
    INFO = "INFO"
    WARNING = "WARNING"
    ERROR = "ERROR"
    FATAL = "FATAL"


class Settings(BaseSettings):
    """
    Application settings.

    These parameters can be configured
    with environment variables.
    """

    host: str = "127.0.0.1"
    port: int = 8000
    # quantity of workers for uvicorn
    workers_count: int = _default_workers()
    # Enable uvicorn reloading
    reload: bool = False

    # Current environment
    environment: str = "production"

    # Set to False when running behind HTTP (no TLS termination).
    cookie_secure: bool = True

    log_level: LogLevel = LogLevel.INFO
    users_secret: str = os.getenv("USERS_SECRET", "")
    # The token ``POST /api/bootstrap`` asks for before it creates the first
    # administrator (FADEN_BACKEND_BOOTSTRAP_TOKEN). ``faden deploy`` writes a
    # random one into the install's .env and sends it; without one bootstrap
    # is refused, so the first admin never goes to whoever asks first.
    bootstrap_token: str = ""

    # A server and its model on one computer. ``this_host_address`` is what a
    # container reaches the computer's own loopback by (compose sets it);
    # ``model_memory_bytes`` is what is left for a model beside the server
    # (``faden tune`` writes it on an Apple Silicon Mac, nowhere else).
    this_host_address: str = ""
    model_memory_bytes: int | None = None

    @field_validator("model_memory_bytes", mode="before")
    @classmethod
    def _empty_is_none(cls, value: Any) -> Any:
        """Compose passes a variable nobody set as an empty string."""
        return None if value == "" else value

    def __init__(self, **kwargs: Any) -> None:  # type: ignore[override]
        super().__init__(**kwargs)
        # Auto-generate a JWT secret when none is provided so that
        # token generation works out-of-the-box during development.
        if not self.users_secret:
            import secrets  # noqa: PLC0415

            object.__setattr__(self, "users_secret", secrets.token_urlsafe(32))
    # The share of this host's memory ``faden tune`` keeps for models
    # (FADEN_TUNE_MODEL_RESERVE_PCT in the install's .env, passed in by the
    # compose file), 0 when none: the cap of the cluster machine marked as the
    # server's host (``drivers/ray/machine_caps.py``).
    model_reserve_pct: float = 0.0
    # Variables for the database
    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_user: str = "faden_backend"
    db_pass: str = "faden_backend"  # noqa: S105
    db_base: str = "faden_backend"
    db_echo: bool = False
    # Per process, not per CPU. Every uvicorn worker of every service holds
    # its own pool, and all of them share one Postgres (max_connections 100
    # by default). Sized from the CPU count, one gateway worker on a
    # 64-thread host could open 384 connections and locked every other
    # service out (2026-09-25). 5 kept + 10 on demand is SQLAlchemy's default.
    db_pool_size: int = 5
    db_max_overflow: int = 10
    # PostgreSQL TLS
    # disable | prefer | require | verify-ca | verify-full
    db_ssl_mode: str = "disable"
    db_ssl_ca_bundle: str | None = None

    # Variables for RabbitMQ
    rabbit_host: str = "faden-rmq"
    rabbit_port: int = 5672
    rabbit_user: str = "guest"
    rabbit_pass: str = "guest"  # noqa: S105
    rabbit_vhost: str = "/"
    #: Tasks a worker process runs at once (RabbitMQ prefetch).
    taskiq_prefetch: int = 16
    # RabbitMQ TLS — when True, the URL scheme is upgraded to amqps://
    # at connection time. Configure CA bundle path for custom trust roots.
    rabbit_ssl: bool = False
    rabbit_ssl_ca_bundle: str | None = None

    # Redis: where the gateway publishes the steps of a request the console watches live
    # (gateway services/gateway/trace_live.py). No host: the live trace is not available.
    redis_host: str = ""
    redis_port: int = 6379
    redis_user: str | None = None
    redis_pass: str | None = None
    redis_base: int | None = None
    redis_ssl: bool = False
    redis_ssl_ca_bundle: str | None = None

    rabbit_pool_size: int = 2
    rabbit_channel_pool_size: int = 10

    # Where prometheus-client keeps its per-process metric files.
    #
    # Named per service, not the template's shared ``prom``. The API gateway
    # has the same setting and both defaulted to the same directory; since
    # each clears this directory on startup and prometheus-client counts
    # every ``.db`` file it finds there, sharing one meant each service
    # deleting the other's metrics.
    prometheus_dir: Path = TEMP_DIR / "prom-backend"

    # Sentry's configuration.
    sentry_dsn: str | None = None
    sentry_sample_rate: float = 1.0

    # Grpc endpoint for opentelemetry.
    # E.G. http://localhost:4317
    opentelemetry_endpoint: str | None = None
    # True: the export may go unencrypted to an address on another machine.
    # False (the default): only to this machine (loopback); elsewhere it is
    # encrypted. An https:// address is always encrypted (web/otlp.py).
    opentelemetry_insecure: bool = False

    # ── Edge TLS material ──────────────────────────────────────────────
    # Where the admin "TLS activate" endpoint writes the decrypted edge
    # certificate and key: the install's ./tls directory, which nginx
    # mounts read-only and serves HTTPS from whenever it holds both
    # (shared/nginx/select-config.sh, docker-compose.yaml).
    tls_edge_material_dir: str = "/etc/faden/tls"
    tls_edge_cert_basename: str = "edge.crt"
    tls_edge_key_basename: str = "edge.key"
    tls_edge_chain_basename: str = "edge-chain.pem"
    # The container that terminates TLS, restarted when material is
    # activated or removed so the switch needs no operator step.
    tls_edge_proxy_container: str = "faden-nginx"

    # ── Model traffic TLS (gateway <-> machines) ─────────────────────
    # The machine CA (services/machine_tls) issues each machine a
    # certificate for its model-TLS proxy and the gateway a client one;
    # models deployed on machines whose agent can run the proxy are
    # published as https:// and reached with mutual TLS. Off: models
    # are published as before, plain HTTP on the machines' network.
    machine_tls_enabled: bool = True

    # LLM Server settings
    # Defaults to the standard HuggingFace cache in the user's home so
    # unprivileged host-process deployments (e.g. ``faden dev up``) can
    # own the store; containerized deployments override it via
    # ``FADEN_BACKEND_MODEL_STORE_ROOT``.
    model_store_root: str = _default_model_store_root()

    # The Docker network a runtime on this server's Docker joins, so the
    # gateway, the backend and its worker reach its engine by name
    # (services/llm/runtime_network.py). Compose sets "faden-runtimes";
    # empty (faden dev, where they run on the host) keeps 127.0.0.1.
    runtime_network: str = ""

    # Where this deployment keeps its own copies of the node agent, served by
    # /api/install/binary/<platform>. A node with no internet downloads the
    # agent from here instead of the published release, with the same command
    # and the same digest check.
    #
    # Read through ``getattr`` before this existed, so it silently could not
    # be configured: an air-gapped site that put its binaries somewhere else
    # got the hardcoded path, found nothing, and was sent to GitHub.
    agent_binary_dir: str = DEFAULT_AGENT_BINARY_DIR

    # The update check (services/updates): once a day the release feed on
    # fadenstack.com is read -- a GET of a public file, nothing about this
    # install is sent -- and administrators are shown what is newer. Defaults
    # here; Settings > Updates (updates.*) overrides them.
    updates_check_enabled: bool = True
    updates_channel: str = "stable"
    #: Empty: release_feed.FEED_URL. An internal mirror for a site without internet.
    updates_feed_url: str = ""
    #: An HTTP(S) proxy for the feed only; empty: none (HTTPS_PROXY in the environment still applies).
    updates_proxy_url: str = ""
    #: Tell administrators about new apps and app releases (security notices for apps in use come regardless).
    updates_app_news: bool = True
    #: The apps (ids of the app list, comma-separated) offered to people on their Apps page; empty: none.
    updates_apps_offered: str = ""
    # What `faden deploy`/`upgrade` recorded in .env: the release the install
    # runs (VERSION) and how the CLI was installed, for the upgrade commands
    # the console shows. Empty for a source checkout.
    install_release: str = ""
    cli_installer: str = ""
    # What the About dialog names (GET /api/about). The edition is "core" unless Enterprise sets it; the links
    # back to fadenstack.com (tagged ?ref=, features/about-and-ref-links.md) stay on in core, and only Enterprise
    # switches them off.
    edition: str = "core"
    vendor_links: bool = True

    # Where runtime images are exported once for nodes to download. A file
    # has a length and can be resumed; a live ``docker save`` has neither.
    # Empty means a directory under the system temp dir. Each export is the
    # size of the image on the wire -- about 12GB for the DGX runtime -- so
    # point this at a disk with room.
    image_cache_dir: str = ""

    hf_token: str | None = None
    # Absolute path to a host-mounted HuggingFace cache directory.
    # When set (e.g. via the GPU compose overlay), auto_import_hf_cache
    # will scan this path for pre-downloaded models in addition to
    # the app-managed cache and the default HF cache.
    host_hf_cache_dir: str = ""
    default_vllm_image: str = "vllm/vllm-openai:latest"
    default_vllm_rocm_image: str = "vllm/vllm-openai-rocm:latest"
    # NGC image for NVIDIA ARM / unified-memory systems (Grace Hopper,
    # DGX Spark / GB10, Jetson).  Standard Docker Hub images are x86_64
    # only; this NGC build targets aarch64 + CUDA.
    # Pinned to a release tag to avoid driver-compatibility issues —
    # NGC "latest" may require a newer driver than what ships on the device.
    default_vllm_nvidia_arm_image: str = "nvcr.io/nvidia/vllm:26.03-py3"
    # Legacy image for GPUs with compute capability < 8.0 (Turing/Volta).
    # vLLM >= 0.7 uses the V1 engine which only supports FA2 (CC >= 8.0).
    # v0.6.6 uses V0 engine + XFormers (CC >= 7.0) and works in Docker
    # Desktop (WSL2) with --disable-frontend-multiprocessing to avoid
    # ZMQ epoll issues (ZMQError: Operation not supported).
    default_vllm_legacy_image: str = "vllm/vllm-openai:v0.6.6"

    # JSON-encoded list of additional vLLM image presets.
    # Each entry: {"label": "...", "image": "...", "vendor": "nvidia|amd|any", "description": "..."}
    # Example: '[{"label":"DGX Spark","image":"nvcr.io/nvidia/vllm:latest","vendor":"nvidia","description":"NVIDIA-optimised build for DGX Spark"}]'
    vllm_image_presets: str = "[]"
    llm_graph_db_host: str = "127.0.0.1"
    llm_graph_db_port: int = 5432
    llm_graph_db_user: str = "llm_user"
    llm_graph_db_pass: str = "llm_user"  # noqa: S105
    llm_graph_db_base: str = "faden_gateway"
    llm_graph_db_url_override: str | None = None
    rag_base_url: str = "http://127.0.0.1:8002/api"
    rag_service_token: str = "dev-rag-service-token"  # noqa: S105
    rag_runtime_secret_header_name: str = "x-embedding-api-key"  # noqa: S105
    rag_timeout_sec: float = 30.0
    rag_upload_max_file_mb: int = 50
    rag_upload_allowed_extensions: str = ".pdf,.docx,.txt,.md,.html,.csv,.json"
    rag_enabled: bool = False

    # PII module settings
    pii_enabled: bool = True
    pii_service_url: str = "http://127.0.0.1:8003/api"
    # Presented to the PII service (Bearer): its FADEN_PII_SERVICE_TOKEN. The
    # service refuses every call without it.
    pii_service_token: str = ""

    # Alerts to administrators (services/notifications): the share of the gateway's answers that are 5xx
    # which raises one, over how many minutes, and how soon the same alert may come again. Core sends no
    # mail: who gets alerts, and how, is the mail extension's (Enterprise; its settings are its own).
    # The names these had before (``FADEN_BACKEND_MAILER_ALERT_*``) are still read.
    alert_5xx_threshold_percent: int = Field(
        5, validation_alias=AliasChoices(
            "alert_5xx_threshold_percent", "FADEN_BACKEND_ALERT_5XX_THRESHOLD_PERCENT",
            "FADEN_BACKEND_MAILER_ALERT_5XX_THRESHOLD_PERCENT",
        ),
    )
    alert_5xx_window_minutes: int = Field(
        5, validation_alias=AliasChoices(
            "alert_5xx_window_minutes", "FADEN_BACKEND_ALERT_5XX_WINDOW_MINUTES",
            "FADEN_BACKEND_MAILER_ALERT_5XX_WINDOW_MINUTES",
        ),
    )
    alert_cooldown_minutes: int = Field(
        30, validation_alias=AliasChoices(
            "alert_cooldown_minutes", "FADEN_BACKEND_ALERT_COOLDOWN_MINUTES",
            "FADEN_BACKEND_MAILER_ALERT_COOLDOWN_MINUTES",
        ),
    )

    # Sign-in module (services/sign_in): outside identity providers. The backend calls it with the token;
    # without one it is not called at all.
    auth_enabled: bool = False
    auth_service_url: str = "http://127.0.0.1:8005"
    auth_service_token: str = ""

    # Document Processor module settings (Docling)
    docling_enabled: bool = False
    docling_service_url: str = "http://127.0.0.1:8006"

    # What the PII service presents when it reports scan events (Bearer). Empty: reports are refused,
    # except in the dev environment, which falls back to a fixed value on both sides.
    internal_token: str = ""

    # MCP module settings
    mcp_enabled: bool = False
    mcp_service_url: str = "http://127.0.0.1:8007"
    mcp_service_token: str = "dev-mcp-service-token"

    # Skills module settings
    skills_enabled: bool = False
    skills_service_url: str = "http://127.0.0.1:8008"
    skills_service_token: str = "dev-skills-service-token"

    # Provenance module settings: marking AI-generated content (EU AI Act Art. 50(2)).
    # On by default; switching it off in the console asks for confirmation and is recorded.
    provenance_enabled: bool = True
    provenance_service_url: str = "http://127.0.0.1:8009"
    # Presented to the engine (Bearer): its FADEN_PROVENANCE_SERVICE_TOKEN. The engine refuses every call
    # without it.
    provenance_service_token: str = ""
    # The keys of the text watermark the model runtimes put into answers, "<version>:<whole number>,...",
    # made by the CLI and mounted as a file (/run/secrets); the current one goes to the chat models the
    # backend starts (services/provenance/watermark.py). Empty: models start without the watermark.
    provenance_watermark_keys: str = ""

    # How long a console sign-in lasts (system setting "users.login_lifetime_s"). The
    # login token is a JWT with this lifetime; 0 or less means it never expires.
    users_login_lifetime_s: int = 7 * 24 * 3600

    # API tokens (system settings "users.api_token_*"): every one expires -- after the
    # default when its maker names no lifetime, and after the maximum at the latest.
    api_token_default_lifetime_s: int = 90 * 24 * 3600
    api_token_max_lifetime_s: int = 365 * 24 * 3600
    # How long each recorded use of an API token is kept, in days (GDPR Art. 5(1)(e)); the
    # sign-in upkeep deletes older ones. 0 keeps them for good.
    api_token_use_retention_days: int = 90

    # Agent tokens, tenant-wide (system settings "agents.*"). Enterprise can
    # set them per agent, under a ceiling. An access token lives 300 s at most
    # (services/agents/tokens.py ACCESS_TOKEN_MAX_S), whatever is set.
    agent_access_token_ttl_s: int = 300
    agent_refresh_token_ttl_s: int = 30 * 24 * 3600
    agent_refresh_idle_s: int = 7 * 24 * 3600

    #: Where the audit trail's file copy goes (a volume of its own, in every backup); empty: no file copy.
    audit_dir: str = "/data/faden/audit"

    # RAG Lite module settings (embedded pgvector-based RAG)
    rag_lite_enabled: bool = False
    rag_lite_file_store_root: str = "/data/faden/rag-lite"
    rag_lite_embedding_provider_id: str = ""
    rag_lite_embedding_model: str = ""
    rag_lite_embedding_dim: int = 768
    rag_lite_chunk_max_tokens: int = 512
    rag_lite_chunk_overlap_tokens: int = 64
    rag_lite_upload_max_file_mb: int = 20
    #: Keyword and vector search, fused by rank; vector alone when off.
    rag_lite_hybrid_search: bool = True
    #: A reranker re-scores the candidates when a provider is set.
    rag_lite_rerank_provider_id: str = ""
    rag_lite_rerank_model: str = ""
    #: How the query and documents are wrapped for the reranker: "auto"
    #: picks by model name (Qwen3-Reranker needs its instruction template),
    #: "qwen3", or "none".
    rag_lite_rerank_template: str = "auto"
    #: How many fused candidates the reranker sees. Its time grows with them:
    #: on RAGBench 10 ranked as well as 30 (mean MRR 0.878 both) in 40% of
    #: the time (techqa 444 ms against 1,170 ms on a TITAN RTX).
    rag_lite_rerank_candidates: int = 10

    # Networks counted as the organisation's own for data residency, beyond
    # the private ranges (which always are): e.g. the public range of your own
    # datacenter. Comma-separated CIDRs. System setting
    # "llm.residency.internal_networks".
    residency_internal_networks: str = ""

    # Chat & Sessions module settings (gateway feature, managed from backend)
    sessions_enabled: bool = True

    # API Gateway URL (for proxying user-facing chat requests)
    gateway_url: str = "http://127.0.0.1:9000"

    # Admin dashboard / Grafana embedding settings
    grafana_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "FADEN_BACKEND_GRAFANA_URL",
            "FADEN_GRAFANA_URL",
        ),
    )
    grafana_dashboard_uid_overview: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "FADEN_BACKEND_GRAFANA_DASHBOARD_UID_OVERVIEW",
            "FADEN_GRAFANA_DASHBOARD_UID_OVERVIEW",
        ),
    )
    grafana_panels_overview: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "FADEN_BACKEND_GRAFANA_PANELS_OVERVIEW",
            "FADEN_GRAFANA_PANELS_OVERVIEW",
        ),
    )
    loki_base_url: str = "http://127.0.0.1:3100"
    # What Loki's gate asks every request for (shared/gate/bearer.conf; FADEN_LOKI_TOKEN in .env, which the
    # compose file hands in). Empty sends none, for a bare Loki without the gate.
    loki_token: str = ""
    # Where node agents push their logs. Empty means derive it: keep Loki's
    # port and use the address the agent itself reached this backend on --
    # right whenever Loki is published on the backend's host (LOKI_BIND).
    # Set it when Loki lives elsewhere or behind a different name.
    agent_loki_url: str = ""
    # Verify TLS when querying Loki over HTTPS. Set to False only for
    # self-signed test setups; supply a CA bundle path for custom roots.
    loki_verify_tls: bool = True
    loki_ca_bundle: str | None = None
    logs_max_limit: int = 5000
    logs_default_limit: int = 200
    logs_allowed_labels_raw: str | None = Field(
        default=None,
        validation_alias=AliasChoices("FADEN_BACKEND_LOGS_ALLOWED_LABELS"),
    )
    # Sites whose pages may send state-changing requests with the console's cookie, besides the host the
    # request came to (comma-separated origins). Only for an install behind a proxy that rewrites ``Host`` and
    # does not send ``X-Forwarded-Host``; the console behind the bundled nginx needs none.
    trusted_origins_raw: str | None = Field(
        default=None,
        validation_alias=AliasChoices("FADEN_BACKEND_TRUSTED_ORIGINS"),
    )
    i18n_dir: str = "i18n"
    # The development default; outside the dev environment the backend refuses
    # to start with it (published_secrets.py) unless allow_published_keys is set.
    settings_master_key: str = "dev-settings-master-key-change-me"
    # The master key this install used before `faden secrets rotate`, set while a rotation is
    # unfinished: stored values sealed with either key still open (MultiFernet), new ones use
    # settings_master_key. Empty once every value has been re-sealed.
    settings_master_key_previous: str = ""
    # What the hashes of the machines' credentials (and the cluster seed tokens) are keyed
    # with. It used to be the master key itself, which a rotation cannot change: a hash
    # cannot be re-keyed, so every machine would have to enroll again. `faden upgrade` copies
    # the master key's value in; a rotation leaves it alone. Empty falls back to the master key.
    credential_pepper: str = ""
    # Start anyway with the published development master key: for an install
    # that has already stored its secrets with it, until the key is changed
    # (FADEN_ALLOW_PUBLISHED_KEYS in the compose file's .env).
    allow_published_keys: bool = False
    system_compose_file: str = "../shared/docker-compose.yaml"
    system_agent_enabled: bool = False
    system_agent_token: str | None = None
    node_cluster_enabled: bool = False
    node_enrollment_ttl_minutes: int = 30
    node_command_default_timeout_sec: int = 900
    # How long the machines' history is kept (pruned hourly by the backend).
    # Each machine reports its inventory about once a minute, and the health
    # checks issue commands every minute: kept forever, a small fleet adds
    # tens of thousands of rows a day.
    node_inventory_retention_hours: int = 24
    node_command_retention_days: int = 7
    node_event_retention_days: int = 30
    node_stream_idle_timeout_sec: int = 120
    # How often a cluster that is up, and a model that is serving, are looked
    # at again. Without it a Ray head that died left both reading "ready"
    # until someone changed something. One status probe per cluster and one
    # Serve probe per deployment each time. 0 turns the checks off.
    inference_health_check_sec: int = 60

    # Runtime monitoring — vLLM /metrics scraped by the shared-stack
    # Prometheus service, with a per-runtime Grafana dashboard rendered
    # from a local template. Off by default; when on, the backend
    # generates prometheus/targets.json + dashboards/*.json in the
    # monitored directories below and reloads Prometheus.
    llm_monitoring_enabled: bool = False
    # Prometheus base URL, as reachable from the backend container
    # (compose service name in the shared stack, loopback in dev).
    prom_url: str = "http://127.0.0.1:9090"
    # What Prometheus's gate asks every request for (shared/gate/bearer.conf; FADEN_PROMETHEUS_TOKEN in .env).
    # Empty sends none, for a bare Prometheus without the gate.
    prom_token: str = ""
    # Host path of the generated file_sd targets file (mounted into
    # both the prometheus and backend containers in the shared stack).
    prom_targets_file: str = "shared/prometheus/targets.json"
    # What Prometheus presents to a Mac's metrics port (shared/prometheus/prometheus.yml, job native), mounted as a
    # file (/run/secrets). The Mac's agent gets its SHA-256 with a model's start. Empty: the port asks for none.
    native_metrics_token: str = ""
    # Host directory the Grafana dashboard file provider reads; rendered
    # per-runtime dashboards (vllm-rt-*.json) are written here.
    prom_dashboard_dir: str = "shared/grafana/provisioning/dashboards/json"
    # Reusable Grafana dashboard JSON template (see
    # shared/grafana/dashboards/templates/vllm-runtime.json).
    dash_template: str = "shared/grafana/dashboards/templates/vllm-runtime.json"
    # Grafana folder (title) used when provisioning runtime dashboards.
    dash_folder: str = "LLM Runtimes"

    @property
    def db_url(self) -> URL:
        """
        Assemble database URL from settings.

        :return: database URL.
        """
        return URL.build(
            scheme="postgresql+asyncpg",
            host=self.db_host,
            port=self.db_port,
            user=self.db_user,
            password=self.db_pass,
            path=f"/{self.db_base}",
        )

    @property
    def machine_pepper(self) -> str:
        """The key of the machine credential hashes: its own setting, else the master key (as before)."""
        return self.credential_pepper or self.settings_master_key

    @property
    def rabbit_url(self) -> URL:
        """
        Assemble RabbitMQ URL from settings.

        :return: rabbit URL.
        """
        return URL.build(
            scheme="amqp",
            host=self.rabbit_host,
            port=self.rabbit_port,
            user=self.rabbit_user,
            password=self.rabbit_pass,
            # The vhost is the URL's path: "/" stays "/", a name gets its slash.
            # A bare name ("faden") used to crash start-up: yarl refuses a
            # path without one next to a host.
            path="/" + self.rabbit_vhost.lstrip("/"),
        )

    @property
    def redis_enabled(self) -> bool:
        """Whether a Redis host is set: without one, no live trace."""
        return bool(self.redis_host)

    @property
    def redis_url(self) -> URL:
        """The Redis URL, as the gateway builds it (``rediss`` with TLS)."""
        return URL.build(
            scheme="rediss" if self.redis_ssl else "redis",
            host=self.redis_host,
            port=self.redis_port,
            user=self.redis_user,
            password=self.redis_pass,
            path=f"/{self.redis_base}" if self.redis_base is not None else "",
        )

    @property
    def llm_graph_db_url(self) -> URL:
        """Assemble database URL for gateway trace read model."""
        if self.llm_graph_db_url_override:
            return URL(self.llm_graph_db_url_override)
        return URL.build(
            scheme="postgresql+asyncpg",
            host=self.llm_graph_db_host,
            port=self.llm_graph_db_port,
            user=self.llm_graph_db_user,
            password=self.llm_graph_db_pass,
            path=f"/{self.llm_graph_db_base}",
        )

    @property
    def logs_allowed_labels(self) -> set[str] | None:
        """Parse optional comma-separated allowlist for log labels."""
        if not self.logs_allowed_labels_raw:
            return None
        labels = {chunk.strip().lower() for chunk in self.logs_allowed_labels_raw.split(",") if chunk.strip()}
        return labels or None

    @property
    def trusted_origins(self) -> list[str]:
        """The parsed ``trusted_origins_raw``."""
        return [o.strip() for o in (self.trusted_origins_raw or "").split(",") if o.strip()]

    @property
    def i18n_path(self) -> Path:
        """Resolve translation directory path."""
        base = Path(self.i18n_dir)
        if base.is_absolute():
            return base
        return Path(__file__).resolve().parent.parent / base

    model_config = SettingsConfigDict(
        env_file=(".env", "backend/.env"),
        env_prefix="FADEN_BACKEND_",
        env_file_encoding="utf-8",
        extra="ignore",
        secrets_dir=_SECRETS_DIR if _SECRETS_DIR.is_dir() else None,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """The keys compose mounts under /run/secrets come before a ``.env`` file.

        pydantic-settings reads ``.env`` first by default. A ``.env`` that reached an image (a developer's, copied
        by ``COPY . .``) then outranked the mounted keys, and the service ran on its development key. The
        environment still wins over both.
        """
        return init_settings, env_settings, file_secret_settings, dotenv_settings


settings = Settings()
