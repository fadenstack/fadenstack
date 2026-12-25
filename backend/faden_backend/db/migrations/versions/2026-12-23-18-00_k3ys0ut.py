"""No text watermark key in stored machine answers.

A cluster's description (``DESCRIBE_RAY_CLUSTER``) lists each app's engine settings as Serve runs them,
the text watermark key included, and its check of a candidate lists where the two differ, values
included. It was stored as it came: in the command's result and in its events. From this release the
key is taken out before any of that is written (``services/nodes/payload_secrets.py``,
``without_keys``). This revision does the same once for the rows already there, in
``infra_node_command.result_json`` and ``error_message``, ``infra_node_command_event.payload_json`` and
``message``, and ``infra_node_event.payload_json``:

- every ``watermark_config`` loses ``key`` and ``key_sealed``, and a check's difference at the key
  reads ``"hidden"`` on each side that had one;
- in free text (the text columns, or a field such as ``error`` or ``message``), a run of twelve or more
  digits reads ``"hidden"``, and so do the digits that open a quoted end of output
  (``(exit <code>): ``). These rules need no key;
- where this process is given the installation's keys (``FADEN_BACKEND_PROVENANCE_WATERMARK_KEYS``),
  any of them left elsewhere, as a number or in a text, reads ``"hidden"`` too.

Rows are chosen by the setting's name, by a text matching those rules, or by a key in their text.

Command payloads stay as they are: their key is sealed, and a command still to be sent needs it.
Deployment specs stay as they are too: no takeover recorded a key there (a model that ran with one was
refused), and a superuser's approval covers a spec's ``watermark_config`` with a digest that a changed
value would no longer match.

The rules are copied here, not imported, so this revision does what it did when it was written.
ASVS 5.0 V8.2.2, V14.2.6. Downgrade changes nothing: a key taken out is not put back.

Revision ID: k3ys0ut
Revises: cr3d0n3
Create Date: 2026-12-23 18:00:00
"""

import logging
import re
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH

revision = "k3ys0ut"
down_revision = "cr3d0n3"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

#: The tables and columns that can hold a machine's answer: JSON, or text.
COLUMNS = (
    ("infra_node_command", "result_json"),
    ("infra_node_command", "error_message"),
    ("infra_node_command_event", "payload_json"),
    ("infra_node_command_event", "message"),
    ("infra_node_event", "payload_json"),
)
_TEXT = {("infra_node_command", "error_message"), ("infra_node_command_event", "message")}
_BATCH = 200

_WATERMARK = "watermark_config"
_KEYS = ("key", "key_sealed")
_HIDDEN = "hidden"
_LONG = re.compile(r"\d{12,}")
_CUT = re.compile(r"(\(exit -?\d+\): )\d+")
_TEXT_FIELDS = frozenset({
    "detail", "error", "error_message", "errors", "last_error", "line", "lines", "logs", "message",
    "output", "reason", "stderr", "stdout", "token_error",
})
#: The same two text rules, as Postgres reads them: a text value anywhere in a JSON column, or a text column.
_TEXT_RULES = (r"[0-9]{12}", r"\(exit -?[0-9]+\): [0-9]")
_IN_JSON = (
    r'lax $.** ? (@.type() == "string" && '
    r'(@ like_regex "[0-9]{12}" || @ like_regex "\\(exit -?[0-9]+\\): [0-9]"))'
)


def secret_digits() -> tuple[str, ...]:
    """The installation's text watermark keys as digits, given or not with the module on now."""
    from faden_backend.settings import settings  # noqa: PLC0415

    found = []
    for part in (p.strip() for p in (settings.provenance_watermark_keys or "").split(",") if p.strip()):
        _number, _, key = part.partition(":")
        if key.strip().isdigit():
            found.append(str(int(key.strip())))
    return tuple(found)


def _without_watermark_keys(value: Any, *, watermark_config: bool = False) -> Any:
    if isinstance(value, dict):
        return {
            name: _without_watermark_keys(item, watermark_config=name == _WATERMARK)
            for name, item in value.items()
            if not watermark_config or name not in _KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_without_watermark_keys(item) for item in value]
    return value


def _hidden(rest: list[str], value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if rest:
        return _HIDDEN if rest[0] in _KEYS else value
    if isinstance(value, dict):
        return {name: item for name, item in value.items() if name not in _KEYS}
    return _HIDDEN


def _hide_in_differences(value: Any) -> Any:
    if isinstance(value, dict):
        out = {name: _hide_in_differences(item) for name, item in value.items()}
        path = out.get("path")
        if isinstance(path, str) and ("running" in out or "candidate" in out):
            segments = path.split(".")
            if _WATERMARK in segments:
                rest = segments[segments.index(_WATERMARK) + 1:]
                for side in ("running", "candidate"):
                    if side in out:
                        out[side] = _hidden(rest, out[side])
        return out
    if isinstance(value, (list, tuple)):
        return [_hide_in_differences(item) for item in value]
    return value


def _hidden_in_text(text: str, digits: tuple[str, ...], *, free: bool) -> str:
    for key in digits:
        text = text.replace(key, _HIDDEN)
    if free:
        text = _LONG.sub(_HIDDEN, _CUT.sub(rf"\g<1>{_HIDDEN}", text))
    return text


def _hidden_values(value: Any, digits: tuple[str, ...], *, text: bool) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return _HIDDEN if str(value) in digits else value
    if isinstance(value, str):
        return _hidden_in_text(value, digits, free=text)
    if isinstance(value, dict):
        return {name: _hidden_values(item, digits, text=name in _TEXT_FIELDS) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_hidden_values(item, digits, text=text) for item in value]
    return value


def without_keys(value: Any, digits: tuple[str, ...]) -> Any:
    """*value* with no watermark key in it (``payload_secrets.without_keys`` as of this revision)."""
    if not value:
        return value
    stripped = _without_watermark_keys(_hide_in_differences(value))
    return _hidden_values(stripped, digits, text=True)


def clean(bind: Any, table_name: str, column_name: str, digits: tuple[str, ...]) -> int:
    """Take the keys out of *column_name* of *table_name*; how many rows changed."""
    text = (table_name, column_name) in _TEXT
    table = sa.table(table_name, sa.column("id"), sa.column(column_name, sa.Text if text else JSONB))
    column = table.c[column_name]
    as_text = column if text else sa.cast(column, sa.Text)
    if text:
        marks = [column.op("~")(rule) for rule in _TEXT_RULES]
    else:
        marks = [as_text.like(f"%{_WATERMARK}%"),
                 sa.func.jsonb_path_exists(column, sa.cast(sa.literal(_IN_JSON), JSONPATH))]
    marks += [as_text.like(f"%{key}%") for key in digits]
    ids = [row[0] for row in bind.execute(sa.select(table.c.id).where(sa.or_(*marks)))]
    changed = 0
    for start in range(0, len(ids), _BATCH):
        rows = bind.execute(sa.select(table.c.id, column).where(table.c.id.in_(ids[start:start + _BATCH])))
        for row_id, value in rows.all():
            cleaned = without_keys(value, digits)
            if cleaned != value:
                bind.execute(sa.update(table).where(table.c.id == row_id).values({column_name: cleaned}))
                changed += 1
    return changed


def upgrade() -> None:
    """Take every text watermark key out of stored machine answers and their events."""
    bind = op.get_bind()
    digits = secret_digits()
    for table_name, column_name in COLUMNS:
        changed = clean(bind, table_name, column_name, digits)
        log.info("Watermark keys taken out of %s.%s: %d row(s).", table_name, column_name, changed)


def downgrade() -> None:
    """Nothing: a key taken out is not put back."""
