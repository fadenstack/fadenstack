"""Check that the settings master key opens what the backend database stores.

Run by the CLI from the backend image, with the keys of ``.env`` in the environment::

    python -m faden_backend.tools.check_keys

It only reads (``faden_backend.tools.key_check`` says how). The last line it prints is JSON::

    {"ok": true, "keys": {"FADEN_BACKEND_SETTINGS_MASTER_KEY": {"opened": [...], "empty": [...],
     "failed": [...], "optional_failed": [...], "not_checked": [...]}}}

or ``{"ok": false, "error": ...}`` with exit code 1 (``"refused": "<ENV_KEY>"`` beside the error when a key is
empty or a placeholder, so nothing was read). A column the database does not have yet (an older schema, run
before the upgrade migrates it) is ``not_checked``, never ``failed``. Column labels (``table.column``) only,
never a value or a key.
"""

from __future__ import annotations

import asyncio
import json
import sys

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from faden_backend.settings import settings
from faden_backend.tools.key_check import check, refusal, verdict
from faden_backend.tools.rotate_keys import targets

ENV_KEY = "FADEN_BACKEND_SETTINGS_MASTER_KEY"


def _engine() -> AsyncEngine:
    return create_async_engine(str(settings.db_url))


async def run(engine: AsyncEngine | None = None) -> dict:
    """The job: refuse a key that is no key, then read. Returns the JSON document the command prints."""
    refused = refusal([
        (ENV_KEY, settings.settings_master_key, True),
        (f"{ENV_KEY}_PREVIOUS", settings.settings_master_key_previous, False),
    ])
    if refused:
        return refused
    own = engine is None
    engine = engine or _engine()
    try:
        keys = await check(
            engine, {ENV_KEY: targets(settings.settings_master_key, settings.settings_master_key_previous)},
        )
    finally:
        if own:
            await engine.dispose()
    return verdict(keys)


def main() -> int:
    """Run the job as a command; the exit code says whether the keys open the data."""
    try:
        outcome = asyncio.run(run())
    except Exception as exc:  # the CLI reads one JSON line, whatever went wrong
        outcome = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}
    print(json.dumps(outcome))  # noqa: T201 - the CLI reads this line
    return 0 if outcome["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
