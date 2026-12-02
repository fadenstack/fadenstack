"""The key record: which keys seal this install's stored data, by fingerprint (``.faden-keys.json``).

A key that seals stored data (the settings master key, the chat key, MCP's key), the pepper the machines'
credential hashes are keyed with, an add-on's key of the same kind, and every version of the provenance hash
and watermark keys open data that no other value opens. ``.env`` is where they are kept, and every ``faden``
command that writes ``.env`` used to fill a missing key with a new random one: a line deleted by hand, an
``.env`` written anew or put back from an older backup, and the data was silently unreadable from then on.

The record lists, beside ``.env``, the name and fingerprint of each such key (the first 16 hex digits of the
SHA-256 of its value; never the value), each provenance key version (a version may be added, never changed
or removed), and the SHA-256 of the ``.env`` it was written for. It is owner-only, like ``.env``.

- **Seeded** once the key check (:mod:`faden_cli.core.key_check`) has opened the stored data with the keys in
  ``.env``: at the end of ``faden upgrade`` and ``faden deploy``, by ``faden up`` and in ``faden restore``
  before the old databases are dropped. An install without a record (every install before this release, an
  upgrade from 0.4.x without a pepper or provenance keys) keeps today's first-creation paths.
- **Kept current** by the three writers allowed to change a recorded key: ``faden secrets rotate``,
  ``provenance_keys.ensure`` when it adds a version, and ``provenance_keys.keep_after_restore``. Every other
  ``.env`` writer (:func:`faden_cli.core.env_gen.write_env_bytes`) refuses to create a key the record lists
  but ``.env`` lacks, to replace one, or to remove one, and names the backup to take ``.env`` from.
- **Stale** when its ``.env`` hash differs from ``.env``: something other than this CLI wrote ``.env`` (a
  hand edit, an older CLI's restore). The guard still applies; the next key check that opens the stored data
  writes the record again from ``.env``, and one that does not refuses.
- **In every backup** beside ``.env``, put back with it by a restore, kept and put back by a restore's
  go-back.

A value that starts with ``openbao:`` (a placeholder for a key kept in OpenBao, written by a later release)
counts as present: it is never fingerprinted, compared or replaced here.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import click

from faden_cli.core import provenance_keys
from faden_cli.core.private_files import write_durable

#: Beside ``.env``, in the install folder.
FILE = ".faden-keys.json"
FORMAT = 1
#: Hex digits of a fingerprint: 64 bits of SHA-256, enough to tell two random keys apart, not to find one.
FINGERPRINT_HEX = 16

#: The keys that seal stored data, and the pepper the machines' credential hashes are keyed with.
SEALING_KEYS: tuple[str, ...] = (
    "FADEN_BACKEND_SETTINGS_MASTER_KEY",
    "FADEN_GATEWAY_ENCRYPTION_KEY",
    "FADEN_MCP_ENCRYPTION_KEY",
)
PEPPER = "FADEN_BACKEND_CREDENTIAL_PEPPER"
#: Kept in versions; each version recorded on its own.
VERSIONED_KEYS: tuple[str, ...] = provenance_keys.VERSIONED_KEYS


class KeyRecordError(click.ClickException):
    """A write of ``.env`` that would lose a recorded key, or a record that does not read; nothing written."""


#: Whether a value stands for a key kept in OpenBao (``openbao:<path>``): present, but not here.
is_placeholder = provenance_keys.is_placeholder


def fingerprint(value: str) -> str:
    """The first :data:`FINGERPRINT_HEX` hex digits of the SHA-256 of *value*."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:FINGERPRINT_HEX]


def digest(data: bytes) -> str:
    """The SHA-256 of an ``.env``'s bytes, as the record names the ``.env`` it was written for."""
    return hashlib.sha256(data).hexdigest()


def recorded_names() -> tuple[str, ...]:
    """The single-valued keys a record lists, core's and an add-on's (``registry.extend_recorded_keys``)."""
    from faden_cli.core.registry import RECORDED_KEYS  # noqa: PLC0415 -- an add-on's keys, added at start

    core = (*SEALING_KEYS, PEPPER)
    return (*core, *(key for key in RECORDED_KEYS if key not in core))


def path_for(env_path: Path) -> Path:
    """Where the record of the ``.env`` at *env_path* is kept."""
    return Path(env_path).with_name(FILE)


def parse_env(data: bytes | str) -> dict[str, str]:
    """``KEY=VALUE`` lines of an ``.env``'s content, as ``env_gen.read_env_file`` reads them."""
    text = data.decode("utf-8") if isinstance(data, bytes) else data
    result: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        if key:
            result[key.strip()] = value.strip()
    return result


def _by_number(versions: dict[str, str]) -> dict[str, str]:
    return dict(sorted(versions.items(), key=lambda item: int(item[0])))


@dataclass
class Record:
    """The record's content: fingerprints only."""

    #: Single-valued keys, by name.
    keys: dict[str, str] = field(default_factory=dict)
    #: Versioned keys: their versions' fingerprints, by version number (as text, like JSON keys).
    versions: dict[str, dict[str, str]] = field(default_factory=dict)
    #: The SHA-256 of the ``.env`` this record was written for.
    env_sha256: str = ""
    written_at: str = ""

    def lists_keys(self) -> bool:
        """Whether the record lists any key at all."""
        return bool(self.keys) or any(self.versions.values())

    def to_bytes(self) -> bytes:
        """The record as its file holds it: JSON, keys sorted, versions by number."""
        doc = {
            "format": FORMAT,
            "written_at": self.written_at,
            "env_sha256": self.env_sha256,
            "keys": dict(sorted(self.keys.items())),
            "versions": {name: _by_number(v) for name, v in sorted(self.versions.items())},
        }
        return (json.dumps(doc, indent=2) + "\n").encode("utf-8")

    @classmethod
    def from_bytes(cls, data: bytes) -> Record:
        """The record in a file's *data*; ``ValueError`` when it is not one."""
        doc = json.loads(data.decode("utf-8"))
        if not isinstance(doc, dict) or doc.get("format") != FORMAT:
            msg = "not a key record of this format"
            raise ValueError(msg)
        keys = doc.get("keys") or {}
        versions = doc.get("versions") or {}
        if not isinstance(keys, dict) or not isinstance(versions, dict):
            msg = "keys or versions is not a mapping"
            raise ValueError(msg)
        return cls(
            keys={str(k): str(v) for k, v in keys.items()},
            versions={str(n): {str(k): str(v) for k, v in dict(vs).items()} for n, vs in versions.items()},
            env_sha256=str(doc.get("env_sha256") or ""),
            written_at=str(doc.get("written_at") or ""),
        )


def _version_fingerprints(value: str, name: str) -> dict[str, str] | None:
    """Each version of a versioned key by number, fingerprinted; ``None`` when the value does not read."""
    try:
        parsed = provenance_keys.parse_versions(value, name)
    except provenance_keys.ProvenanceKeyError:
        return None
    return {str(number): fingerprint(key) for number, key in parsed.items()}


def build(env: dict[str, str], env_bytes: bytes) -> Record:
    """A record of the keys in *env*, written for the ``.env`` whose bytes are *env_bytes*.

    An empty value, a placeholder and a versioned value that does not read are left out.
    """
    keys = {
        name: fingerprint(env[name].strip())
        for name in recorded_names()
        if env.get(name, "").strip() and not is_placeholder(env[name])
    }
    versions: dict[str, dict[str, str]] = {}
    for name in VERSIONED_KEYS:
        value = env.get(name, "").strip()
        if not value or is_placeholder(value):
            continue
        found = _version_fingerprints(value, name)
        if found:
            versions[name] = found
    return Record(keys=keys, versions=versions, env_sha256=digest(env_bytes), written_at=_now())


def load(env_path: Path) -> Record | None:
    """The record beside *env_path*; ``None`` when there is none, :class:`KeyRecordError` if unreadable."""
    path = path_for(env_path)
    if not path.is_file():
        return None
    try:
        return Record.from_bytes(path.read_bytes())
    except (OSError, ValueError, TypeError, UnicodeDecodeError) as exc:
        raise KeyRecordError(
            f"The key record {path} does not read ({exc}). Nothing was changed. Move it aside "
            f"(mv {path} {path}.broken); the next `faden up` writes it again from .env once the stored data "
            "opens with the keys there."
        ) from exc


def write(env_path: Path, record: Record) -> Path:
    """Write *record* beside *env_path*: owner-only, atomic and durable (``private_files.write_durable``)."""
    return write_durable(path_for(env_path), record.to_bytes())


def save_from_env(env_path: Path) -> Record:
    """Write the record from the ``.env`` at *env_path* as it is now: after a key check opened the data."""
    data = Path(env_path).read_bytes()
    record = build(parse_env(data), data)
    write(env_path, record)
    return record


def is_stale(env_path: Path, record: Record) -> bool:
    """Whether *record* was written for another ``.env`` than the one at *env_path* (or there is none)."""
    env_path = Path(env_path)
    if not env_path.is_file():
        return True
    return record.env_sha256 != digest(env_path.read_bytes())


def state(env_path: Path) -> str:
    """``missing``, ``fresh``, ``stale`` or ``unreadable``: for ``faden doctor`` and ``faden up``."""
    try:
        record = load(env_path)
    except KeyRecordError:
        return "unreadable"
    if record is None:
        return "missing"
    return "stale" if is_stale(env_path, record) else "fresh"


# ── The guard every other .env writer goes through ────────────────


@dataclass(frozen=True)
class Violation:
    """One recorded key a write would lose: its name and what the write would do (never a value)."""

    name: str
    #: ``create`` (the record lists it, .env lacks it), ``change``, ``remove``, ``missing`` (.env lacks it
    #: before and after the write); for a versioned key, ``change version N`` or ``remove version N``.
    what: str


def _single_violations(record: Record, current: dict[str, str], new: dict[str, str]) -> list[Violation]:
    found: list[Violation] = []
    for name in sorted(record.keys):
        before, after = current.get(name, "").strip(), new.get(name, "").strip()
        if not before and not after:
            # Gone from .env already: no write goes on as if it were not (15 V0b), until the value is put back.
            found.append(Violation(name, "missing"))
            continue
        if before == after or is_placeholder(before) or is_placeholder(after):
            continue
        found.append(Violation(name, "create" if not before else "remove" if not after else "change"))
    return found


def _version_violations(name: str, recorded: dict[str, str], before: str, after: str) -> list[Violation]:
    old = (_version_fingerprints(before, name) if before else {}) or {}
    fresh = _version_fingerprints(after, name) if after else {}
    if fresh is None:
        return [Violation(name, "change")]
    found = [
        Violation(name, f"{'remove' if number not in fresh else 'change'} version {number}")
        for number, value in _by_number(old).items()
        if fresh.get(number) != value
    ]
    found += [
        Violation(name, f"change version {number}")
        for number, value in _by_number(recorded).items()
        if number not in old and number in fresh and fresh[number] != value
    ]
    return found


def violations(record: Record, current: dict[str, str], new: dict[str, str]) -> list[Violation]:
    """What writing *new* over *current* would do to the keys *record* lists.

    A key is judged by what ``.env`` holds now, not by the record alone: a stale record whose key ``.env``
    holds another value is the key check's to judge, and a writer that leaves that value alone passes. What
    a writer may never do to a recorded key: create it where ``.env`` lacks it, replace it, remove it, or write
    ``.env`` on while it lacks it (``missing``); for a
    versioned key, remove or replace a version ``.env`` holds, or give a recorded version number another key.
    """
    found = _single_violations(record, current, new)
    for name, recorded in sorted(record.versions.items()):
        before, after = current.get(name, "").strip(), new.get(name, "").strip()
        if recorded and not before and not after:
            found.append(Violation(name, "missing"))  # gone from .env already, as for a single key
        elif before != after and not is_placeholder(before) and not is_placeholder(after):
            found += _version_violations(name, recorded, before, after)
    return found


def newest_backup(install_dir: Path) -> Path | None:
    """The newest backup in the install's own ``backups`` folder, where ``.env`` can be taken from."""
    from faden_cli.core.backup import is_backup  # noqa: PLC0415

    root = Path(install_dir) / "backups"
    try:
        found = sorted((d for d in root.iterdir() if d.is_dir() and is_backup(d)), key=lambda d: d.name)
    except OSError:
        return None
    return found[-1] if found else None


_WHAT = {
    "create": "create {name}, which the key record lists but .env lacks",
    "change": "replace {name}",
    "remove": "remove {name}",
    "missing": "go on without {name}, which the key record lists but .env lacks",
}


def refusal(env_path: Path, found: list[Violation]) -> str:
    """Why a write of ``.env`` was refused, and where to take the key from: names only, never a value."""
    parts = [_WHAT[v.what].format(name=v.name) if v.what in _WHAT else f"{v.what} of {v.name}" for v in found]
    names = sorted({v.name for v in found})
    newest = newest_backup(Path(env_path).parent)
    where = (
        f"The newest backup is {newest}: its .env.bak holds the keys as they were (an encrypted backup's "
        "opens with the recovery key, by `faden restore`)."
        if newest is not None
        else "Every backup holds .env (.env.bak)."
    )
    return (
        f"Stopped before writing .env: it would {'; '.join(parts)}. "
        f"{', '.join(names)} {'seals' if len(names) == 1 else 'seal'} stored data, and the key record "
        f"({path_for(env_path).name}, beside .env) says which value; a new one leaves that data unreadable. "
        "Nothing was changed.\n"
        "  Put the recorded value back into .env from the .env of a backup made while it was there. "
        f"{where}\n"
        "  Then run this command again (Help: Backups, The key record)."
    )


def refuse_regeneration(env_path: Path, option: str, *, instead: str) -> None:
    """Refuse an option that writes ``.env`` anew (``deploy --force-env``, ``up --env-gen``) when recorded.

    Such a write gives every key a new value: on an install whose record lists keys, the stored data would not
    open any more. *instead* says what to run instead. Raises :class:`KeyRecordError`; nothing is changed.
    """
    env_path = Path(env_path)
    record = load(env_path)
    if record is None or not record.lists_keys():
        return
    listed = ", ".join(sorted({*record.keys, *record.versions}))
    raise KeyRecordError(
        f"{option} writes .env anew, with new keys, but this install's key record ({path_for(env_path)}) "
        f"lists the keys its stored data is sealed with ({listed}): that data would not open any more. "
        "Nothing was changed.\n"
        f"  {instead}\n"
        f"  Only when the install's data is gone for good and new keys are wanted: remove "
        f"{path_for(env_path)} first (Help: Backups, The key record)."
    )


def require_recorded(env_path: Path) -> None:
    """Refuse (:class:`KeyRecordError`) while ``.env`` lacks a key the record lists; nothing is changed.

    For the writers allowed to change keys (``faden secrets rotate``), which the guard does not stop: with a
    sealing key gone from ``.env`` the install cannot start, and a rotation would make new keys and back up
    a ``.env`` without the old one before failing (15 V0b). The value comes back from a backup's ``.env``.
    """
    env_path = Path(env_path)
    record = load(env_path)
    if record is None or not record.lists_keys():
        return
    current = parse_env(env_path.read_bytes()) if env_path.is_file() else {}
    if found := [v for v in violations(record, current, current) if v.what == "missing"]:
        raise KeyRecordError(refusal(env_path, found))


def guard(env_path: Path, data: bytes) -> None:
    """Refuse (:class:`KeyRecordError`) to write *data* as the ``.env`` at *env_path* if it loses a key."""
    env_path = Path(env_path)
    record = load(env_path)
    if record is None or not record.lists_keys():
        return
    current = parse_env(env_path.read_bytes()) if env_path.is_file() else {}
    found = violations(record, current, parse_env(data))
    if found:
        raise KeyRecordError(refusal(env_path, found))


def carry(env_path: Path, before: bytes | None, after: bytes, *, keys_changed: bool) -> None:
    """After a write of ``.env`` (*before* → *after*): keep the record as fresh or as stale as it was.

    A record written for *before* is now written for *after*. One that was stale stays stale: only a key
    check that opens the stored data makes it fresh again. *keys_changed* (``faden secrets rotate``,
    ``provenance_keys.ensure``, ``keep_after_restore``): the fingerprints of the recorded keys the write
    changed are updated, and nothing else.
    """
    try:
        record = load(env_path)
    except KeyRecordError:
        return  # the guard has refused already for a writer it covers; the allowed ones leave it to the check
    if record is None:
        return
    changed = False
    if before is not None and record.env_sha256 == digest(before):
        record.env_sha256 = digest(after)
        changed = True
    if keys_changed:
        changed |= _update_fingerprints(record, parse_env(before or b""), parse_env(after))
    if changed:
        record.written_at = _now()
        write(env_path, record)


def _update_fingerprints(record: Record, old_env: dict[str, str], new_env: dict[str, str]) -> bool:
    """The recorded keys and versions a permitted writer changed, fingerprinted again; whether any was."""
    changed = False
    for name in recorded_names():
        before, after = old_env.get(name, "").strip(), new_env.get(name, "").strip()
        if before == after or not after or is_placeholder(after):
            continue
        record.keys[name] = fingerprint(after)
        changed = True
    for name in VERSIONED_KEYS:
        before, after = old_env.get(name, "").strip(), new_env.get(name, "").strip()
        if before == after or not after or is_placeholder(after):
            continue
        found = _version_fingerprints(after, name)
        if found is None:
            continue
        # A version may be added, never dropped: every recorded fingerprint stays, under the number .env gives
        # it, or under its own when .env no longer holds it.
        merged = dict(found)
        known = set(found.values())
        for number, value in record.versions.get(name, {}).items():
            if value not in known and number not in merged:
                merged[number] = value
        if merged != record.versions.get(name):
            record.versions[name] = merged
            changed = True
    return changed


def _now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")
