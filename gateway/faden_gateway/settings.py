import enum
import os
import sys
from pathlib import Path
from tempfile import gettempdir
from typing import Literal, Optional

from pydantic import Field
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
    where sharing a socket works, keep the CPU-based default, up to eight: with
    50 people each calling back to back, a covered tool call answers in p99
    26-29 ms over eight workers and 94 ms over four (sdk/40 "Load from Linux",
    owner 2026-11-07).
    """
    if sys.platform == "win32":
        return 1
    return min(_CPU_COUNT, 8)


def _default_overflow(workers: int) -> int:
    """The connections each worker opens on demand beyond its 5 kept ones.

    Ten up to four workers (SQLAlchemy's default), three beyond: eight workers
    then open at most 8 x (5 + 3) = 64, about what four opened before (60), so
    the pools still fit the 100 a Postgres accepts by default beside the other
    services. Three is measured: 8 workers of 5 + 3 answer in p99 25-29 ms;
    of 3 + 5, whose extra connections open and close on every burst, 65-85 ms.
    """
    return 10 if workers <= 4 else 3

TEMP_DIR = Path(gettempdir())


class LogLevel(str, enum.Enum):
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

    log_level: LogLevel = LogLevel.INFO

    # Variables for the database
    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_user: str = "llm_user"
    db_pass: str = "llm_user"
    db_base: str = "faden_gateway"
    db_echo: bool = False
    # Per process, not per CPU. Every uvicorn worker of every service holds
    # its own pool, and all of them share one Postgres (max_connections 100
    # by default). Sized from the CPU count, one gateway worker on a
    # 64-thread host could open 384 connections and locked every other
    # service out (2026-09-25). 5 kept + 10 on demand is SQLAlchemy's default;
    # beyond four workers each opens 3 on demand (``_default_overflow``).
    db_pool_size: int = 5
    db_max_overflow: int = _default_overflow(_default_workers())
    # How long a request waits for a connection while all of its worker's are in use. Then it is refused
    # with 503 ``gateway_overloaded`` (application.py). Without it SQLAlchemy waits 30 s (ASVS 5.0 V15.2.2).
    db_pool_timeout: float = Field(default=10.0, gt=0)
    db_url_override: str | None = None
    # PostgreSQL TLS — disable | prefer | require | verify-ca | verify-full
    db_ssl_mode: str = "disable"
    db_ssl_ca_bundle: Optional[str] = None

    # Variables for Redis (optional — empty host disables Redis)
    redis_host: str = ""
    redis_port: int = 6379
    redis_user: Optional[str] = None
    redis_pass: Optional[str] = None
    redis_base: Optional[int] = None
    # Redis TLS — when True, the URL scheme is upgraded to rediss://
    redis_ssl: bool = False
    redis_ssl_ca_bundle: Optional[str] = None

    # Variables for RabbitMQ
    rabbit_host: str = "faden_gateway-rmq"
    rabbit_port: int = 5672
    rabbit_user: str = "guest"
    rabbit_pass: str = "guest"
    rabbit_vhost: str = "/"
    rabbit_ssl: bool = False
    rabbit_ssl_ca_bundle: Optional[str] = None

    rabbit_pool_size: int = 2
    rabbit_channel_pool_size: int = 10

    # Where prometheus-client keeps its per-process metric files.
    #
    # Named per service, not the template's shared ``prom``. The backend has
    # the same setting and both defaulted to the same directory, so starting
    # the gateway cleared the backend's live metrics: the startup routine
    # empties this directory, and prometheus-client counts every ``.db`` file
    # it finds, so sharing one means each service deleting the other's.
    #
    # Windows made it visible by refusing to delete files another process has
    # mapped, which stopped the gateway starting at all. On Linux the removal
    # would have succeeded and the backend's metrics would simply have
    # disappeared from /metrics with nothing to say why.
    prometheus_dir: Path = TEMP_DIR / "prom-api"

    # Sentry's configuration.
    sentry_dsn: Optional[str] = None
    sentry_sample_rate: float = 1.0

    # Grpc endpoint for opentelemetry.
    # E.G. http://localhost:4317
    opentelemetry_endpoint: Optional[str] = None
    #: True: the export may go unencrypted to an address on another machine.
    #: False: only to this machine (loopback); elsewhere it is encrypted. An
    #: https:// address is always encrypted (web/otlp.py).
    opentelemetry_insecure: bool = False

    # JWT settings (compatible with backend-issued tokens)
    jwt_secret: str = ""
    jwt_algorithm: str = "HS256"
    jwt_audience: str = ""
    jwt_issuer: str = ""

    # If set, jwt_secret is loaded from backend's system_setting_secret table at startup
    # (same PostgreSQL host/user/pass, different database).
    # Defaults match local dev bootstrap values; override in production.
    backend_db_base: str = "faden_backend"
    # The development default; outside the dev environment the gateway refuses
    # to start with it (published_secrets.py) unless allow_published_keys is set.
    settings_master_key: str = "dev-settings-master-key-change-me"
    # The master key from before `faden secrets rotate`, set while a rotation is unfinished: sealed
    # values open with either key (the backend holds the same pair).
    settings_master_key_previous: str = ""
    # Start anyway with the published development master key, like the backend
    # (FADEN_ALLOW_PUBLISHED_KEYS in the compose file's .env).
    allow_published_keys: bool = False

    # Column-level encryption for chat data (empty = disabled / plaintext)
    encryption_key: str = ""
    # The chat key from before `faden secrets rotate`, set while a rotation is unfinished.
    encryption_key_previous: str = ""

    # Gateway behavior
    http_timeout_sec: float = 30.0
    # A model slot runs out when its worker has not renewed it for this long.
    lease_ttl_sec: int = 90
    # How often each worker renews the slots of its requests in flight (at most a third of lease_ttl_sec),
    # so a request that runs longer than the lease keeps counting against its model's max_concurrency.
    lease_renew_sec: float = Field(default=15.0, ge=1.0)
    # How long a request waits in turn for a free slot on its model before it is refused with 503
    # ``no_capacity`` and Retry-After. 0 refuses at once (ASVS 5.0 V15.2.2).
    capacity_wait_sec: float = 15.0
    # How many of one person's requests may wait for a model slot at the same time, on all models and
    # gateway workers together. Another is refused at once with 429 ``too_many_waiting`` (ASVS 5.0 V2.4.1).
    capacity_wait_per_user: int = Field(default=4, ge=1)
    retry_pre_first_token: int = 1
    request_max_body_bytes: int = 2 * 1024 * 1024
    #: The largest guided-output schema the gateway builds a grammar for (``request_schemas``). Past this
    #: combined size cost, a 400 asks for a smaller schema. Only the gateway's own engines; admin-raisable.
    schema_max_cost: int = Field(default=1_000_000, ge=1)
    stream_idle_timeout_sec: float = 60.0

    # LiteLLM settings
    litellm_drop_params: bool = True
    # Also the longest silence between two events of a reply streamed straight
    # from vLLM, once it has started.
    litellm_request_timeout: float = 60.0
    # How long a reply that is not streamed may take in all. It arrives only
    # when the whole answer is written, which for a model that thinks first is
    # often minutes: the 27B on the DGX pair writes about 8 tokens a second, so
    # a thinking turn of 2,500 tokens ran past the 300 s this was. The edge
    # waits a little longer on /v1/ (shared/nginx/locations.conf), so that a
    # client gets the gateway's own words, not the edge's 504.
    non_stream_timeout_sec: float = 1200.0
    # How long a reply streamed straight from vLLM may take to start, for a
    # model that sets no wait of its own (its deployment's
    # ``service.first_token_timeout_sec``). The engine sends nothing while a
    # request waits in its queue for room in the KV cache; at 60 s, the
    # timeout between events, a busy 27B on the DGX pair failed the replies it
    # would have started a minute later (2026-10-01).
    first_token_timeout_sec: float = 180.0
    litellm_verbose: bool = False
    # A streamed chat to a vLLM engine goes straight to it, its events passed
    # through, instead of through LiteLLM (see LLMAdapter._stream_direct).
    # False sends it through LiteLLM as before.
    vllm_direct_stream: bool = True
    # Whose requests share a prompt cache on the gateway's own engines (cache_salt.py): each person's
    # own ("person"), or a usage group's ("team"). A person without a team keeps their own.
    prompt_cache_scope: Literal["person", "team"] = "person"

    # Langfuse observability
    langfuse_enabled: bool = False
    langfuse_host: str | None = None
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_tracing_enabled: bool = True
    langfuse_release: str | None = None

    # Optional module: PII service
    pii_service_url: str | None = None
    pii_enabled: bool = False
    #: Presented to the PII service (Bearer): its FADEN_PII_SERVICE_TOKEN. The
    #: service refuses every call without it.
    pii_service_token: str = ""
    pii_default_policy: dict | None = None

    # Optional module: MCP tool registry
    mcp_service_url: str | None = None
    mcp_enabled: bool = False
    mcp_service_token: str = ""
    mcp_tool_loop_max_iterations: int = 5
    #: How long a tool call that needs approval waits for the user (streamed
    #: answers to clients that asked for events); then it is refused.
    governance_approval_timeout_s: int = 300
    #: While such a call waits, an SSE comment (``: keep-alive``) goes out this often, so that the client's
    #: idle limit or a proxy does not end the quiet stream. 0 sends none.
    governance_approval_keepalive_s: float = 15.0
    #: Refuse an approval that names no scope for a call that takes ``once`` only (destructive, unclassified,
    #: or asked for by a rule). One that names a scope is always checked; this is for clients that send none,
    #: and stays off until every agent in use sends scopes.
    approvals_require_answer_scope: bool = False

    # Optional module: Skills registry
    skills_service_url: str | None = None
    skills_enabled: bool = False
    skills_service_token: str = ""

    # Optional module: Provenance (marks generated content, signs generation
    # receipts). With it on, every picture the gateway returns is marked
    # first, and a request whose pictures cannot be marked fails (503); the
    # services manifest (/v1/services) lists its engine, contract and
    # capabilities. Off unless set; the CLI switches it on for an install.
    provenance_enabled: bool = False
    provenance_service_url: str = "http://faden-provenance:8000"
    #: Presented to the provenance service (Bearer); it refuses its routes
    #: without it (401) or with another (403).
    provenance_service_token: str = ""

    # Optional module: External auth service
    auth_service_url: str | None = None
    auth_enabled: bool = False

    # Optional module: RAG engine (exposed via backend, status tracked here)
    rag_service_url: str | None = None
    rag_enabled: bool = False

    # Optional module: RAG Lite (embedded in backend — uses backend URL for search)
    rag_lite_enabled: bool = False
    rag_lite_backend_url: str = "http://127.0.0.1:8000"

    # Optional module: Sessions & Memory
    sessions_enabled: bool = True
    # A chat page's reply runs on its own (a background turn): leaving the
    # page does not stop it. Replies one user may have written at once,
    # across their chats (one per chat).
    chat_turns_per_user: int = 3
    # How often a running reply's text so far is saved: its heartbeat.
    chat_turn_checkpoint_sec: float = 3.0
    # A running reply whose heartbeat is older than this was left by a
    # gateway that went away.
    chat_turn_stale_sec: float = 30.0
    #: Days a chat its person deleted is kept before it is erased; the console's setting
    #: (``chat.deleted_retention_days``) wins when set. `faden deploy` asks for it.
    chat_deleted_retention_days: int = 30
    #: The usage time zone when the console's setting (``usage.time_zone``) has no value: an IANA name.
    #: Calendar days of the tokens-per-day cap and of the daily usage rollups are days of this zone.
    usage_time_zone: str = "UTC"
    #: How often the usage rollup job runs (services/gateway/usage_rollup.py); 0 switches it off.
    usage_rollup_interval_sec: int = 300
    #: The most messages a chat turn reads from its history; the token budget decides how many go (0.7.2 K).
    session_max_recent_messages: int = 200
    #: The prompt budget of a chat turn at most, in tokens; None: from the model's context length alone.
    #: When the model's context length is not known, this or 4,096 is the budget (as before 0.7.2).
    session_token_budget: int | None = None
    #: The history's share of a chat turn's prompt at most, in tokens, however long the window.
    session_history_max_tokens: int = 32_000
    session_summary_threshold: int = 10
    session_summarizer_model: str | None = None
    session_fact_extraction_enabled: bool = False
    session_fact_extraction_model: str | None = None
    # Where the skills resolved for a turn go: in the question's own message,
    # before its text ("user"); or as system messages after the history, just
    # before the question ("tail"), or before the history ("prefix"). They
    # are resolved per turn from the question, so wherever a different set
    # sits early in the prompt, vLLM's prefix cache recomputes everything
    # after it -- in "tail" too on a template that takes one system message,
    # first (Qwen 3.5 and later), which moves them up.
    session_skills_position: Literal["user", "prefix", "tail"] = "user"
    # A tool result replayed with the history is cut to this many characters:
    # a turn's tool exchange is kept with its reply, and one GitHub response
    # can be tens of kilobytes.
    session_tool_result_max_chars: int = 4000
    # The longest reply a chat gets when the request sets no max_tokens (the
    # chat page sets none). None: no cap.
    session_max_output_tokens: int | None = 4096

    # Chat file attachments
    chat_file_store_root: str = "/data/faden/chat-files"
    chat_upload_max_file_mb: int = 10
    chat_upload_allowed_extensions: str = (
        ".pdf,.docx,.pptx,.xlsx,.csv,.txt,.md,.html,.json,"
        ".png,.jpg,.jpeg,.gif,.webp"
    )
    chat_docling_url: str | None = None
    chat_max_attachments_per_session: int = 20
    chat_max_total_attachment_mb: int = 50
    chat_attachment_max_pages: int = 50

    # Media URLs in the messages a client sends (services/gateway/media_urls.py,
    # media_fetch.py). The gateway fetches each http(s) one itself -- from
    # public addresses only, checked again on every connection and redirect --
    # and the model gets a data: URL, so neither a model server nor LiteLLM
    # fetches what a client named. A URL that is not public, too large, of the
    # wrong kind or not reachable is refused with a 400. False sends every URL
    # on as it is, for the model server to fetch, as it used to.
    media_url_check: bool = True
    # Comma-separated hosts (media.example.lan), host patterns (*.example.lan)
    # and IP addresses or networks (10.20.0.0/16) whose media URLs are taken
    # although they are internal: an install whose pictures live on an internal
    # server. The gateway fetches those too.
    media_url_allowed_hosts: str = ""
    # How many different media URLs one request may name, counted before the
    # first is looked up. Never fewer than media_max_pictures below.
    media_url_max_count: int = Field(default=20, ge=1)
    # The most the media URLs of one request may bring in, all together, in
    # bytes; counted as they download, and once for each place a URL is named.
    media_url_max_bytes: int = 20 * 1024 * 1024
    # How long fetching one media URL may take, redirects included.
    media_url_timeout_sec: float = 20.0
    # The pictures one chat request may carry, all together: the client's own,
    # and the ones attached to the chat and its project. Their number, and
    # their pixels (width times height, added up). A model server opens every
    # picture of a request, and a picture takes memory by its pixels, not by
    # the size of its file. More is refused with a 400; of a chat's attached
    # pictures the newest go and the others are named (picture_check.py). The
    # pixel limit is what vLLM takes for a single picture.
    media_max_pictures: int = Field(default=20, ge=1)
    media_max_picture_pixels: int = Field(default=178_956_970, ge=1)

    langfuse_debug: bool = False

    # ── Edge TLS (uvicorn-served HTTPS) ───────────────────────────────
    # Mode: "off" (no TLS, default), "upload" (operator-provided cert),
    # or "acme" (deferred — Phase 1 follow-up).
    tls_edge_mode: str = "off"
    tls_edge_cert_file: Optional[str] = None
    tls_edge_key_file: Optional[str] = None
    tls_edge_ca_file: Optional[str] = None  # optional intermediate chain
    # Ports & hardening
    tls_edge_https_port: int = 8443
    # When True, refuse plaintext: bind only HTTPS and run a tiny :80
    # redirect listener (managed elsewhere). Otherwise both http and
    # https can be served (operator runs two processes).
    tls_edge_strict: bool = False
    # Min TLS version: "TLSv1_2" or "TLSv1_3"
    tls_edge_min_version: str = "TLSv1_2"
    # Optional cipher suite (OpenSSL string). Empty = OpenSSL default.
    tls_edge_ciphers: str = ""
    # Comma-separated allowlist of HTTP Host headers; "*" = allow any.
    tls_edge_allowed_hosts: str = "*"
    # Comma-separated CORS origin allowlist; empty disables CORS middleware.
    tls_edge_cors_origins: str = ""
    # HSTS: max-age (seconds). 0 disables. Recommend 31536000 (1y).
    tls_edge_hsts_max_age: int = 0
    tls_edge_hsts_include_subdomains: bool = False
    tls_edge_hsts_preload: bool = False

    # ── Outbound TLS to upstream LLM providers ────────────────────────
    # Default CA bundle applied via litellm.ssl_verify when set.
    tls_outbound_default_ca_bundle: Optional[str] = None
    # When True, allows individual providers to disable verification.
    # Off by default — providers must explicitly opt-in per-instance.
    tls_outbound_allow_insecure: bool = False

    @property
    def db_url(self) -> URL:
        """
        Assemble database URL from settings.

        :return: database URL.
        """
        if self.db_url_override:
            return URL(self.db_url_override)
        return URL.build(
            scheme="postgresql+asyncpg",
            host=self.db_host,
            port=self.db_port,
            user=self.db_user,
            password=self.db_pass,
            path=f"/{self.db_base}",
        )

    @property
    def redis_enabled(self) -> bool:
        """Return True when a Redis host is configured."""
        return bool(self.redis_host)

    @property
    def redis_url(self) -> URL:
        """
        Assemble REDIS URL from settings.

        :return: redis URL.
        """
        path = ""
        if self.redis_base is not None:
            path = f"/{self.redis_base}"
        return URL.build(
            scheme="rediss" if self.redis_ssl else "redis",
            host=self.redis_host,
            port=self.redis_port,
            user=self.redis_user,
            password=self.redis_pass,
            path=path,
        )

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

    model_config = SettingsConfigDict(
        env_file=(".env", "gateway/.env"),
        env_prefix="FADEN_GATEWAY_",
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
