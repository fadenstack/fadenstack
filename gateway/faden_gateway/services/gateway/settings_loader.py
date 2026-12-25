"""Load system settings from the backend DB at startup.

Reads non-secret ``system_setting_value`` rows from the backend database
and patches the API gateway ``settings`` singleton so the gateway picks
up admin-configured values without requiring env-var changes.

This follows the same pattern as ``jwt_secret.py`` which already reads
encrypted secrets from ``system_setting_secret``.

Keys loaded
-----------
- ``faden_gateway.pii_enabled`` → ``settings.pii_enabled``
- ``faden_gateway.pii_service_url`` → ``settings.pii_service_url``
- ``faden_gateway.pii_default_policy`` → ``settings.pii_default_policy``
- ``faden_gateway.mcp_enabled`` → ``settings.mcp_enabled``
- ``faden_gateway.mcp_service_url`` → ``settings.mcp_service_url``
- ``faden_gateway.skills_enabled`` → ``settings.skills_enabled``
- ``faden_gateway.skills_service_url`` → ``settings.skills_service_url``
- ``faden_gateway.provenance_enabled`` → ``settings.provenance_enabled``
- ``faden_gateway.provenance_service_url`` → ``settings.provenance_service_url``
- ``rag_lite.enabled`` → ``settings.rag_lite_enabled``

At start, and the PII settings
------------------------------
A read that fails at start is tried again for up to ``START_READ_S`` seconds
(``load_system_settings_at_start``). The backend stores the default PII policy
when it starts, which can end after the gateway has started. The gateway does
not know its PII settings while

- the start could not read the stored settings at all, or
- the PII module is on and no stored default PII policy was read.

Meanwhile each worker reads them again (``follow_pii_settings``), and a
request with no PII policy of its own goes to local routes only, or is refused
when it has none (``GatewayService._before_pii_settings``). ASVS 5.0 V16.5.3:
fail securely.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import asyncpg
from loguru import logger

from faden_gateway.services.registry import service_registry
from faden_gateway.settings import settings

#: The default PII policy's key.
PII_DEFAULT_POLICY_KEY = "faden_gateway.pii_default_policy"
#: The PII module's own keys: applied when they are read after the start.
_PII_KEYS = frozenset({"faden_gateway.pii_enabled", "faden_gateway.pii_service_url", PII_DEFAULT_POLICY_KEY})

# Keys to load and their mapping to settings attributes.
_VALUE_KEYS: dict[str, str] = {
    "faden_gateway.pii_enabled": "pii_enabled",
    "faden_gateway.pii_service_url": "pii_service_url",
    PII_DEFAULT_POLICY_KEY: "pii_default_policy",
    "faden_gateway.mcp_enabled": "mcp_enabled",
    "faden_gateway.mcp_service_url": "mcp_service_url",
    "faden_gateway.skills_enabled": "skills_enabled",
    "faden_gateway.skills_service_url": "skills_service_url",
    "faden_gateway.provenance_enabled": "provenance_enabled",
    "faden_gateway.provenance_service_url": "provenance_service_url",
    # The Modules page switches RAG Lite on for the backend only; without
    # this the gateway never added retrieved context to a chat that asked
    # for it -- it went to the model without it, and nothing said so.
    "rag_lite.enabled": "rag_lite_enabled",
}

#: How long the start waits for a settings read that fails, for example while
#: the backend's database is still being made. The read is tried again after
#: 0.5, 1, 2, 4 ... seconds.
START_READ_S = 30.0
#: How often a worker reads its PII settings again while it does not know
#: them: after the first wait, then twice as long each time, up to the last.
#: The last stays below the ``Retry-After`` of the refusal meanwhile.
PII_READ_FIRST_S = 0.5
PII_READ_MAX_S = 5.0
#: How long one connection, one query and one close may take.
CONNECT_TIMEOUT_S = 5.0
QUERY_TIMEOUT_S = 5.0
CLOSE_TIMEOUT_S = 2.0

#: ``"read"`` once this worker has read the stored settings, ``"failed"`` when
#: its start could not, ``"unknown"`` before (a process without the lifespan).
_stored = "unknown"
#: Whether a stored default PII policy was read, whatever its value: ``{}`` is
#: an administrator's "no default".
_default_policy_read = False
#: Whether the last read failed: a failure is logged as a warning once, until a read succeeds.
_failing = False


def _reset() -> None:
    """Forget what was read (for tests)."""
    global _stored, _default_policy_read, _failing
    _stored, _default_policy_read, _failing = "unknown", False, False


def _failed(what: str, exc: BaseException) -> None:
    global _failing  # noqa: PLW0603
    message = "Settings loader: {} the backend DB — {}: {}"
    if _failing:
        logger.debug(message, what, type(exc).__name__, exc)
    else:
        _failing = True
        logger.warning(message, what, type(exc).__name__, exc)


async def _close(conn: Any) -> None:
    try:
        await asyncio.wait_for(conn.close(), CLOSE_TIMEOUT_S)
    except Exception:  # a connection that cannot be closed is dropped
        conn.terminate()


async def _read(keys: list[str]) -> list[Any] | None:
    """The stored rows for *keys*; ``None`` when the backend database cannot be read."""
    global _failing  # noqa: PLW0603
    try:
        conn = await asyncio.wait_for(
            asyncpg.connect(
                user=settings.db_user,
                password=settings.db_pass,
                host=settings.db_host,
                port=settings.db_port,
                database=settings.backend_db_base,
                timeout=CONNECT_TIMEOUT_S,
                command_timeout=QUERY_TIMEOUT_S,
            ),
            CONNECT_TIMEOUT_S + 1,
        )
    except Exception as exc:
        _failed("could not connect to", exc)
        return None

    try:
        rows = list(await asyncio.wait_for(
            conn.fetch("SELECT key, value_json FROM system_setting_value WHERE key = ANY($1::text[])", keys),
            QUERY_TIMEOUT_S,
        ))
    except Exception as exc:
        _failed("could not query", exc)
        return None
    finally:
        await _close(conn)
    if _failing:
        _failing = False
        logger.info("Settings loader: the backend DB can be read again.")
    return rows


def _apply(rows: list[Any]) -> int:
    """Set the *rows* on ``settings``; the number applied."""
    global _default_policy_read  # noqa: PLW0603
    applied = 0
    for row in rows:
        db_key: str = row["key"]
        raw_json: Any = row["value_json"]
        if db_key == PII_DEFAULT_POLICY_KEY:
            _default_policy_read = True

        # value_json is stored as {"value": <actual>} by SystemSettingsDAO
        if isinstance(raw_json, dict):
            value = raw_json.get("value", raw_json)
        elif isinstance(raw_json, str):
            # asyncpg may return JSONB as already-parsed dict; handle str fallback
            try:
                parsed = json.loads(raw_json)
                value = parsed.get("value", parsed) if isinstance(parsed, dict) else parsed
            except json.JSONDecodeError:
                value = raw_json
        else:
            value = raw_json

        attr = _VALUE_KEYS.get(db_key)
        if attr is None:
            continue
        # Skip empty/blank strings so the code-level default is preserved.
        if isinstance(value, str) and not value.strip():
            continue

        try:
            setattr(settings, attr, value)
            applied += 1
            logger.info("Settings loader: applied {} = {}", db_key, _safe_preview(value))
        except Exception as exc:
            logger.warning("Settings loader: failed to apply {} — {}", db_key, exc)

    if applied:
        logger.info("Settings loader: loaded {} setting(s) from backend DB.", applied)
    return applied


async def load_system_settings_from_backend_db() -> int:
    """Load system setting values from the backend DB.

    Returns the number of settings successfully applied: 0 also when the
    database cannot be read.
    """
    global _stored  # noqa: PLW0603
    if not settings.backend_db_base:
        return 0
    rows = await _read(list(_VALUE_KEYS))
    if rows is None:
        return 0
    _stored = "read"
    return _apply(rows)


async def load_system_settings_at_start(*, wait_s: float = START_READ_S, first_s: float = 0.5) -> int:
    """``load_system_settings_from_backend_db``, with a failed read tried again for up to *wait_s* seconds.

    A read that fails is not skipped: without it the console's stored
    settings would be missing. After *wait_s* the gateway starts with the
    settings from its environment, and ``follow_pii_settings`` reads the PII
    settings again (ASVS 5.0 V16.5.3). Returns the number of settings applied.
    """
    global _stored  # noqa: PLW0603
    if not settings.backend_db_base:
        return 0
    deadline = time.monotonic() + wait_s
    delay = first_s
    while True:
        applied = await load_system_settings_from_backend_db()
        if _stored == "read":
            return applied
        left = deadline - time.monotonic()
        if left <= 0:
            _stored = "failed"
            logger.error(
                "Settings loader: the backend database could not be read for {:.0f} s. The gateway starts "
                "with the settings from its environment. Until it has read its PII settings, requests with "
                "no PII policy of their own go to local models only, or are refused.",
                wait_s,
            )
            return 0
        await asyncio.sleep(min(delay, left))
        delay *= 2


def pii_settings_pending() -> bool:
    """Whether this worker does not know its PII settings yet (see the module's docstring)."""
    if not settings.backend_db_base:
        return False
    if _stored == "failed":
        return True
    return (
        bool(service_registry.get_url("pii"))
        and not _default_policy_read
        and not settings.pii_default_policy
    )


async def _read_pii_settings() -> None:
    """One read of what this worker does not know yet."""
    global _stored  # noqa: PLW0603
    if _stored != "failed":
        rows = await _read([PII_DEFAULT_POLICY_KEY])
        if rows:
            _apply(rows)
        return
    rows = await _read(list(_VALUE_KEYS))
    if rows is None:
        return
    _apply([row for row in rows if row["key"] in _PII_KEYS])
    _stored = "read"
    # The PII client is made for each request from the registry: the stored switch applies from now on.
    service_registry.configure("pii", enabled=settings.pii_enabled, url=settings.pii_service_url)
    later = sorted(row["key"] for row in rows if row["key"] not in _PII_KEYS)
    if later:
        logger.warning(
            "Settings loader: the stored settings were read after the start. These apply when the gateway "
            "starts again: {}",
            ", ".join(later),
        )


async def follow_pii_settings(*, first_s: float = PII_READ_FIRST_S, max_s: float = PII_READ_MAX_S) -> None:
    """While ``pii_settings_pending``, read the PII settings again, less often each time.

    Returns once they are known, or at once when they are. A failed read is
    logged and tried again; the loop ends only then, or when it is cancelled.
    """
    if not pii_settings_pending():
        return
    logger.warning(
        "The gateway does not know its PII settings yet. Requests with no PII policy of their own go to "
        "local models only, or are refused, until it does; it reads them again.",
    )
    delay = first_s
    while pii_settings_pending():
        await asyncio.sleep(delay)
        try:
            await _read_pii_settings()
        except Exception as exc:  # the loop goes on: this worker refuses until it knows
            logger.warning(
                "Settings loader: reading the PII settings failed — {}: {}", type(exc).__name__, exc,
            )
        delay = min(delay * 2, max_s)
    logger.info("Settings loader: the PII settings are known; requests to cloud models go on.")


def start_following() -> asyncio.Task[None]:
    """``follow_pii_settings`` as a task; one that ends with an error says so in the log."""
    task = asyncio.create_task(follow_pii_settings(), name="pii_settings")
    task.add_done_callback(_said_if_failed)
    return task


def _said_if_failed(task: asyncio.Task[None]) -> None:
    exc = None if task.cancelled() else task.exception()
    if exc is not None:
        # The error's type and text only: a traceback's frames could hold the database password.
        logger.error(
            "Settings loader: reading the PII settings stopped ({}: {}). This worker refuses requests to "
            "cloud models that need them until it starts again.",
            type(exc).__name__, exc,
        )


def _safe_preview(value: object) -> str:
    """Return a short preview of a value for logging."""
    s = str(value)
    if len(s) > 80:
        return s[:77] + "..."
    return s
