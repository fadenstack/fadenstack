"""The keys that open content, as files compose mounts into the services, not as their environment.

``docker inspect`` shows a container's environment to anyone who may use Docker, and the console's container
pages showed it to administrators: the chat key there opened every chat. The compose file now mounts these
keys as files under ``/run/secrets`` (its ``secrets:``), where the services read them (pydantic-settings
``secrets_dir``). ``.env`` stays where they are kept and changed: every compose command the CLI runs writes
the files from it first (:meth:`ComposeContext.base_cmd`), so a key rotated, restored or set by hand reaches the
services the next time they start. The provenance engine's signing key, hash keys and watermark keys go the
same way.

The folder is the install user's only (0700); the files in it are 0644, so a service that does not run as
root can read the one it is given, while nobody else on the server reaches them. Each is rewritten in place:
a mounted file keeps showing the file it was mounted from.

A key the key record lists (one that seals stored data, and the pepper) is never written over another value its
file holds, unless ``.env`` keeps that value too (a rotation's ``..._PREVIOUS``) or a restore kept it to put it
back (:attr:`ComposeContext.kept_key_files`). The file holds the key the services last started with, and can be
its last copy: after ``.env``'s line was put back from a backup older than a rotation, or replaced with a new
value. :class:`KeyFileDiffers` names the file, and nothing is written (ASVS 5.0 V13.3.1).
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from faden_cli.core.env_gen import GATE_TOKEN_MIN, read_env_file, usable_gate_token
from faden_cli.core.private_files import private_dir, sync_dir, write_durable, write_private

FOLDER = "secrets"
#: The files, by the .env key each is written from; compose's ``secrets:`` names them.
SECRET_FILES: tuple[str, ...] = (
    "FADEN_GATEWAY_ENCRYPTION_KEY",
    "FADEN_GATEWAY_ENCRYPTION_KEY_PREVIOUS",
    "FADEN_BACKEND_SETTINGS_MASTER_KEY",
    "FADEN_BACKEND_SETTINGS_MASTER_KEY_PREVIOUS",
    "FADEN_BACKEND_CREDENTIAL_PEPPER",
    # Seals nothing, but Prometheus reads it from a file only (credentials_file).
    "FADEN_BACKEND_NATIVE_METRICS_TOKEN",
    "FADEN_MCP_ENCRYPTION_KEY",
    "FADEN_MCP_ENCRYPTION_KEY_PREVIOUS",
    # The provenance engine's signer, hash keys and text watermark keys (core/provenance_keys.py). Not
    # required: the module can be switched off; an empty file is what the services get then.
    "FADEN_PROVENANCE_SIGNING_KEY",
    "FADEN_PROVENANCE_SIGNING_CERTS",
    "FADEN_PROVENANCE_HASH_KEYS",
    "FADEN_PROVENANCE_WATERMARK_KEYS",
    # Not content keys: what Loki's and Prometheus's gates ask for (shared/gate/bearer.conf). As files, an
    # older release's .env without them still passes the compose file, and docker inspect does not show them.
    "FADEN_LOKI_TOKEN",
    "FADEN_PROMETHEUS_TOKEN",
)
#: Never empty when the services start (compose refused to start without them while they were environment).
REQUIRED: frozenset[str] = frozenset({
    "FADEN_GATEWAY_ENCRYPTION_KEY",
    "FADEN_BACKEND_SETTINGS_MASTER_KEY",
    "FADEN_BACKEND_CREDENTIAL_PEPPER",
    # Empty, the metrics port of a Mac would answer without a token.
    "FADEN_BACKEND_NATIVE_METRICS_TOKEN",
    "FADEN_MCP_ENCRYPTION_KEY",
    # A gate starts without its token never (shared/gate/run.sh); faden upgrade writes one an install lacks.
    "FADEN_LOKI_TOKEN",
    "FADEN_PROMETHEUS_TOKEN",
})
#: Who sends or checks each token (the compose file's ``secrets:``). Each reads it when it starts. Compose
#: recreates nothing for a changed file: it hashes the file's path, not its content. So a changed token is
#: noted in :data:`RECREATE` until ``faden up`` recreated these (compose.up). Till then, the old one holds.
TOKEN_USERS: dict[str, tuple[str, ...]] = {
    "FADEN_LOKI_TOKEN": ("loki-gate", "grafana", "alloy", "faden-backend", "faden-backend-worker"),
    "FADEN_PROMETHEUS_TOKEN": ("prometheus-gate", "grafana", "faden-backend"),
}
#: The services a changed token has not reached yet, one name a line (in the folder, beside the files).
RECREATE = ".recreate"
_READABLE = 0o644


class SecretFileError(RuntimeError):
    """A key's file cannot be written."""


class KeyFileDiffers(SecretFileError):  # noqa: N818 -- named like env_gen's DataKeysLost
    """A sealing key's file holds another value than ``.env``, which keeps it nowhere: nothing was written."""

    def __init__(self, folder: Path, env_file: Path, names: list[str]) -> None:
        self.names = names
        files = ", ".join(str(folder / name) for name in names)
        super().__init__(
            f"{files} {'holds' if len(names) == 1 else 'hold'} another value than {env_file} has for "
            f"{', '.join(names)}, and .env keeps that value nowhere else. Nothing was written.\n"
            "  The file holds the key the services last started with: data stored since then is sealed with it.\n"
            "  If the line in .env was put back from a backup older than a key rotation, or is a new value, copy the "
            "file's content into .env as the key's value instead.\n"
            "  If .env holds the right value and no stored data needs the file's value any more, move the file out of "
            "the folder.\n"
            "  Then run the command again (Help: Backups, The key record)."
        )


class UnusableToken(SecretFileError):  # noqa: N818 -- named like KeyFileDiffers
    """A token in ``.env`` that the gates would not start with: nothing was written."""

    def __init__(self, env_file: Path, names: list[str]) -> None:
        self.names = names
        super().__init__(
            f"{', '.join(names)} in {env_file}: a gate starts only with a token of {GATE_TOKEN_MIN} "
            "characters or more, letters, digits, - and _ only, as faden deploy writes them. "
            "Nothing was written: the running gates and services keep the token they started with."
        )


def unusable_tokens(values: Mapping[str, str]) -> list[str]:
    """The tokens in *values* a gate would not start with (gate/run.sh). An empty one is missing, not this."""
    return [
        name for name in TOKEN_USERS
        if values.get(name, "").strip() and not usable_gate_token(values[name])
    ]


def uses_secret_files(compose_files: list[Path]) -> bool:
    """Whether the compose files mount the keys as files (an older compose file passes them as environment)."""
    for path in compose_files:
        try:
            if "./secrets/FADEN_GATEWAY_ENCRYPTION_KEY" in Path(path).read_text(encoding="utf-8"):
                return True
        except OSError:
            continue
    return False


def _clear_docker_folder(path: Path) -> None:
    """Remove the empty folder Docker makes where a mounted file was missing, so the file can be written."""
    try:
        path.rmdir()
    except OSError as exc:
        raise SecretFileError(
            f"{path} is a folder, made by Docker when the file was missing; remove it "
            f"(sudo rmdir {path}) and run the command again."
        ) from exc


def _guarded() -> tuple[str, ...]:
    """The keys whose file can hold the last copy of a value stored data is sealed with: the key record's."""
    from faden_cli.core.key_record import recorded_names  # noqa: PLC0415

    return recorded_names()


def _held(path: Path) -> bytes | None:
    """What the file at *path* holds; ``None`` when there is none or it cannot be read."""
    try:
        return path.read_bytes() if path.is_file() else None
    except OSError:
        return None


def replaced(
    project_dir: Path,
    values: Mapping[str, str],
    *,
    kept: Mapping[str, str] | None = None,
    taking: Mapping[str, str] | None = None,
) -> list[str]:
    """The sealing keys whose file a write of *values* would change from one value to another that is kept nowhere.

    A value is kept when ``.env`` holds it under any name (a rotation's ``..._PREVIOUS``, the pepper that took the
    master key's value) or when it is the one *kept* lists for the key (a restore's copy). *taking* lists the
    values that may replace a file's value: a restore's backup, whose data the restore puts in.
    """
    folder = project_dir / FOLDER
    in_env = {value.strip() for value in values.values() if value.strip()}
    found: list[str] = []
    for name in _guarded():
        new = values.get(name, "").strip()
        old = (_held(folder / name) or b"").decode("utf-8", errors="replace").strip()
        if not new or not old or new == old or old in in_env:
            continue
        if (kept or {}).get(name, "").strip() == old or (taking or {}).get(name, "").strip() == new:
            continue
        found.append(name)
    return found


def check(
    project_dir: Path,
    env_file: Path,
    *,
    kept: Mapping[str, str] | None = None,
    taking: Mapping[str, str] | None = None,
) -> None:
    """Raise :class:`KeyFileDiffers` if writing the files from *env_file* would lose a sealing key's value."""
    values = read_env_file(env_file) if env_file.is_file() else {}
    if found := replaced(project_dir, values, kept=kept, taking=taking):
        raise KeyFileDiffers(project_dir / FOLDER, env_file, found)


def kept_values(project_dir: Path) -> dict[str, bytes | None]:
    """What the sealing keys' files hold now (``None``: no file), for a restore to keep and put back."""
    folder = project_dir / FOLDER
    return {name: _held(folder / name) for name in _guarded()}


def put_back(project_dir: Path, files: Mapping[str, bytes | None]) -> None:
    """Write the sealing keys' files back as :func:`kept_values` read them (a restore going back), durably."""
    folder = private_dir(project_dir / FOLDER)
    for name, data in files.items():
        path = folder / name
        if path.is_dir():
            _clear_docker_folder(path)
        if data is None:
            path.unlink(missing_ok=True)
        elif _held(path) != data:
            write_private(path, data, mode=_READABLE, durable=True)
    sync_dir(folder)


def pending_recreate(project_dir: Path) -> list[str]:
    """The services a changed token has not reached yet (:data:`TOKEN_USERS`), in the order noted."""
    data = _held(project_dir / FOLDER / RECREATE) or b""
    names = [line.strip() for line in data.decode("utf-8", errors="replace").splitlines()]
    return list(dict.fromkeys(name for name in names if name))


def _note_recreate(folder: Path, services: list[str]) -> None:
    """Note *services* before the token file changes, whole or not at all: a crash loses no name noted."""
    names = list(dict.fromkeys([*pending_recreate(folder.parent), *services]))
    write_durable(folder / RECREATE, "".join(f"{name}\n" for name in names).encode("utf-8"), mode=0o600)


def mark_recreated(project_dir: Path, services: list[str]) -> None:
    """Strike *services* from :func:`pending_recreate`: they started with the token files as they are now."""
    left = [name for name in pending_recreate(project_dir) if name not in services]
    path = project_dir / FOLDER / RECREATE
    if not left:
        path.unlink(missing_ok=True)
    else:
        write_durable(path, "".join(f"{name}\n" for name in left).encode("utf-8"), mode=0o600)


def write(project_dir: Path, env_file: Path, *, kept: Mapping[str, str] | None = None) -> list[str]:
    """Write every key's file from *env_file* into ``<project_dir>/secrets/``; the required keys .env lacks.

    A required key or one of the key record's (an add-on's too) that .env lacks keeps the file it has: it can
    be the last copy of a key whose line was lost, and an empty one would stop the service that reads it. A
    sealing key's file that holds another value, kept nowhere, stops the write before any file changes
    (:func:`check`; *kept*: what a restore keeps to put back), as does a token the gates would not start
    with. A token that replaces another notes its users for ``faden up`` to recreate (:func:`pending_recreate`).
    """
    from faden_cli.core.registry import SECRET_FILE_KEYS  # noqa: PLC0415 -- an add-on's keys, added at start

    values = read_env_file(env_file) if env_file.is_file() else {}
    if found := replaced(project_dir, values, kept=kept):
        raise KeyFileDiffers(project_dir / FOLDER, env_file, found)
    # Checked here, not by a gate that stops at once and starts again and again: compose waits for it in vain.
    if unusable := unusable_tokens(values):
        raise UnusableToken(env_file, unusable)
    folder = private_dir(project_dir / FOLDER)
    # The record's keys need not be required (an add-on's sealing key): their file can be the last copy too.
    keep_without_line = REQUIRED | set(_guarded())
    changed = False
    for name in (*SECRET_FILES, *(key for key in SECRET_FILE_KEYS if key not in SECRET_FILES)):
        path = folder / name
        if path.is_dir():
            _clear_docker_folder(path)
        data = values.get(name, "").encode("utf-8")
        current = _held(path)
        if name in keep_without_line and not data.strip() and current:
            continue
        if current != data:
            if name in TOKEN_USERS and current and current.strip():
                _note_recreate(folder, list(TOKEN_USERS[name]))
            # In place (a mounted file keeps showing the file it was mounted from), and on disk before a
            # service starts with it: the file can be a key's last copy.
            write_private(path, data, mode=_READABLE, durable=True)
            changed = True
    if changed:
        sync_dir(folder)
    return sorted(name for name in REQUIRED if not values.get(name, "").strip())
