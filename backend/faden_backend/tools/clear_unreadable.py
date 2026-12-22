"""List, and clear for good, the stored values that no key the backend holds opens.

Run by the CLI from the backend image, with the keys of ``.env`` in the environment, against a database that
may be older than the image's models (it runs no migration and does not start the app)::

    python -m faden_backend.tools.clear_unreadable
    python -m faden_backend.tools.clear_unreadable --clear --expect '<the "unreadable" of the list>'

The list only reads. Its last line is JSON::

    {"ok": true, "unreadable": {"FADEN_BACKEND_SETTINGS_MASTER_KEY": {"table.column": n}},
     "how": {"table.column": "what clearing it does"}, "not_checked": [...], "optional": {...},
     "cannot_clear": {...}}

``--clear`` recounts in one transaction under row locks, changes nothing when a count differs from
``--expect``, otherwise clears each unreadable value by the rule of its column (``RULES``) and checks the
result before it commits: ``{"ok": true, "cleared": {...same shape...}}``. Any failure is
``{"ok": false, "error": ...}`` with exit code 1 (``"refused"`` names a key that is empty or a placeholder).
Column labels and counts only, never a value or a key.
"""

from __future__ import annotations

import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from faden_backend.settings import settings
from faden_backend.tools.check_keys import ENV_KEY
from faden_backend.tools.key_check import (
    Rule,
    column_exists,
    command,
    delete_row,
    execute,
    refusal,
    set_null,
)
from faden_backend.tools.rotate_keys import targets

#: The Ray cluster tokens are rows of ``system_setting_secret`` under this prefix, then the control plane's
#: ``credential_ref``.
RAY_TOKEN_PREFIX = "inference.ray_cluster_token/"  # noqa: S105 - a key prefix, not a password


async def _forget_ray_reference(conn: AsyncConnection, key: tuple) -> None:
    """A control plane whose token is gone must not keep pointing at it: the reconciler mints a new one."""
    name = str(key[0])
    if not name.startswith(RAY_TOKEN_PREFIX):
        return
    if not await column_exists(conn, "inference_control_planes", "credential_ref"):
        return
    await conn.execute(
        text("UPDATE inference_control_planes SET credential_ref = NULL WHERE credential_ref = :ref"),
        {"ref": name.removeprefix(RAY_TOKEN_PREFIX)},
    )


#: What clearing does, per column. Every column ``targets`` lists has one; the tests keep it so.
RULES: dict[str, Rule] = {
    "system_setting_secret.ciphertext": delete_row(
        "Deletes the row: the setting goes back to unset. The sign-in secrets (faden_backend.users_secret, "
        "faden_gateway.jwt_secret) are made again at the next start of the backend, which signs everyone out "
        "and ends the API tokens signed with the old secret. A service token or password the console stored "
        "(Langfuse keys, the Redis, Postgres and Grafana passwords, the MCP, skills and provenance tokens) "
        "falls back to its .env value, or its default, until it is entered in the console again. The Hugging "
        "Face token and an uploaded TLS certificate and key must be entered or uploaded again. A Ray cluster "
        "token is made again by the next reconcile of its cluster, which has to be restarted to take it.",
        after=_forget_ray_reference,
    ),
    "llm_providers.api_key_encrypted": set_null(
        "Sets the key to NULL: the provider has no API key until it is entered again in the console "
        "(which also publishes it to the gateway).",
    ),
    "machine_ca.key_sealed": delete_row(
        "Deletes the CA's row, and with it the gateway's client certificate and the machines' certificate "
        "records that hang from it. The backend makes a new CA at its next start (or the next hourly pass) "
        "and issues the gateway's certificate again; machines fetch new certificates within a minute and "
        "nothing has to be entered. Model traffic over TLS is interrupted until they have.",
        cascades=("machine_tls_client.key_sealed",),
    ),
    "machine_tls_client.key_sealed": delete_row(
        "Deletes the gateway's client certificate: the backend issues it again at its next start (or the "
        "next hourly pass) from the CA; nothing has to be entered.",
    ),
    "ray_cluster_ca.key_sealed": delete_row(
        "Deletes the cluster's Ray CA: a new one is made when its next node asks for a certificate. A "
        "running Ray cluster keeps the old certificates and has to be restarted to join on the new CA; "
        "nothing has to be entered.",
    ),
}


def _engine() -> AsyncEngine:
    return create_async_engine(str(settings.db_url), hide_parameters=True)


async def run(*, clear: bool = False, expect: object = None, engine: AsyncEngine | None = None) -> dict:
    """The job: refuse a key that is no key, then list or clear. Returns the document the command prints."""
    refused = refusal([
        (ENV_KEY, settings.settings_master_key, True),
        (f"{ENV_KEY}_PREVIOUS", settings.settings_master_key_previous, False),
    ])
    if refused:
        return refused
    own = engine is None
    engine = engine or _engine()
    try:
        return await execute(
            engine,
            {ENV_KEY: targets(settings.settings_master_key, settings.settings_master_key_previous)},
            RULES,
            clear=clear,
            expect=expect,
        )
    finally:
        if own:
            await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    """Run the job as a command; the exit code says whether it succeeded."""
    return command("python -m faden_backend.tools.clear_unreadable", __doc__, run, argv)


if __name__ == "__main__":
    sys.exit(main())
