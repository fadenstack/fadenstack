"""List, and clear for good, the stored values that no key the gateway holds opens.

Run by the CLI from the gateway image, with the keys of ``.env`` in the environment, against a database that
may be older than the image's models (it runs no migration and does not start the app)::

    python -m faden_gateway.tools.clear_unreadable
    python -m faden_gateway.tools.clear_unreadable --clear --expect '<the "unreadable" of the list>'

The list only reads. Its last line is JSON::

    {"ok": true, "unreadable": {"<ENV_KEY>": {"table.column": n}}, "how": {"table.column": "what clearing
     it does"}, "not_checked": [...], "optional": {...}, "cannot_clear": {...}}

The keys and the columns are those of ``check_keys``. ``--clear`` recounts in one transaction under row locks,
changes nothing when a count differs from ``--expect``, otherwise clears each unreadable value by the rule of
its column (``rules``) and checks the result before it commits: ``{"ok": true, "cleared": {...}}``. Any
failure is ``{"ok": false, "error": ...}`` with exit code 1 (``"refused"`` names a key that is empty or a
placeholder). Column labels and counts only, never a value or a key.
"""

from __future__ import annotations

import sys

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from faden_gateway.db.meta import meta
from faden_gateway.settings import settings
from faden_gateway.tools.check_keys import CHAT_ENV_KEY, SETTINGS_ENV_KEY
from faden_gateway.tools.key_check import (
    Rule,
    command,
    delete_row,
    execute,
    refusal,
    rules_for,
    seal_empty,
    set_null,
)
from faden_gateway.tools.key_rotation import Target
from faden_gateway.tools.rotate_keys import chat_targets, settings_targets

_EMPTY_TEXT = (
    "Seals an empty text with the current key: the column is NOT NULL, so the row stays and shows nothing "
    "where the value was."
)

#: The columns that are NOT NULL, or need more than NULL. Every other sealed column is nullable and is set to
#: NULL (``rules_for``); a NOT NULL column that is in neither is reported and never cleared.
EXPLICIT: dict[str, Rule] = {
    "llm_provider_instance.api_key_encrypted": set_null(
        "Sets the key to NULL: the provider is called without an API key until it is entered again in the "
        "backend's console (which publishes it here again).",
    ),
    "chat_project.name": seal_empty(_EMPTY_TEXT + " The project has no name until its owner names it again."),
    "chat_message.content": seal_empty(_EMPTY_TEXT + " The message reads as empty; the chat itself stays."),
    "session_summary.summary_text": seal_empty(_EMPTY_TEXT + " The chat's summary is empty."),
    "memory_fact.key": seal_empty(_EMPTY_TEXT),
    "memory_fact.value": seal_empty(_EMPTY_TEXT),
    "chat_attachment.filename": seal_empty(_EMPTY_TEXT + " The attachment has no file name."),
    "llm_gateway_governance_key.key": delete_row(
        "Deletes the row: a tenant's key for the content hashes of blocked messages is made again the "
        "next time one is needed (an empty key would hash with nothing). Hashes made with the old key can "
        "no longer be matched; nothing has to be entered.",
    ),
}


def _groups() -> dict[str, list[Target]]:
    return {
        SETTINGS_ENV_KEY: settings_targets(
            settings.settings_master_key, settings.settings_master_key_previous,
        ),
        CHAT_ENV_KEY: chat_targets(settings.encryption_key, settings.encryption_key_previous),
    }


def rules(targets: list[Target]) -> dict[str, Rule]:
    """What clearing does for each of *targets*: the explicit rule, NULL when the model allows it."""
    return rules_for(
        targets,
        lambda t: meta.tables[t.table].columns[t.column].nullable,
        EXPLICIT,
        nulled="Sets the value to NULL: it is lost and nothing makes it again (a chat's title, an error "
        "text, the evidence a grant kept, TLS material for a provider, ...).",
    )


def _engine() -> AsyncEngine:
    return create_async_engine(str(settings.db_url), hide_parameters=True)


async def run(*, clear: bool = False, expect: object = None, engine: AsyncEngine | None = None) -> dict:
    """The job: refuse a key that is no key, then list or clear. Returns the document the command prints."""
    refused = refusal([
        (SETTINGS_ENV_KEY, settings.settings_master_key, True),
        (f"{SETTINGS_ENV_KEY}_PREVIOUS", settings.settings_master_key_previous, False),
        (CHAT_ENV_KEY, settings.encryption_key, True),
        (f"{CHAT_ENV_KEY}_PREVIOUS", settings.encryption_key_previous, False),
    ])
    if refused:
        return refused
    own = engine is None
    engine = engine or _engine()
    try:
        groups = _groups()
        found = [t for targets in groups.values() for t in targets]
        return await execute(engine, groups, rules(found), clear=clear, expect=expect)
    finally:
        if own:
            await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    """Run the job as a command; the exit code says whether it succeeded."""
    return command("python -m faden_gateway.tools.clear_unreadable", __doc__, run, argv)


if __name__ == "__main__":
    sys.exit(main())
