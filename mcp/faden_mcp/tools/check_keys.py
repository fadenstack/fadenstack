"""Check that the encryption key the MCP service holds opens what its database stores.

Run by the CLI from the MCP image, with the keys of ``.env`` in the environment::

    python -m faden_mcp.tools.check_keys

It only reads (``faden_mcp.tools.key_check`` says how). The last line it prints is JSON::

    {"ok": true, "keys": {"FADEN_MCP_ENCRYPTION_KEY": {"opened": [...], "empty": [...], "failed": [...],
     "optional_failed": [...], "not_checked": [...]}}}

or ``{"ok": false, "error": ...}`` with exit code 1 (``"refused": "<ENV_KEY>"`` beside the error when a key is
empty or a placeholder, so nothing was read). A column the database does not have yet (an older schema, run
before the upgrade migrates it) is ``not_checked``, never ``failed``. Column labels (``table.column``) only,
never a value or a key. Unlike ``rotate_keys``, an empty key is not "nothing sealed": the check cannot say the data
opens, so it fails.
"""

from __future__ import annotations

import asyncio
import json
import sys

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from faden_mcp.settings import settings
from faden_mcp.tools.key_check import check, refusal, verdict
from faden_mcp.tools.rotate_keys import targets

ENV_KEY = "FADEN_MCP_ENCRYPTION_KEY"


def _engine() -> AsyncEngine:
    return create_async_engine(str(settings.db_url))


async def run(engine: AsyncEngine | None = None) -> dict:
    """The job: refuse a key that is no key, then read. Returns the JSON document the command prints."""
    refused = refusal([
        (ENV_KEY, settings.encryption_key, True),
        (f"{ENV_KEY}_PREVIOUS", settings.encryption_key_previous, False),
    ])
    if refused:
        return refused
    own = engine is None
    engine = engine or _engine()
    try:
        keys = await check(engine, {ENV_KEY: targets(settings.encryption_key, settings.encryption_key_previous)})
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
