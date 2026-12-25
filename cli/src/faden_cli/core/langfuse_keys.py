"""Langfuse's salt and encryption key: values of the install's own in place of the published ones.

An install whose ``.env`` holds the published LANGFUSE_SALT or LANGFUSE_ENCRYPTION_KEY (env_gen's
``PUBLISHED_DATA_KEYS``; ``faden secrets status`` warns about them) gets random ones at ``faden upgrade``,
once the upgrade's backup holds the old ones (ASVS 5.0 V13.3.1: no secret that the source code publishes).

* LANGFUSE_ENCRYPTION_KEY seals what Langfuse stores for its integrations: model provider keys and headers,
  PostHog, Mixpanel, blob storage, Slack and webhook secrets, single sign-on settings (read in Langfuse
  3.155.1). Langfuse writes each value as ``iv:ciphertext:tag`` in hex, AES-256-GCM under the key's 32 bytes,
  and cannot seal it again under another key. The upgrade does, with Langfuse stopped: it finds every value of
  that form in Langfuse's database, in any text, JSON or array column (the columns differ between Langfuse
  releases), opens it with the old key, seals it under the new one, and writes them all in one transaction. A
  value the old key does not open was sealed under another key. It stays as it is, and the upgrade says how
  many there are.
* LANGFUSE_SALT goes into the fast hash of Langfuse's API keys. A key whose fast hash no longer matches is
  checked once against its bcrypt hash and hashed again with the new salt (Langfuse's API key check), so the
  stack's project key keeps signing in.

``.env`` changes after the transaction. Should writing it fail, the values are sealed under the old key again.
Only an install whose ``.env`` says FADEN_BACKEND_ENVIRONMENT=production is changed: a development stack has
the published encryption key on purpose.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from faden_cli.core.env_gen import PUBLISHED_DATA_KEYS, read_env_file, set_env_values

SALT = "LANGFUSE_SALT"
KEY = "LANGFUSE_ENCRYPTION_KEY"
#: The published values, as env_gen knows them.
PUBLISHED: dict[str, str] = {name: PUBLISHED_DATA_KEYS[name] for name in (SALT, KEY)}
_IV_BYTES = 12
_TAG_BYTES = 16
#: A sealed value as Langfuse writes it: iv, ciphertext (empty for an empty text) and tag, in hex.
_SEALED = r"(?<![0-9a-f])[0-9a-f]{24}:[0-9a-f]*:[0-9a-f]{32}(?![0-9a-f])"
_SEALED_RE = re.compile(_SEALED)
#: The column types a sealed value can be in: as text, inside JSON, or in an array of texts.
_TYPES = ("text", "character varying", "json", "jsonb", "text[]", "character varying[]")


class KeysNotReplaced(RuntimeError):  # noqa: N818 -- named like env_gen's DataKeysLost
    """Langfuse's keys stay as they were; the message says why, never a key."""


@dataclass(frozen=True)
class Column:
    """A column of Langfuse's database that may hold sealed values."""

    table: str
    name: str
    type: str


@dataclass
class Sealed:
    """What one pass over Langfuse's database found and did."""

    moved: int = 0
    other: int = 0
    replacements: list[tuple[Column, str, str]] = field(default_factory=list, repr=False)


def published(env: dict[str, str]) -> list[str]:
    """The Langfuse keys in *env* that hold their published value."""
    return [name for name, value in PUBLISHED.items() if env.get(name) == value]


def new_value() -> str:
    """A random value for either key: 32 bytes in hex, as Langfuse's encryption key must be."""
    return secrets.token_hex(32)


def _opened(sealed: str, key_hex: str) -> bytes | None:
    """The bytes *sealed* holds where *key_hex* opens it, else ``None``."""
    iv, ciphertext, tag = sealed.split(":")
    try:
        return AESGCM(bytes.fromhex(key_hex)).decrypt(
            bytes.fromhex(iv), bytes.fromhex(ciphertext) + bytes.fromhex(tag), None,
        )
    except (InvalidTag, ValueError):
        return None


def _sealed(plain: bytes, key_hex: str) -> str:
    """*plain* sealed under *key_hex* the way Langfuse seals it (``iv:ciphertext:tag``, hex)."""
    iv = os.urandom(_IV_BYTES)
    out = AESGCM(bytes.fromhex(key_hex)).encrypt(iv, plain, None)
    return f"{iv.hex()}:{out[:-_TAG_BYTES].hex()}:{out[-_TAG_BYTES:].hex()}"


def open_value(sealed: str, key_hex: str) -> str | None:
    """The text *sealed* holds where *key_hex* opens it, else ``None`` (also when it holds no UTF-8 text)."""
    plain = _opened(sealed, key_hex)
    try:
        return None if plain is None else plain.decode("utf-8")
    except UnicodeDecodeError:
        return None


def seal(plain: str, key_hex: str) -> str:
    """*plain* sealed under *key_hex* the way Langfuse seals it (``iv:ciphertext:tag``, hex)."""
    return _sealed(plain.encode("utf-8"), key_hex)


def columns(db: str, docker: str = "docker") -> list[Column]:
    """The text, JSON and array columns of Langfuse's tables (schema ``public``)."""
    from faden_cli.core import restore_swap  # noqa: PLC0415

    types = ", ".join(restore_swap.literal(name) for name in _TYPES)  # constants
    sql = (
        "SELECT json_build_object('t', c.relname, 'c', a.attname, "  # noqa: S608
        "'type', format_type(a.atttypid, a.atttypmod)) "
        "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind = 'r' AND a.attnum > 0 AND NOT a.attisdropped "
        f"AND a.attgenerated = '' AND format_type(a.atttypid, NULL) IN ({types}) "
        "ORDER BY c.relname, a.attnum;"
    )
    rows = restore_swap.psql(sql, db=db, docker=docker)
    found = []
    for line in rows.splitlines():
        if line.strip():
            row = json.loads(line)
            found.append(Column(row["t"], row["c"], row["type"]))
    return found


def sealed_in(column: Column, db: str, docker: str = "docker") -> list[str]:
    """Every distinct sealed value in *column*."""
    from faden_cli.core import restore_swap  # noqa: PLC0415

    table, name = restore_swap.quote(column.table), restore_swap.quote(column.name)
    rows = restore_swap.psql(
        f"SELECT DISTINCT m[1] FROM {table}, regexp_matches({name}::text, "  # noqa: S608 -- quoted names
        f"{restore_swap.literal(_SEALED)}, 'g') AS m;",
        db=db, docker=docker,
    )
    return [line.strip() for line in rows.splitlines() if _SEALED_RE.fullmatch(line.strip())]


def survey(db: str, old_key: str, new_key: str, docker: str = "docker") -> Sealed:
    """Every value in *db* that *old_key* opens, sealed again under *new_key* and checked; writes nothing.

    Byte for byte: a value that holds no UTF-8 text is sealed again as it is, as Langfuse sealed it.
    """
    found = Sealed()
    for column in columns(db, docker):
        for value in sealed_in(column, db, docker):
            plain = _opened(value, old_key)
            if plain is None:
                found.other += 1
                continue
            again = _sealed(plain, new_key)
            if _opened(again, new_key) != plain:  # pragma: no cover -- AES-GCM round trip
                raise KeysNotReplaced("A value sealed under the new key did not open again.")
            found.replacements.append((column, value, again))
    found.moved = len(found.replacements)
    return found


def write(db: str, replacements: list[tuple[Column, str, str]], docker: str = "docker") -> None:
    """*replacements* written in one transaction: all of them, or none when one fails."""
    from faden_cli.core import restore_swap  # noqa: PLC0415

    if not replacements:
        return
    lines = ["BEGIN;"]
    for column, old, new in replacements:
        table, name = restore_swap.quote(column.table), restore_swap.quote(column.name)
        was, now = restore_swap.literal(old), restore_swap.literal(new)
        lines.append(
            f"UPDATE {table} SET {name} = replace({name}::text, {was}, {now})::{column.type} "  # noqa: S608
            f"WHERE strpos({name}::text, {was}) > 0;"
        )
    lines.append("COMMIT;")
    # One psql session with ON_ERROR_STOP: a failing statement ends it, and the transaction is rolled back.
    restore_swap.psql("\n".join(lines) + "\n", db=db, docker=docker)


def replace_keys(env_path: Path, *, docker: str = "docker") -> Sealed:
    """The published keys in *env_path* replaced; Langfuse must be stopped and Postgres running.

    :class:`KeysNotReplaced` when nothing could be changed: the database left as it was, ``.env`` too.
    """
    from faden_cli.core import restore_swap  # noqa: PLC0415
    from faden_cli.core.langfuse_db import database_of  # noqa: PLC0415

    env = read_env_file(env_path)
    names = published(env)
    new = {name: new_value() for name in names}
    done = Sealed()
    url = env.get("LANGFUSE_DATABASE_URL", "")
    db = database_of(url) if url else ""
    try:
        if KEY in new and db and db in restore_swap.databases(docker):
            done = survey(db, PUBLISHED[KEY], new[KEY], docker)
            write(db, done.replacements, docker)
    except (restore_swap.PostgresError, json.JSONDecodeError, KeyError) as exc:
        # The first line only: psql quotes the statement after it.
        why = (str(exc).splitlines() or [type(exc).__name__])[0]
        raise KeysNotReplaced(f"Langfuse's stored values could not be sealed again: {why}") from None
    try:
        set_env_values(env_path, new)
    except Exception as exc:  # noqa: BLE001 -- any failure to save the new keys puts the old seal back
        if _holds(env_path, new):
            # .env took the new keys and only a step after it failed (its key record, written next): the
            # stored values match .env as they are, and sealing them under the old key again would not.
            from faden_cli.core.console import warning  # noqa: PLC0415

            warning(f".env holds Langfuse's new keys, but a step after writing it failed ({type(exc).__name__}).")
            return done
        if done.replacements:
            back = [(column, again, value) for column, value, again in done.replacements]
            try:
                write(db, back, docker)
            except restore_swap.PostgresError:
                raise KeysNotReplaced(
                    f".env could not be written ({type(exc).__name__}), and Langfuse's stored values "
                    "could not be sealed under the old key again: put the upgrade's backup back "
                    "(faden restore)."
                ) from None
        raise KeysNotReplaced(f".env could not be written ({type(exc).__name__}).") from None
    return done


def _holds(env_path: Path, values: dict[str, str]) -> bool:
    """Whether the ``.env`` at *env_path* holds every one of *values*; ``False`` when it cannot be read."""
    try:
        env = read_env_file(env_path)
    except (OSError, UnicodeDecodeError):
        return False
    return all(env.get(name) == value for name, value in values.items())


def replace_step(ctx: object, env_path: Path, *, backed_up: bool) -> bool:
    """``faden upgrade``, before the services start on the new ``.env``: :func:`replace_keys`, said.

    Only once the upgrade's backup holds the old keys (not with ``--no-backup``). Whether the keys changed.
    """
    from faden_cli.core.compose import stop as compose_stop  # noqa: PLC0415
    from faden_cli.core.console import info, success, warning  # noqa: PLC0415
    from faden_cli.core.langfuse_db import SERVER, SERVICES, runs_on_server_database  # noqa: PLC0415

    if not env_path.exists():
        return False
    env = read_env_file(env_path)
    names = published(env)
    if not names or env.get("FADEN_BACKEND_ENVIRONMENT") != "production":
        return False
    which = " and ".join(names)
    if not backed_up:
        warning(
            f"{which} still hold Langfuse's published values. This upgrade took no backup (--no-backup), "
            "so it leaves them: run `faden upgrade` without --no-backup to replace them "
            "(Help: Rotating keys, Langfuse keys)."
        )
        return False
    if runs_on_server_database(env):
        # Its tables could not be moved into their own database (langfuse_db.move_step said why). A backup
        # leaves the server's own out, so it would not hold the stored values as the old key sealed them.
        warning(
            f"{which} still hold Langfuse's published values. Langfuse still runs on the database {SERVER}, "
            "which the upgrade's backup leaves out, so this upgrade leaves them. The next `faden upgrade` "
            "replaces them once Langfuse's tables are in their own database (Help: Backups)."
        )
        return False
    info(f"Replacing Langfuse's published {which}; the upgrade's backup holds the old values…")
    if compose_stop(ctx, services=list(SERVICES)) != 0:  # type: ignore[arg-type]
        warning(f"Langfuse could not be stopped, so {which} stay as they are. Run `faden upgrade` again.")
        return False
    try:
        done = replace_keys(env_path)
    except KeysNotReplaced as exc:
        warning(f"{exc} {which} stay as they are; the next `faden upgrade` tries again.")
        return False
    sealed = ""
    if KEY in names:
        sealed = f" {_count(done.moved, 'stored value is', 'stored values are')} sealed under the new key."
    success(f"Langfuse has its own {which} now, in .env.{sealed}")
    # The upgrade's backup is from before the change: until another backup is taken, only .env holds the keys
    # that open what is sealed now (as secret_rotation says after a rotation).
    info("No backup holds the new keys yet: once the upgrade is done, run faden backup.")
    if done.other:
        warning(
            f"{_count(done.other, 'value', 'values')} in Langfuse's database "
            f"{'was' if done.other == 1 else 'were'} sealed under an earlier key and stay unreadable. "
            "Enter those connections again in Langfuse (Help: Rotating keys, Langfuse keys)."
        )
    from faden_cli.core.backend_tool import record_event  # noqa: PLC0415

    record_event(
        "secrets.langfuse_keys", "install", "langfuse",
        metadata={"keys": names, "sealed_again": done.moved, "unreadable": done.other},
    )
    return True


def _count(n: int, one: str, many: str) -> str:
    """*n* with the word that goes with it."""
    return f"{n} {one if n == 1 else many}"
