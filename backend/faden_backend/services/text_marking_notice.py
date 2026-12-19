"""Told to administrators while a provider Fadenstack runs has the record "marks its text itself".

The notice code is ``upstream_mark_local``. The console offers the record only for a provider at a remote
endpoint, and the API refuses it for any other. One stored before that check still sits on the provider. The
gateway ignores it for a route Fadenstack runs (``text_receipts.upstream_mark``): only the runtime's own
watermark counts. The notice names the providers and says where to clear the record.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.llm import LLMProvider, ProviderTarget
from faden_backend.services.extensions import AdminNotice


async def notices(session: AsyncSession) -> list[AdminNotice]:
    """``upstream_mark_local`` (a warning) naming every non-remote provider with a stored ``upstream``."""
    rows = (await session.execute(
        select(LLMProvider.name, LLMProvider.text_marking).where(
            LLMProvider.target != ProviderTarget.REMOTE_ENDPOINT, LLMProvider.text_marking.is_not(None),
        ),
    )).all()
    names = sorted(name for name, marking in rows if isinstance(marking, dict) and marking.get("upstream"))
    if not names:
        return []
    return [AdminNotice(code="upstream_mark_local", severity="warning", params={"names": ", ".join(names)})]
