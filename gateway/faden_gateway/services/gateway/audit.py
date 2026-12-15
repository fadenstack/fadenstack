from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.dao.gateway_dao import GatewayDAO
from faden_gateway.db.models.gateway import LLMGatewayRequestLog, LLMToolCallLog
from faden_gateway.db.storable import fitted
from faden_gateway.services.extensions import UsageRecord
from faden_gateway.services.extensions import registry as extension_registry
from faden_gateway.services.gateway import usage_hooks
from faden_gateway.services.gateway.pricing import PricingService

logger = logging.getLogger(__name__)

#: What a request's row does without when it cannot be written with it.
_DETAILS = (
    "trace_id", "session_id", "device_id", "conversation_id", "turn_id", "finish_reason", "skills_used",
    "rag_context", "price_catalog_id",
)


def _cause(exc: Exception) -> str:
    """What failed, by its type alone: a database error's text can quote the values it was given."""
    origin = getattr(exc, "orig", None)
    return type(exc).__name__ if origin is None else f"{type(exc).__name__}: {type(origin).__name__}"


class AuditService:
    """Writes gateway request logs."""

    def __init__(
        self,
        dao: GatewayDAO,
        pricing_service: PricingService | None = None,
    ) -> None:
        self.dao = dao
        self.pricing_service = pricing_service

    async def log(
        self,
        *,
        request_id: str,
        trace_id: str | None,
        tenant_id: str,
        user_id: str,
        model_alias: str | None,
        provider_instance_id: str | None,
        endpoint: str,
        status_code: int,
        latency_ms: int,
        ttft_ms: int | None,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        total_tokens: int | None,
        error_code: str | None,
        stream: bool | None = None,
        cached_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        reasoning_tokens: int | None = None,
        usage_source: str | None = None,
        estimated_tokens: int = 0,
        provider_name: str | None = None,
        session_id: str | None = None,
        finish_reason: str | None = None,
        retry_count: int | None = None,
        skills_used: list[dict] | None = None,
        rag_context: dict | None = None,
        mcp_tool_call_count: int | None = None,
        mcp_tool_loop_iterations: int | None = None,
        pii_pictures_unchecked: int | None = None,
        steps: list[dict] | None = None,
        group_id: str | None = None,
        group_path: tuple[str, ...] = (),
        project_id: str | None = None,
        tool_calls: list[dict] | None = None,
        agent_id: str | None = None,
        device_id: str | None = None,
        conversation_id: str | None = None,
        turn_id: str | None = None,
        reservation_id: str | None = None,
        admitted: bool = False,
        refused: bool = False,
    ) -> None:
        """Persist one request log row with optional cost estimation.

        Every value is fitted to its column first (``db/storable.py``). A row that fails all the same is
        written again on a session of its own (:meth:`_write_apart`).

        Then, in the background, the extensions' usage listeners hear of it (``UsageRecord``, with
        *estimated_tokens*: what admission reserved for the request, *reservation_id*: the gateway's own id
        its admission checks saw, *admitted*: whether the caps and the checks let it in), also when no row
        could be written. *refused*: a cap or an admission check refused it (the row's ``refused``, which the
        rollups count).
        """
        parsed_provider_id: uuid.UUID | None = None
        if provider_instance_id:
            parsed_provider_id = uuid.UUID(provider_instance_id)

        fields = fitted(LLMGatewayRequestLog, {
            "request_id": request_id,
            "trace_id": trace_id,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "model_alias": model_alias,
            "provider_instance_id": parsed_provider_id,
            "endpoint": endpoint,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "ttft_ms": ttft_ms,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "error_code": error_code,
            "refused": refused,
            "stream": stream,
            "cached_tokens": cached_tokens,
            "cache_write_tokens": cache_write_tokens,
            "reasoning_tokens": reasoning_tokens,
            "usage_source": usage_source,
            "session_id": session_id,
            "finish_reason": finish_reason,
            "retry_count": retry_count,
            "skills_used": skills_used,
            "rag_context": rag_context,
            "mcp_tool_call_count": mcp_tool_call_count,
            "mcp_tool_loop_iterations": mcp_tool_loop_iterations,
            "pii_pictures_unchecked": pii_pictures_unchecked,
            "steps": steps,
            "group_id": group_id,
            # The team's path at the time of use; none without a team.
            "group_path": list(group_path) if group_id and group_path else None,
            "project_id": project_id,
            "agent_id": agent_id,
            "device_id": device_id,
            "conversation_id": conversation_id,
            "turn_id": turn_id,
        })
        request_id = fields["request_id"]
        calls = [fitted(LLMToolCallLog, {**call, "request_id": request_id}) for call in tool_calls or ()]

        # Compute cost estimate if pricing service is available
        estimated_input_cost = None
        estimated_output_cost = None
        estimated_total_cost = None
        currency: str | None = None
        price_catalog_id: uuid.UUID | None = None
        cost_estimate_status: str | None = None

        if self.pricing_service is not None:
            estimate = self.pricing_service.compute_cost(
                provider_name=provider_name,
                model_alias=fields["model_alias"],
                prompt_tokens=fields["prompt_tokens"],
                completion_tokens=fields["completion_tokens"],
                cached_tokens=fields["cached_tokens"],
            )
            estimated_input_cost = estimate.estimated_input_cost
            estimated_output_cost = estimate.estimated_output_cost
            estimated_total_cost = estimate.estimated_total_cost
            currency = estimate.currency
            price_catalog_id = estimate.price_catalog_id
            cost_estimate_status = estimate.status

        fields.update(
            estimated_input_cost=estimated_input_cost,
            estimated_output_cost=estimated_output_cost,
            estimated_total_cost=estimated_total_cost,
            currency=currency,
            price_catalog_id=price_catalog_id,
            cost_estimate_status=cost_estimate_status,
        )
        try:
            await self._write(self.dao, fields, calls)
        except Exception as exc:
            logger.warning("The log row of %s failed (%s); writing it apart", request_id, _cause(exc))
            await self._write_apart(fields, calls)
        finally:
            listeners = extension_registry.usage_listeners
            if listeners:
                priced = estimated_total_cost is not None or price_catalog_id is not None
                usage_hooks.notify(listeners, UsageRecord(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    group_id=group_id,
                    project_id=project_id,
                    agent_id=agent_id,
                    model_alias=fields["model_alias"],
                    provider_instance_id=provider_instance_id,
                    request_id=request_id,
                    status_code=status_code,
                    input_tokens=fields["prompt_tokens"] or 0,
                    cached_input_tokens=fields["cached_tokens"] or 0,
                    output_tokens=fields["completion_tokens"] or 0,
                    reasoning_tokens=fields["reasoning_tokens"] or 0,
                    cost=Decimal(str(estimated_total_cost)) if estimated_total_cost is not None else None,
                    currency=currency if priced else None,
                    estimated_tokens=estimated_tokens,
                    created_at=datetime.now(timezone.utc),
                    group_path=tuple(group_path) if group_id else (),
                    reservation_id=reservation_id or uuid.uuid4().hex,
                    admitted=admitted,
                ))

    @staticmethod
    async def _write(dao: GatewayDAO, fields: dict[str, Any], calls: Sequence[dict[str, Any]]) -> None:
        """The request's row, then its tool calls': each can fail without undoing what was written before it.

        A session may hold the request's other work, such as its decision records and its chat's messages:
        then each step is a savepoint, and the session's owner commits. On one with nothing open, each step is
        a transaction and is committed here.
        """
        session = dao.session
        step = session.begin_nested if session.in_transaction() else session.begin
        async with step():
            row_id = (await dao.insert_request_log(**fields)).id
        if not calls:
            return
        request_id = fields["request_id"]
        try:
            async with step():
                await dao.insert_tool_call_logs(
                    request_log_id=row_id, request_id=request_id, tool_calls=list(calls),
                )
        except Exception as exc:
            logger.warning("Failed to persist tool call logs for %s (%s)", request_id, _cause(exc))

    async def _write_apart(self, fields: dict[str, Any], calls: Sequence[dict[str, Any]]) -> None:
        """The request's row on a session of its own; as a last resort without its ``_DETAILS``.

        For a row the request's session did not take: an earlier statement of the request had failed on it, or
        the row itself did.
        """
        async with AsyncSession(self.dao.session.bind, expire_on_commit=False) as own:
            dao = GatewayDAO(own)
            try:
                await self._write(dao, fields, calls)
            except Exception as exc:
                logger.warning(
                    "The log row of %s is written without details (%s)", fields["request_id"], _cause(exc),
                )
                await self._write(dao, {**fields, **dict.fromkeys(_DETAILS)}, calls)
