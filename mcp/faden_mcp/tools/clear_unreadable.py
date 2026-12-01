"""List, and clear for good, the stored values that the MCP encryption key does not open.

Run by the CLI from the MCP image, with the keys of ``.env`` in the environment, against a database that may
be older than the image's models (it runs no migration and does not start the app)::

    python -m faden_mcp.tools.clear_unreadable
    python -m faden_mcp.tools.clear_unreadable --clear --expect '<the "unreadable" of the list>'

The list only reads. Its last line is JSON::

    {"ok": true, "unreadable": {"FADEN_MCP_ENCRYPTION_KEY": {"table.column": n}},
     "how": {"table.column": "what clearing it does"}, "not_checked": [...], "optional": {...},
     "cannot_clear": {...}}

``--clear`` recounts in one transaction under row locks, changes nothing when a count differs from
``--expect``, otherwise clears each unreadable value by the rule of its column (``rules``) and checks the
result before it commits: ``{"ok": true, "cleared": {...}}``. Any failure is ``{"ok": false, "error": ...}``
with exit code 1 (``"refused"`` names a key that is empty or a placeholder). Column labels and counts only,
never a value or a key.
"""

from __future__ import annotations

import sys

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from faden_mcp.db.models.mcp import Base
from faden_mcp.settings import settings
from faden_mcp.tools.check_keys import ENV_KEY
from faden_mcp.tools.key_check import Rule, command, execute, refusal, rules_for, set_null
from faden_mcp.tools.key_rotation import Target
from faden_mcp.tools.rotate_keys import targets

#: Both sealed columns are nullable and read as "none" when NULL (``connection_manager``), so every column is
#: set to NULL (``rules_for``). A NOT NULL column added later is reported and never cleared.
EXPLICIT: dict[str, Rule] = {
    "mcp_servers.headers_json_encrypted": set_null(
        "Sets the server's headers to NULL: it is called without them (bearer tokens, API keys) until they "
        "are entered again on the server in the console.",
    ),
    "mcp_servers.env_json_encrypted": set_null(
        "Sets the server's environment to NULL: a server started from a command runs without it (tokens, API "
        "keys) until it is entered again on the server in the console.",
    ),
}


def rules(found: list[Target]) -> dict[str, Rule]:
    """What clearing does for each of *found*."""
    return rules_for(found, lambda t: Base.metadata.tables[t.table].columns[t.column].nullable, EXPLICIT)


def _engine() -> AsyncEngine:
    return create_async_engine(str(settings.db_url), hide_parameters=True)


async def run(*, clear: bool = False, expect: object = None, engine: AsyncEngine | None = None) -> dict:
    """The job: refuse a key that is no key, then list or clear. Returns the document the command prints."""
    refused = refusal([
        (ENV_KEY, settings.encryption_key, True),
        (f"{ENV_KEY}_PREVIOUS", settings.encryption_key_previous, False),
    ])
    if refused:
        return refused
    own = engine is None
    engine = engine or _engine()
    try:
        found = targets(settings.encryption_key, settings.encryption_key_previous)
        return await execute(engine, {ENV_KEY: found}, rules(found), clear=clear, expect=expect)
    finally:
        if own:
            await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    """Run the job as a command; the exit code says whether it succeeded."""
    return command("python -m faden_mcp.tools.clear_unreadable", __doc__, run, argv)


if __name__ == "__main__":
    sys.exit(main())
