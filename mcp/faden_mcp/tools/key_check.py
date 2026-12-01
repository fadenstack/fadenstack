"""Check that the keys a service holds open the values stored in its database (shared by ``check_keys``).

``python -m <package>.tools.check_keys`` runs it from each service's image (the CLI calls it before it trusts
a ``.env``, for example after moving keys, or when restoring one). It only reads: no lock, no write. For each
column that holds sealed values (the same targets a rotation re-seals) it takes the sealed tokens in key
order, at most ``MAX_TOKENS`` of them, and stops at the first one that opens with either key the service
holds (the current one and, while a rotation is unfinished, the previous one). Plain text is not a token and
is skipped.

A column without a token passes (``empty``), one where a token opens passes (``opened``), one whose tokens
all stay shut fails (``failed``), except a column of an ``optional`` target, which is only reported
(``optional_failed``): it is sealed by code that is not core's. The result is grouped by the ``.env`` key
that seals the column.

The same file is in the backend, gateway and MCP packages (``<package>/tools/key_check.py``): the images
share no code. It names no package, so the three copies stay byte for byte the same. Nothing here logs or
returns a value or a key, only column labels.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from cryptography.fernet import InvalidToken
from sqlalchemy import column, select, table
from sqlalchemy.ext.asyncio import AsyncEngine

from .key_rotation import FERNET_PREFIX, Target

#: Sealed values looked at per column before giving up.
MAX_TOKENS = 100
#: What a key holds in .env instead of the key itself, when the CLI keeps the key in OpenBao.
PLACEHOLDER_PREFIX = "openbao:"


def key_problem(name: str, value: str, *, required: bool = True) -> str | None:
    """Why the key *name* cannot be used (never the value), or ``None``."""
    if value.startswith(PLACEHOLDER_PREFIX):
        return f"{name} is a placeholder for a key kept in OpenBao (`openbao:...`), not a key."
    if required and not value:
        return f"{name} is empty."
    return None


def _opens(target: Target, stored: str) -> bool:
    try:
        target.scheme.either.decrypt(stored.encode("ascii"))
    except (InvalidToken, UnicodeEncodeError):
        return False
    return True


async def column_state(engine: Any, target: Target) -> str:
    """``empty``, ``opened`` or ``failed`` for one column: at most ``MAX_TOKENS`` tokens, read without locks."""
    t = table(target.table, *(column(name) for name in (*target.primary_key, target.column)))
    value = t.c[target.column]
    query = (
        select(value)
        .where(value.is_not(None), value.like(f"{FERNET_PREFIX}%"))
        .order_by(*(t.c[name] for name in target.primary_key))
        .limit(MAX_TOKENS)
    )
    async with engine.begin() as conn:
        tokens = [row[0] for row in (await conn.execute(query)).all()]
    if not tokens:
        return "empty"
    return "opened" if any(_opens(target, token) for token in tokens) else "failed"


async def check(
    engine: AsyncEngine, groups: Mapping[str, Sequence[Target]],
) -> dict[str, dict[str, list[str]]]:
    """Every column of every group, by the ``.env`` key that seals it, as labels under the state it is in."""
    result: dict[str, dict[str, list[str]]] = {}
    for env_key, targets in groups.items():
        entry: dict[str, list[str]] = {"opened": [], "empty": [], "failed": [], "optional_failed": []}
        for target in targets:
            state = await column_state(engine, target)
            if state == "failed" and target.optional:
                state = "optional_failed"
            entry[state].append(target.label)
        result[env_key] = entry
    return result


def verdict(keys: Mapping[str, Mapping[str, list[str]]]) -> dict[str, Any]:
    """The JSON document the command prints: ``ok`` unless a column failed, and which key opens what."""
    failed = {env_key: entry["failed"] for env_key, entry in keys.items() if entry["failed"]}
    outcome: dict[str, Any] = {"ok": not failed, "keys": keys}
    if failed:
        outcome["error"] = "; ".join(
            f"{env_key} does not open {', '.join(labels)}" for env_key, labels in failed.items()
        )[:500]
    return outcome
