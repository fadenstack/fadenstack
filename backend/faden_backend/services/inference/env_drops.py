"""Names a saved cluster or deployment holds that the list no longer accepts.

A cluster's ``node_env_vars`` and a deployment's env vars are checked against
the list (``drivers/ray/runtime_env_names.py``) when they are saved. One saved
before the list existed may still hold a name it refuses. It starts without
that name, and the administrator is told: one audit event that names the names,
never their values (a value may be a secret), and a log line. The names are
noted in ``observed_status_json``, so the event comes once per change, not at
every start.
"""

from __future__ import annotations

import copy
import json
import logging
from typing import Any

from faden_backend.services.inference.drivers.ray import runtime_env_names

log = logging.getLogger(__name__)

#: ``observed_status_json`` key: the names last left out.
DROPPED_KEY = "env_dropped"
ACTION = "inference.env_dropped"


def allowed_cluster_env(env: dict[str, Any] | None) -> tuple[dict[str, str], list[str]]:
    """A cluster's ``node_env_vars`` without the names the list refuses, and those names."""
    return runtime_env_names.allowed(env), runtime_env_names.refused(env)


def allowed_spec(spec_data: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """*spec_data* without the env vars the list refuses, and their names.

    Looks where the compiler takes env vars from: ``extensions.env_vars``,
    ``extensions.runtime_env.env_vars`` and ``extensions.ray.runtime_env.env_vars``.
    """
    exts = spec_data.get("extensions")
    if not isinstance(exts, dict):
        return spec_data, []
    clean = copy.deepcopy(spec_data)
    exts = clean["extensions"]
    ray = exts.get("ray") if isinstance(exts.get("ray"), dict) else {}
    holders = [exts, exts.get("runtime_env"), ray.get("runtime_env")]
    dropped: set[str] = set()
    for holder in holders:
        if not isinstance(holder, dict) or not isinstance(holder.get("env_vars"), dict):
            continue
        refused = runtime_env_names.refused(holder["env_vars"])
        dropped.update(refused)
        holder["env_vars"] = {k: v for k, v in holder["env_vars"].items() if str(k) not in refused}
    return (clean, sorted(dropped)) if dropped else (spec_data, [])


async def note_dropped(session: Any, target: Any, *, target_type: str, names: list[str]) -> None:
    """Tell the administrator, once per change, that *target* starts without *names*."""
    names = sorted(names)
    observed = dict(target.observed_status_json or {})
    if names == list(observed.get(DROPPED_KEY) or []):
        return
    if names:
        observed[DROPPED_KEY] = names
    else:
        observed.pop(DROPPED_KEY, None)
    target.observed_status_json = observed
    if not names:
        return
    log.warning(
        "%s %s starts without %s: the list of environment variables does not accept them",
        target_type, target.id, ", ".join(names),
    )
    from faden_backend.db.dao.audit_dao import AuditDAO  # noqa: PLC0415
    from faden_backend.db.models.containers import AuditResult  # noqa: PLC0415

    try:
        await AuditDAO(session).log(
            action=ACTION,
            target_type=target_type,
            target_id=str(target.id),
            result=AuditResult.DENY,
            severity="high",
            metadata_json=json.dumps({"names": names}),
            source="system",
        )
    except Exception:  # the log line above still says it; a start does not fail on the note
        log.warning("Could not record the left-out names of %s %s", target_type, target.id, exc_info=True)
