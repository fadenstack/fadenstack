"""Grafana, RabbitMQ's management and Langfuse's first user: a password of their own where they share one.

``faden deploy`` of 0.4.2 and 0.4.3 gave all three the console administrator's password, so ``.env`` held that
password in plain text; later installs give each one its own (core/env_gen.py; commands/deploy.py,
``langfuse_login_env``). ``faden upgrade`` gives each of them a new random password where two or more of them
are the same (ASVS 5.0 V13.2.1: a credential of its own per service, not a shared one):

* RabbitMQ, before the restart: the new password goes into ``.env``, from which the upgrade then writes
  ``definitions.json``. RabbitMQ loads that file as it starts.
* Grafana, once it runs on the new images: ``grafana cli admin reset-admin-password --password-from-stdin``.
  Grafana reads GF_SECURITY_ADMIN_PASSWORD only when it makes its database.
* Langfuse, once it runs: the first user's stored hash, where the shared password still opens it, is replaced
  by a bcrypt hash of the new one, made in the backend container. Langfuse reads LANGFUSE_INIT_USER_PASSWORD
  only when it creates the user, and keeps an existing user's password (read in its image, 22 December 2026).

Grafana's and Langfuse's new passwords go into ``.env`` each right after its own step, so ``.env`` holds every
password a service has. A step that fails leaves that service on the password it shared, and the steps are
independent: one failing does not stop the other. :data:`PENDING` lists the services still on the shared
password, so the next ``faden upgrade`` tries again even where no other key shares it any more. A password goes
to a container on stdin, never on a command line, and is never printed. Only an install whose ``.env`` says
FADEN_BACKEND_ENVIRONMENT=production is changed: a development stack gives Grafana and RabbitMQ one fixed
development password.
"""

from __future__ import annotations

import json
import secrets
import string
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from faden_cli.core.env_gen import read_env_file, rewrite_env

GRAFANA = "GRAFANA_ADMIN_PASSWORD"
RABBITMQ = "RABBITMQ_ADMIN_PASS"
LANGFUSE = "LANGFUSE_INIT_USER_PASSWORD"
#: The three passwords, and what the console calls each service.
NAMES: dict[str, str] = {GRAFANA: "Grafana", RABBITMQ: "RabbitMQ's management", LANGFUSE: "Langfuse"}
#: The keys of ``.env`` that still hold the password they shared, comma-separated: written before the restart,
#: shortened as each service gets its own, removed once all have.
PENDING = "FADEN_LOGINS_TO_SEPARATE"
_HEADER = "Passwords of their own (faden upgrade)"
#: Said when Langfuse's first user was not changed (rehash_langfuse returned False).
LANGFUSE_USER_KEPT = (
    "Langfuse's first user was not changed: it does not exist yet, or it has a password of its own. "
    "The new LANGFUSE_INIT_USER_PASSWORD in .env is only for a user Langfuse creates."
)
GRAFANA_CONTAINER = "faden-grafana"
BACKEND_CONTAINER = "faden-backend"
#: As long as the longest a new install gets (env_gen.py, deploy.py): 24 letters and digits.
LENGTH = 24
_ALPHABET = string.ascii_letters + string.digits
_TIMEOUT_S = 120

#: Run in the backend container, whose password hashing brings bcrypt: whether the old password opens the
#: stored hash, and if so a hash of the new one (Langfuse checks it with bcryptjs, which takes $2b$ hashes).
_REHASH = (
    "import bcrypt, json, sys\n"
    "d = json.load(sys.stdin)\n"
    "ok = d['hash'].startswith('$2') and bcrypt.checkpw(d['old'].encode(), d['hash'].encode())\n"
    "print(bcrypt.hashpw(d['new'].encode(), bcrypt.gensalt(12)).decode() if ok else '')\n"
)


class LoginStepFailed(RuntimeError):  # noqa: N818 -- named like env_gen's DataKeysLost
    """Grafana's or Langfuse's password could not be changed; the message says why, never a password."""


@dataclass
class Shared:
    """The keys of ``.env`` that hold one password, and the new password each gets (never in ``repr``)."""

    old: str = field(repr=False)
    new: dict[str, str] = field(repr=False)

    @property
    def keys(self) -> list[str]:
        """The keys whose password is replaced, in the order of :data:`NAMES`."""
        return [key for key in NAMES if key in self.new]

    def names(self) -> str:
        """The services, as a sentence lists them."""
        names = [NAMES[key] for key in self.keys]
        return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def new_password() -> str:
    """A random password of :data:`LENGTH` letters and digits."""
    return "".join(secrets.choice(_ALPHABET) for _ in range(LENGTH))


def _pending(env: dict[str, str]) -> list[str]:
    """The keys :data:`PENDING` lists that *env* holds a value for, in the order of :data:`NAMES`."""
    listed = {name.strip() for name in env.get(PENDING, "").split(",")}
    return [key for key in NAMES if key in listed and env.get(key)]


def shared(env: dict[str, str]) -> Shared | None:
    """Which of the three passwords in *env* are the same, each with a new one; ``None`` when none are.

    Three keys hold at most one shared value. Without two the same, the keys an earlier upgrade left on the
    shared password (:data:`PENDING`). An install that is not production is left as it is.
    """
    if env.get("FADEN_BACKEND_ENVIRONMENT") != "production":
        return None
    values = {key: env.get(key, "") for key in NAMES}
    counts = Counter(value for value in values.values() if value)
    keys = [key for key, value in values.items() if value and counts[value] > 1] or _pending(env)
    if not keys:
        return None
    return Shared(old=values[keys[0]], new={key: new_password() for key in keys})


def before_restart(env_path: Path) -> Shared | None:
    """``faden upgrade``, before ``definitions.json`` is written: RabbitMQ's new password in ``.env``.

    Returns what :func:`after_restart` finishes, or ``None`` when the three passwords are already apart.
    """
    from faden_cli.core.console import info  # noqa: PLC0415

    logins = shared(read_env_file(env_path))
    if logins is None:
        return None
    info(f"{logins.names()} share one password: this upgrade gives each a password of its own.")
    values = {RABBITMQ: logins.new[RABBITMQ]} if RABBITMQ in logins.new else {}
    later = [key for key in (GRAFANA, LANGFUSE) if key in logins.new]
    rewrite_env(
        env_path, set_values={**values, **({PENDING: ",".join(later)} if later else {})},
        remove=() if later else (PENDING,), header=_HEADER,
    )
    return logins


def after_restart(env_path: Path, logins: Shared, *, docker: str = "docker") -> bool:
    """``faden upgrade``, once the services run: Grafana's and Langfuse's new passwords; whether all are set.

    Each step on its own: its new password goes into ``.env`` as soon as the service has it, and a step that
    fails leaves that service on the shared password (listed in :data:`PENDING`), with a warning naming it.
    """
    from faden_cli.core.console import info, success, warning  # noqa: PLC0415

    later = {key: logins.new[key] for key in (GRAFANA, LANGFUSE) if key in logins.new}
    left = list(later)
    for key, password in later.items():
        try:
            if key == GRAFANA:
                reset_grafana(password, docker=docker)
            elif not rehash_langfuse(read_env_file(env_path), logins.old, password, docker=docker):
                info(LANGFUSE_USER_KEPT)
        except LoginStepFailed as exc:
            warning(
                f"{exc} {NAMES[key]} keeps the password it shared, in .env; the next `faden upgrade` tries "
                "again (Help: Upgrading, Passwords of their own)."
            )
            continue
        left.remove(key)
        # At once: the service has its new password now, and .env is where it is kept.
        rewrite_env(
            env_path, set_values={key: password, **({PENDING: ",".join(left)} if left else {})},
            remove=() if left else (PENDING,), header=_HEADER,
        )
    done = [key for key in logins.keys if key not in left]
    if done:
        _record(done)
    if left:
        return False
    success(f"{logins.names()} have passwords of their own now, in .env.")
    info(
        "Installs set up with 0.4.2 or 0.4.3 gave them the console administrator's password. If yours did, "
        "change that one in the console (My Profile, Change Password)."
    )
    return True


def reset_grafana(password: str, *, docker: str = "docker") -> None:
    """Grafana's administrator password set to *password* (on stdin), or :class:`LoginStepFailed`."""
    try:
        proc = subprocess.run(  # noqa: S603
            [docker, "exec", "-i", GRAFANA_CONTAINER, "grafana", "cli", "admin", "reset-admin-password",
             "--password-from-stdin"],
            input=password.encode("utf-8"),
            capture_output=True,
            check=False,
            timeout=_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LoginStepFailed(f"Grafana's password could not be changed: {type(exc).__name__}.") from None
    if proc.returncode != 0:
        raise LoginStepFailed(f"Grafana's password could not be changed (exit code {proc.returncode}).")


def rehash_langfuse(env: dict[str, str], old: str, new: str, *, docker: str = "docker") -> bool:
    """Langfuse's first user signs in with *new* where *old* opened it; whether its stored hash was replaced.

    No database, table or user: nothing to replace (Langfuse makes the user with ``.env``'s password). A user
    whose password *old* does not open already has one of its own. :class:`LoginStepFailed` when the database
    cannot be read or written, or the hash cannot be made.
    """
    from faden_cli.core import restore_swap  # noqa: PLC0415
    from faden_cli.core.langfuse_db import database_of  # noqa: PLC0415

    email = env.get("LANGFUSE_INIT_USER_EMAIL", "").strip().lower()
    url = env.get("LANGFUSE_DATABASE_URL", "")
    if not email or not url:
        return False
    db = database_of(url)
    who = restore_swap.literal(email)
    try:
        if db not in restore_swap.databases(docker):
            return False
        # The address is a quoted literal (restore_swap.literal); the rest is constant.
        lookup = (
            "SELECT CASE WHEN to_regclass('public.users') IS NULL THEN '0:' ELSE ("  # noqa: S608
            f"SELECT count(*) || ':' || coalesce(max(password), '') FROM users WHERE email = {who}) END;"
        )
        found = restore_swap.psql(lookup, db=db, docker=docker).strip()
        count, _, stored = found.partition(":")
        if count != "1" or not stored:
            return False
        rehashed = _rehash(old, new, stored, docker)
        if not rehashed:
            return False
        # Only the hash read above is replaced: a password changed in between is kept.
        update = (
            f"WITH changed AS (UPDATE users SET password = {restore_swap.literal(rehashed)}, "  # noqa: S608
            f"updated_at = now() WHERE email = {who} AND password = {restore_swap.literal(stored)} "
            "RETURNING 1) "
            "SELECT count(*) FROM changed;"
        )
        changed = restore_swap.psql(update, db=db, docker=docker).strip()
    except restore_swap.PostgresError as exc:
        # The first line only: psql quotes the statement after it, and that holds a hash.
        why = (str(exc).splitlines() or ["no reason given"])[0]
        raise LoginStepFailed(f"Langfuse's database could not be read or written: {why}") from None
    if changed != "1":
        raise LoginStepFailed("Langfuse's first user changed while its password was being replaced.")
    return True


def _rehash(old: str, new: str, stored: str, docker: str) -> str:
    """A hash of *new* where *old* opens *stored*, else ``""``; made in the backend container."""
    try:
        proc = subprocess.run(  # noqa: S603
            [docker, "exec", "-i", BACKEND_CONTAINER, "python", "-c", _REHASH],
            input=json.dumps({"old": old, "new": new, "hash": stored}).encode("utf-8"),
            capture_output=True,
            check=False,
            timeout=_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LoginStepFailed(f"Langfuse's new password could not be hashed: {type(exc).__name__}.") from None
    if proc.returncode != 0:
        raise LoginStepFailed(f"Langfuse's new password could not be hashed (exit code {proc.returncode}).")
    rehashed = proc.stdout.decode("utf-8", errors="replace").strip()
    if rehashed and not rehashed.startswith("$2"):
        raise LoginStepFailed("Langfuse's new password could not be hashed (no bcrypt hash came back).")
    return rehashed


def _record(keys: list[str]) -> None:
    """The change in the audit log: which keys got a password of their own, never a password."""
    from faden_cli.core.backend_tool import record_event  # noqa: PLC0415

    record_event("secrets.separate", "install", "logins", metadata={"keys": keys})
