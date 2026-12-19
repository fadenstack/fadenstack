"""Told to administrators while deployments hold settings that no administrator has approved.

A superuser's save stamps the settings only a superuser may set (``engine_guard.approve_spec``).
A deployment saved before the stamp existed, or taken over as it ran, has none. The reconciler
does not start or re-apply it; one already serving goes on serving with them, as ``degraded``
(``drivers/ray/deployment.py``, ``_observe``). The notice (``deployment_settings_unapproved``, a
warning) names each such deployment with those settings and their values, leaving out a value
that may be a secret. It stays until an administrator saves the deployment or the settings are
removed. It is a query, with nothing stored of its own; nothing is stamped at an upgrade.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from faden_backend.db.models.inference import InferenceDeployment
from faden_backend.services.extensions import AdminNotice
from faden_backend.services.inference import engine_guard

CODE = "deployment_settings_unapproved"
SEPARATOR = ", "


def _described(name: str, settings: dict[str, str | None]) -> str:
    shown = "; ".join(key if value is None else f"{key}: {value}" for key, value in settings.items())
    return f"{name} ({shown})"


async def notices(session: Any) -> list[AdminNotice]:
    """``deployment_settings_unapproved`` (a warning): each deployment with its unapproved settings."""
    rows = await session.scalars(select(InferenceDeployment).order_by(InferenceDeployment.name))
    named = []
    for deployment in rows:
        spec = deployment.spec_json if isinstance(deployment.spec_json, dict) else {}
        settings = engine_guard.unapproved_settings(spec)
        if settings:
            named.append(_described(deployment.name, settings))
    if not named:
        return []
    return [AdminNotice(code=CODE, severity="warning", params={"names": SEPARATOR.join(named)})]
