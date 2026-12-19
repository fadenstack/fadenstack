"""Told to administrators while runtimes hold settings that keep them from starting again.

A runtime's start, restart and save check its settings (``runtime_guard.check_start``,
``LLMService._check_start``): what only an administrator may set needs an administrator's
save, and what nobody may use must go. A runtime saved before that check, or one the backend
made again on the loopback address with the command it ran (``llm/port_move.py``), runs on
with them; it does not start again until an administrator acts. The notice
(``runtime_settings_unapproved``, a warning) names each such runtime. It names no setting and
no value: an image or path may hold a credential, and the runtime's start names the settings
to whoever may start it. It is a query, with nothing stored of its own.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from faden_backend.db.models.llm import LLMRuntime
from faden_backend.services.extensions import AdminNotice
from faden_backend.services.llm import runtime_guard

CODE = "runtime_settings_unapproved"
SEPARATOR = ", "


def held_back(runtime: LLMRuntime) -> bool:
    """Whether *runtime*'s settings keep it from starting, as its own start checks them."""
    if runtime.execution_target != "node" and not runtime.container_ref:
        return False  # a remote endpoint: nothing of its own starts
    try:
        runtime_guard.check_start(runtime.provider_config, runtime.generic_config)
    except runtime_guard.RuntimeStartRefused:
        return True
    return False


async def notices(session: Any) -> list[AdminNotice]:
    """``runtime_settings_unapproved`` (a warning): the runtimes whose settings keep them from starting."""
    rows = await session.scalars(select(LLMRuntime).order_by(LLMRuntime.name))
    named = [runtime.name for runtime in rows if held_back(runtime)]
    if not named:
        return []
    return [AdminNotice(code=CODE, severity="warning", params={"names": SEPARATOR.join(named)})]
