"""Before the server starts: the stored session secret must open with the master key, or the backend exits.

``web/lifespan.py`` (``_seed_secrets``) stops a worker whose master key does not open the stored session
secret, instead of making a new one. With several workers uvicorn starts a stopped worker again, so the
container stayed "running" and never healthy, restart count 0 (round 6, V0c). This check runs once, in the
main process, before uvicorn starts: the process exits with :data:`EXIT_CODE` and the same message, so
Docker's restart policy, ``faden status`` and ``faden doctor`` show the backend as failed.

What cannot be told here is left to the lifespan as before: no master key, no database to reach yet, no table
or no row yet (a first start). Nothing is written. It stays light, as it runs before any worker: asyncpg and
Fernet only, not the services package (whose import alone took longer than the check).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import sys

from loguru import logger

from faden_backend.settings import settings

#: The exit code of a backend whose master key does not open the stored data (EX_CONFIG).
EXIT_CODE = 78
#: The row the check opens: the session secret, sealed with ``FADEN_BACKEND_SETTINGS_MASTER_KEY``.
SECRET_ROW = "faden_backend.users_secret"  # noqa: S105 -- the name of a row, not a secret
#: How long the check may wait for the database before it leaves the question to the lifespan.
TIMEOUT_SECONDS = 10.0

MESSAGE = (
    "The backend stops: the stored session secret (faden_backend.users_secret) does not open with "
    "FADEN_BACKEND_SETTINGS_MASTER_KEY, so the stored data was sealed with another key. Put back the .env "
    "the data was sealed with (for example the .env of the backup it came from), or finish an unfinished "
    "`faden secrets rotate` (it keeps the previous key until every value is sealed with the new one). "
    "Nothing was changed."
)


def _fernet(master_key: str) -> object:
    """The Fernet ``SettingsCrypto`` derives from *master_key* (``fernet_for``: sha256, no purpose label)."""
    from cryptography.fernet import Fernet  # noqa: PLC0415

    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(master_key.encode("utf-8")).digest()))


def opens(ciphertext: str) -> bool:
    """Whether *ciphertext* opens with the master key, or the previous one while a rotation is unfinished."""
    from cryptography.fernet import MultiFernet  # noqa: PLC0415

    keys = [settings.settings_master_key]
    if settings.settings_master_key_previous and settings.settings_master_key_previous != keys[0]:
        keys.append(settings.settings_master_key_previous)
    try:
        MultiFernet([_fernet(key) for key in keys]).decrypt(ciphertext.encode("utf-8"))  # type: ignore[misc]
    except Exception:  # any failure to open is the answer
        return False
    return True


async def secret_opens() -> bool | None:
    """Whether the stored session secret opens with the master key (and the previous one, mid-rotation).

    ``None`` when it cannot be told here: no master key, the database not reachable, no table or no row yet.
    """
    if not settings.settings_master_key:
        return None
    import asyncpg  # noqa: PLC0415

    from faden_backend.services.tls import build_asyncpg_ssl  # noqa: PLC0415

    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            conn = await asyncpg.connect(
                host=settings.db_host, port=settings.db_port, user=settings.db_user,
                password=settings.db_pass, database=settings.db_base,
                ssl=build_asyncpg_ssl(settings.db_ssl_mode, settings.db_ssl_ca_bundle),
            )
            try:
                ciphertext = await conn.fetchval(
                    "SELECT ciphertext FROM system_setting_secret WHERE key = $1", SECRET_ROW,
                )
            finally:
                await conn.close()
    except Exception as exc:  # not reachable, no table: the lifespan decides, as before
        logger.info(
            "Start check: the session secret could not be read here ({}); the start goes on.",
            type(exc).__name__,
        )
        return None
    if not ciphertext:
        return None
    return opens(str(ciphertext))


def stop_unless_secret_opens() -> None:
    """Exit with :data:`EXIT_CODE` and :data:`MESSAGE` when the stored session secret does not open."""
    if asyncio.run(secret_opens()) is False:
        logger.error(MESSAGE)
        print(MESSAGE, file=sys.stderr, flush=True)  # noqa: T201 -- also when logging is not set up yet
        raise SystemExit(EXIT_CODE)
