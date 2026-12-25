"""Admin endpoints for Observability — cost dashboard + pricing editor.

Queries the gateway database (``faden_gateway``) via the secondary engine
set up in ``app.state.llm_graph_trace_session_factory``, using raw SQL
to avoid coupling with the gateway's ORM models.

No answer here names the person who made a request, and requests cannot be filtered by person
(``services/observability/service.py``).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.users import User
from faden_backend.services.observability.live import TRACE_ID, LiveTraces
from faden_backend.services.observability.pricing_service import PricingCRUDService
from faden_backend.services.observability.service import ObservabilityService
from faden_backend.services.usage import config as usage_config
from faden_backend.web.api.admin.observability.schema import (
    PaginatedRequestsDTO,
    PerformanceDTO,
    PricingCreateDTO,
    PricingEntryDTO,
    PricingUpdateDTO,
    RequestLogDTO,
    SessionCostDTO,
    SummaryDTO,
    TimeseriesBucketDTO,
    ToolCallLogDTO,
)
from faden_backend.web.api.console_sign_in import (
    MAX_UNCHECKED,
    UNCHECKED_ERRORS,
    SignInRefusedError,
    verify_sign_in,
)
from faden_backend.web.api.rbac import require_permission
from faden_backend.web.origin import origin_is_this_site

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_RANGE_DAYS = 90


# ── Dependencies ──────────────────────────────────────────────────


async def _get_gateway_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    """Yield a session against the gateway (faden_gateway) database."""
    factory = getattr(request.app.state, "llm_graph_trace_session_factory", None)
    if factory is None:
        raise HTTPException(status_code=503, detail="Gateway database not available")
    async with factory() as session:
        yield session


def _parse_range(
    start: datetime | None,
    end: datetime | None,
) -> tuple[datetime, datetime]:
    """Validate and clamp the time range."""
    now = datetime.now(timezone.utc)
    if end is None:
        end = now
    if start is None:
        start = end - timedelta(days=7)
    if (end - start).days > MAX_RANGE_DAYS:
        raise HTTPException(
            status_code=400,
            detail=f"Time range cannot exceed {MAX_RANGE_DAYS} days",
        )
    return start, end


# ── Grafana access ────────────────────────────────────────────────


@router.get("/grafana-access", status_code=204, include_in_schema=False, name="observability_grafana_access")
async def grafana_access(
    _observability: Annotated[User, Depends(require_permission("observability", "read"))],
    _logs: Annotated[User, Depends(require_permission("logs", "read"))],
    _audit: Annotated[User, Depends(require_permission("audit", "read"))],
) -> Response:
    """204 for a session that may read observability data, the logs and the audit log; else 401 or 403.

    nginx asks before every ``/grafana/`` request (``auth_request``).
    Grafana's anonymous viewer may query any data source through
    ``/grafana/api/ds/query``: every metric in Prometheus, and every line in
    Loki as it is stored, the backend's audit lines included (e-mail and IP
    address). The console's log viewer limits labels and rate and leaves the
    audit lines out for those without ``audit:read``; Grafana does none of
    that. So Grafana is for whoever may read all three, or a superuser
    (ASVS 5.0 V8.2.2: deny by default). The built-in administrator role has
    all three.
    """
    return Response(status_code=204)


@router.get("/docs-access", status_code=204, include_in_schema=False, name="observability_docs_access")
async def docs_access(
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
) -> Response:
    """204 for a console session that may read observability data; else 401 or 403.

    nginx asks before the backend's and the gateway's API docs (``/api/docs``,
    ``/api/redoc``, ``/api/openapi.json``, ``/gateway-docs/``). They list the
    routes, not the data behind them, so they need less than Grafana.
    """
    return Response(status_code=204)


# ── Summary ───────────────────────────────────────────────────────


@router.get("/summary", response_model=SummaryDTO, name="observability_summary")
async def get_summary(
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
) -> SummaryDTO:
    start, end = _parse_range(start, end)
    svc = ObservabilityService(gw)
    data = await svc.get_summary(start, end)
    return SummaryDTO(**data)


# ── Timeseries ────────────────────────────────────────────────────


@router.get(
    "/timeseries",
    response_model=list[TimeseriesBucketDTO],
    name="observability_timeseries",
)
async def get_timeseries(
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
    session: AsyncSession = Depends(get_db_session),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    granularity: str = Query(default="day"),
) -> list[TimeseriesBucketDTO]:
    """Requests, tokens, cost, errors and latency per hour, day or week; no bucket of fewer than k people."""
    start, end = _parse_range(start, end)
    svc = ObservabilityService(gw)
    rows = await svc.get_timeseries(start, end, granularity, k=(await usage_config.read(session)).k)
    return [TimeseriesBucketDTO(**r) for r in rows]


# ── Performance ───────────────────────────────────────────────────


@router.get(
    "/performance",
    response_model=PerformanceDTO,
    name="observability_performance",
)
async def get_performance(
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
) -> PerformanceDTO:
    start, end = _parse_range(start, end)
    svc = ObservabilityService(gw)
    data = await svc.get_performance(start, end)
    return PerformanceDTO(**data)


# ── Request list ──────────────────────────────────────────────────


@router.get(
    "/requests",
    response_model=PaginatedRequestsDTO,
    name="observability_requests",
)
async def list_requests(
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=500),
    model_alias: str | None = Query(default=None),
    status_code: int | None = Query(default=None),
) -> PaginatedRequestsDTO:
    start, end = _parse_range(start, end)
    svc = ObservabilityService(gw)
    data = await svc.get_requests(
        start, end, page=page, limit=limit,
        model_alias=model_alias, status_code=status_code,
    )
    return PaginatedRequestsDTO(**data)


# ── Request detail ────────────────────────────────────────────────


@router.get(
    "/requests/{request_id}",
    response_model=RequestLogDTO,
    name="observability_request_detail",
)
async def get_request_detail(
    request_id: str,
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
) -> RequestLogDTO:
    svc = ObservabilityService(gw)
    data = await svc.get_request_detail(request_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Request not found")
    return RequestLogDTO(**data)


# ── Request detail by trace_id ────────────────────────────────


@router.get(
    "/requests/by-trace/{trace_id}",
    response_model=RequestLogDTO,
    name="observability_request_by_trace",
)
async def get_request_by_trace(
    trace_id: str,
    _user: Annotated[User, Depends(require_permission("chat.debug", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
) -> RequestLogDTO:
    svc = ObservabilityService(gw)
    data = await svc.get_request_by_trace_id(trace_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Request not found for trace_id")
    return RequestLogDTO(**data)


# ── A running request's steps, live ───────────────────────────


@router.get("/live/{trace_id}", name="observability_live_trace")
async def live_trace(
    trace_id: str,
    request: Request,
    user: Annotated[User, Depends(require_permission("chat.debug", "read"))],
    db: AsyncSession = Depends(get_db_session),
) -> StreamingResponse:
    """The steps of a request while it runs, as server-sent events, for the chat's debug panel.

    The caller sees their own requests; with ``observability:read`` (the Requests tab's permission), anyone's.
    Someone else's request ends as ``not_running``, as one that runs nowhere does: the answer does not say
    which (ASVS 5.0 V8.2.2). Another site's page is refused by its ``Origin``. The caller is checked again
    every minute, as the log tail is (ASVS 5.0 V7.4.1); a check that cannot reach the database twice in a row
    ends the stream too (V16.5.3). Without Redis the live trace is not available (503).
    """
    if not TRACE_ID.fullmatch(trace_id):
        raise HTTPException(status_code=404, detail="Unknown trace")
    origin = request.headers.get("origin")
    if origin is not None and not origin_is_this_site(origin, request.headers):
        raise HTTPException(status_code=403, detail="Origin not allowed")
    live: LiveTraces | None = getattr(request.app.state, "live_traces", None)
    if live is None or not live.enabled:
        raise HTTPException(status_code=503, detail="live_unavailable")
    see_all = user.is_superuser or await RbacDAO(db).has_permission(user.id, "observability", "read")
    person = str(user.id)
    token = request.cookies.get("fapiauth")

    def may_see(event: dict[str, Any]) -> bool:
        return see_all or str(event.get("user_id")) == person

    still_allowed = _recheck(request.app.state, token, user.id)

    async def events() -> AsyncGenerator[bytes, None]:
        # Counted here, not before the response: a stream that never starts must not hold a place.
        if not live.admit(person):
            yield b"event: busy\ndata: {}\n\n"
            return
        try:
            async for kind, data in live.follow(trace_id, may_see=may_see, still_allowed=still_allowed):
                if kind == "ping":
                    yield b": ping\n\n"
                else:
                    yield f"event: {kind}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()
        finally:
            live.release(person)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def _recheck(state: Any, token: str | None, user_id: uuid.UUID) -> Callable[[], Awaitable[bool]]:
    """The recheck of an open live trace.

    A no ends the stream, and so do ``MAX_UNCHECKED`` rounds in a row that could not reach the database
    (ASVS 5.0 V16.5.3).
    """
    unchecked = 0

    async def still_allowed() -> bool:
        nonlocal unchecked
        verdict = await _may_still_watch(state.db_session_factory, token, user_id)
        if verdict is None:
            unchecked += 1
            return unchecked < MAX_UNCHECKED
        unchecked = 0
        return verdict

    return still_allowed


async def _may_still_watch(factory: Any, token: str | None, user_id: uuid.UUID) -> bool | None:
    """Whether the caller of an open live trace may still watch, by the log tail's rules.

    ``None`` when the database could not be reached (``UNCHECKED_ERRORS``): that says nothing about the
    caller, and the route allows one such round in a row. Any other error is a no.
    """
    try:
        if token:
            # The cookie must still be the caller's: a request signed in by a token can carry someone else's.
            return (await verify_sign_in(factory, token, ("chat.debug", "read"))).id == user_id
        # Signed in without the console cookie: the person and the permission, as the route checked them.
        async with factory() as session:
            person = await session.get(User, user_id)
            if person is None or not person.is_active:
                return False
            rbac = RbacDAO(session)
            return person.is_superuser or await rbac.has_permission(person.id, "chat.debug", "read")
    except SignInRefusedError:
        return False
    except UNCHECKED_ERRORS:
        logger.warning("A live trace's recheck could not reach the database", exc_info=True)
        return None
    except Exception:
        logger.warning("A live trace's recheck failed; the stream ends", exc_info=True)
        return False


# ── Tool call logs ─────────────────────────────────────────────


@router.get(
    "/requests/{request_id}/tool-calls",
    response_model=list[ToolCallLogDTO],
    name="observability_tool_calls",
)
async def get_tool_calls(
    request_id: str,
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
) -> list[ToolCallLogDTO]:
    svc = ObservabilityService(gw)
    data = await svc.get_tool_calls(request_id)
    return [ToolCallLogDTO(**row) for row in data]


# ── Session cost ──────────────────────────────────────────────────


@router.get(
    "/sessions/{session_id}",
    response_model=SessionCostDTO,
    name="observability_session_cost",
)
async def get_session_cost(
    session_id: str,
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
) -> SessionCostDTO:
    svc = ObservabilityService(gw)
    data = await svc.get_session_cost(session_id)
    return SessionCostDTO(**data)


# ── CSV export ────────────────────────────────────────────────────


@router.get("/export.csv", name="observability_export_csv")
async def export_csv(
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
    start: datetime | None = Query(default=None),
    end: datetime | None = Query(default=None),
) -> StreamingResponse:
    start, end = _parse_range(start, end)
    svc = ObservabilityService(gw)

    async def _stream():
        async for chunk in svc.export_csv(start, end):
            yield chunk

    return StreamingResponse(
        _stream(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=observability_export.csv"},
    )


# ── Model names (autocomplete) ────────────────────────────────────


@router.get(
    "/model-names",
    response_model=list[str],
    name="observability_model_names",
)
async def list_model_names(
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
    q: str = Query(default="", max_length=200),
) -> list[str]:
    svc = ObservabilityService(gw)
    return await svc.get_model_names(q)


# ── Provider names (autocomplete) ─────────────────────────────────


@router.get(
    "/provider-names",
    response_model=list[str],
    name="observability_provider_names",
)
async def list_provider_names(
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
    q: str = Query(default="", max_length=200),
) -> list[str]:
    svc = ObservabilityService(gw)
    return await svc.get_provider_names(q)


# ── Force-recalculate costs ───────────────────────────────────────


@router.post(
    "/recalculate-costs",
    name="observability_recalculate_costs",
)
async def recalculate_costs(
    _user: Annotated[User, Depends(require_permission("observability", "write"))],
    gw: AsyncSession = Depends(_get_gateway_session),
) -> dict:
    """Recalculate cost estimates for all request log rows using current pricing."""
    svc = ObservabilityService(gw)
    return await svc.recalculate_costs()


# ── Pricing CRUD ──────────────────────────────────────────────────


@router.get(
    "/pricing",
    response_model=list[PricingEntryDTO],
    name="observability_list_pricing",
)
async def list_pricing(
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
) -> list[PricingEntryDTO]:
    svc = PricingCRUDService(gw)
    rows = await svc.list_active()
    return [PricingEntryDTO(**r) for r in rows]


@router.post(
    "/pricing",
    response_model=PricingEntryDTO,
    status_code=201,
    name="observability_create_pricing",
)
async def create_pricing(
    body: PricingCreateDTO,
    _user: Annotated[User, Depends(require_permission("observability", "write"))],
    gw: AsyncSession = Depends(_get_gateway_session),
) -> PricingEntryDTO:
    svc = PricingCRUDService(gw)
    row = await svc.create(
        provider=body.provider,
        model=body.model,
        input_price_per_1k=body.input_price_per_1k,
        output_price_per_1k=body.output_price_per_1k,
        currency=body.currency,
        notes=body.notes,
    )
    return PricingEntryDTO(**row)


@router.put(
    "/pricing/{entry_id}",
    response_model=PricingEntryDTO,
    name="observability_update_pricing",
)
async def update_pricing(
    entry_id: str,
    body: PricingUpdateDTO,
    _user: Annotated[User, Depends(require_permission("observability", "write"))],
    gw: AsyncSession = Depends(_get_gateway_session),
) -> PricingEntryDTO:
    svc = PricingCRUDService(gw)
    try:
        row = await svc.update(
            entry_id=entry_id,
            input_price_per_1k=body.input_price_per_1k,
            output_price_per_1k=body.output_price_per_1k,
            currency=body.currency,
            notes=body.notes,
        )
    except ValueError:
        raise HTTPException(status_code=404, detail="Active price entry not found")
    return PricingEntryDTO(**row)


@router.delete(
    "/pricing/{entry_id}",
    status_code=204,
    name="observability_deactivate_pricing",
)
async def deactivate_pricing(
    entry_id: str,
    _user: Annotated[User, Depends(require_permission("observability", "write"))],
    gw: AsyncSession = Depends(_get_gateway_session),
) -> None:
    svc = PricingCRUDService(gw)
    try:
        await svc.deactivate(entry_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Active price entry not found")


@router.get(
    "/pricing/{provider}/{model}/history",
    response_model=list[PricingEntryDTO],
    name="observability_pricing_history",
)
async def pricing_history(
    provider: str,
    model: str,
    _user: Annotated[User, Depends(require_permission("observability", "read"))],
    gw: AsyncSession = Depends(_get_gateway_session),
) -> list[PricingEntryDTO]:
    svc = PricingCRUDService(gw)
    rows = await svc.get_history(provider, model)
    return [PricingEntryDTO(**r) for r in rows]
