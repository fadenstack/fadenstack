"""Values from outside, made to fit the columns that keep them.

A client names its model and its session, a model the tools it calls, a tool's server the text of its error.
PostgreSQL refuses a text longer than its column and one with U+0000, and half a character (a lone surrogate)
cannot be written as UTF-8 at all. The rows of the request log and the decision records are fitted here first
(ASVS 5.0 V16.4.1: a log encodes what it is given).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from sqlalchemy import Integer, String

from faden_gateway.db.base import Base

logger = logging.getLogger(__name__)

#: Ids are kept whole or left out: one cut short could be another's. The columns allow none.
_IDS = frozenset({
    "agent_id", "conversation_id", "device_id", "group_id", "project_id", "session_id", "trace_id", "turn_id",
})
_INTEGER_MAX = 2**31 - 1


def whole_characters(text: str) -> str:
    """*text* with half a character (a lone surrogate) as U+FFFD, as a browser or .NET encodes it to UTF-8.

    JSON may name half a character (half of an emoji's pair). Python keeps it in a string and then refuses
    to encode it.
    """
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def storable(text: str, chars: int | None = None) -> str:
    """*text* as PostgreSQL takes it: whole characters, no U+0000, at most *chars* long (a cut ends in …)."""
    text = whole_characters(text).replace("\x00", "\ufffd")
    return text if chars is None or len(text) <= chars else f"{text[:chars - 1]}…"


def fitted(model: type[Base], values: Mapping[str, Any]) -> dict[str, Any]:
    """*values* for a row of *model*, each as its column can hold it; a name that is no column stays as it is.

    A text is made :func:`storable`, an id (``_IDS``) that does not fit is left out, and a count beyond the
    column's range is its highest or lowest value. The server's log names the columns that had to change, so a
    missing or shortened value can be explained; never the value (ASVS 5.0 V16.2.5).
    """
    columns = model.__table__.columns
    kept = {name: _fit(name, columns[name].type, value) if name in columns else value
            for name, value in values.items()}
    changed = [name for name, value in values.items() if kept[name] != value]
    if changed:
        logger.warning(
            "%s, request %s: left out %s; shortened or cleaned %s",
            model.__tablename__, kept.get("request_id"),
            ", ".join(name for name in changed if kept[name] is None) or "nothing",
            ", ".join(name for name in changed if kept[name] is not None) or "nothing",
        )
    return kept


def _fit(name: str, kind: Any, value: Any) -> Any:
    if isinstance(value, str):
        kept = storable(value, kind.length if isinstance(kind, String) else None)
        return None if name in _IDS and kept != value else kept
    if isinstance(kind, Integer) and isinstance(value, int):
        return max(-_INTEGER_MAX - 1, min(value, _INTEGER_MAX))
    return value
