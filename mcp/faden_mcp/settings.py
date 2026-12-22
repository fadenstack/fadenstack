import enum
from pathlib import Path
from tempfile import gettempdir
from typing import Optional

from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict
from yarl import URL

#: Where compose mounts the keys that open content (its ``secrets:``); a service run outside a container has
#: none, and reads them from its environment as before. The environment wins where both have one.
_SECRETS_DIR = Path("/run/secrets")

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
    """Application settings for the MCP Tool Registry service."""

    host: str = "127.0.0.1"
    port: int = 8000
    workers_count: int = 1  # stdio connections are per-worker; start with 1
    reload: bool = False

    environment: str = "production"
    log_level: LogLevel = LogLevel.INFO

    # ── Database (PostgreSQL) ──
    db_host: str = "127.0.0.1"
    db_port: int = 5432
    db_user: str = "llm_user"
    db_pass: str = "llm_user"
    db_base: str = "faden_mcp"
    db_echo: bool = False
    # Per process, not per CPU. Every uvicorn worker of every service holds
    # its own pool, and all of them share one Postgres (max_connections 100
    # by default). Sized from the CPU count, one gateway worker on a
    # 64-thread host could open 384 connections and locked every other
    # service out (2026-09-25). 5 kept + 10 on demand is SQLAlchemy's default.
    db_pool_size: int = 5
    db_max_overflow: int = 10

    # ── Redis (optional — empty host disables) ──
    redis_host: str = ""
    redis_port: int = 6379
    redis_user: Optional[str] = None
    redis_pass: Optional[str] = None
    redis_base: Optional[int] = None

    # ── Encryption ──
    encryption_key: str = ""
    # The key from before `faden secrets rotate`, set while a rotation is unfinished: what it sealed
    # still opens, and everything new is sealed with encryption_key.
    encryption_key_previous: str = ""
    # Start anyway with the published development encryption key: for an
    # install that has already stored credentials with it, until the key is
    # changed (FADEN_ALLOW_PUBLISHED_KEYS in the compose file's .env).
    allow_published_keys: bool = False

    # ── PII Service (optional) ──
    pii_service_url: str = ""
    #: Presented to the PII service (Bearer): its FADEN_PII_SERVICE_TOKEN. The
    #: service refuses every call without it.
    pii_service_token: str = ""

    # ── Internal service-to-service auth token ──
    service_token: str = ""

    # ── JWT (for admin API auth — validates backend-issued tokens) ──
    jwt_secret: str = ""
    jwt_algorithm: str = "HS256"
    jwt_audience: str = ""
    jwt_issuer: str = ""

    # ── MCP defaults ──
    # PII mode of a new server that names none. Empty: "redact" when the PII
    # service answers, "allow" when it does not.
    default_pii_mode: str = ""
    default_timeout_sec: int = 60
    default_heartbeat_interval_sec: int = 30
    max_tool_loop_depth: int = 5

    # ── Observability ──
    # Named per service, like the backend's and gateway's. Each service clears
    # this directory on startup; with PII, MCP and skills sharing ``prom`` on
    # one host (``faden dev up --modules``), the one starting last could not
    # clear files the others held open, and exited (FileExistsError).
    prometheus_dir: Path = TEMP_DIR / "prom-mcp"
    sentry_dsn: Optional[str] = None
    sentry_sample_rate: float = 1.0
    opentelemetry_endpoint: Optional[str] = None
    #: True: the export may go unencrypted to an address on another machine.
    #: False: only to this machine (loopback); elsewhere it is encrypted. An
    #: https:// address is always encrypted (web/otlp.py).
    opentelemetry_insecure: bool = False

    @property
    def db_url(self) -> URL:
        """Assemble database URL from settings."""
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
        """Assemble Redis URL from settings."""
        path = ""
        if self.redis_base is not None:
            path = f"/{self.redis_base}"
        return URL.build(
            scheme="redis",
            host=self.redis_host,
            port=self.redis_port,
            user=self.redis_user,
            password=self.redis_pass,
            path=path,
        )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="FADEN_MCP_",
        env_file_encoding="utf-8",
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
