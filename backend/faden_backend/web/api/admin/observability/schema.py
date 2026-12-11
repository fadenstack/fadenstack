"""Pydantic schemas for the observability admin API."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    ValidationError,
    ValidatorFunctionWrapHandler,
    field_validator,
)

logger = logging.getLogger(__name__)


# ── Summary ───────────────────────────────────────────────────────


class ProviderBreakdownDTO(BaseModel):
    provider_instance_id: str
    total_requests: int = 0
    total_tokens: int = 0
    estimated_total_cost: Decimal | None = None


class ModelBreakdownDTO(BaseModel):
    model_alias: str
    total_requests: int = 0
    total_tokens: int = 0
    estimated_total_cost: Decimal | None = None


class SummaryDTO(BaseModel):
    """Totals, by provider and by model; never by person (no rankings of people, M11)."""

    total_requests: int = 0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_tokens: int = 0
    estimated_total_cost: Decimal | None = None
    error_count: int = 0
    avg_latency_ms: float | None = None
    by_provider: list[ProviderBreakdownDTO] = Field(default_factory=list)
    by_model: list[ModelBreakdownDTO] = Field(default_factory=list)


# ── Timeseries ────────────────────────────────────────────────────


class TimeseriesBucketDTO(BaseModel):
    """One bucket; one of fewer than k people (or its complement) is ``suppressed``, figures ``None``."""

    bucket: datetime
    total_requests: int | None = 0
    total_tokens: int | None = 0
    estimated_total_cost: Decimal | None = None
    error_count: int | None = 0
    avg_latency_ms: float | None = None
    suppressed: bool = False


# ── Performance ───────────────────────────────────────────────────


class PerformanceDTO(BaseModel):
    p50_latency_ms: float | None = None
    p95_latency_ms: float | None = None
    p99_latency_ms: float | None = None
    p50_ttft_ms: float | None = None
    p95_ttft_ms: float | None = None
    p99_ttft_ms: float | None = None
    avg_latency_ms: float | None = None
    total_requests: int = 0
    error_count: int = 0
    error_rate: float | None = None


# ── Request list / detail ─────────────────────────────────────────


#: What a step's attribute may hold: a number, a flag, or a short name.
StepValue = StrictBool | StrictInt | StrictFloat | Annotated[str, Field(max_length=128)]


class TraceStepDTO(BaseModel):
    """One step of a request as the gateway recorded it (``gateway/.../services/gateway/trace_steps.py``).

    Read from the gateway's table and checked again here against the step contract (ASVS 5.0 V2.2.1):
    known fields only, bounded lengths, and attribute values that are numbers, flags or short names.
    """

    model_config = ConfigDict(extra="ignore")

    id: str = Field(max_length=32)
    kind: str = Field(max_length=64, pattern=r"^[a-z0-9_.]+$")
    status: Literal["running", "ok", "error", "skipped"]
    parent_id: str | None = Field(default=None, max_length=32)
    started_ms: int | None = Field(default=None, ge=0)
    duration_ms: int | None = Field(default=None, ge=0)
    label: str | None = Field(default=None, max_length=128)
    attrs: dict[str, StepValue] | None = None
    reason: str | None = Field(default=None, max_length=64, pattern=r"^[a-z0-9_.]+$")


class RequestLogDTO(BaseModel):
    id: str
    request_id: str
    trace_id: str | None = None
    tenant_id: str
    #: ``None`` unless it is the caller's own request, or person-level reporting is on and the caller is a
    #: usage auditor who gave a reason (recorded as ``usage.people.view``).
    user_id: str | None = None
    model_alias: str | None = None
    provider_instance_id: str | None = None
    endpoint: str
    status_code: int
    latency_ms: int
    ttft_ms: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    error_code: str | None = None
    estimated_input_cost: Decimal | None = None
    estimated_output_cost: Decimal | None = None
    estimated_total_cost: Decimal | None = None
    currency: str | None = None
    cost_estimate_status: str | None = None
    cached_tokens: int | None = None
    stream: bool | None = None
    session_id: str | None = None
    finish_reason: str | None = None
    retry_count: int | None = None
    skills_used: list[dict] | None = None
    rag_context: dict | None = None
    mcp_tool_call_count: int | None = None
    mcp_tool_loop_iterations: int | None = None
    #: The request's steps, in the order they ran: in a request's detail only, not in the list. ``None`` for
    #: rows written before the gateway recorded them; the console then builds them from the fields above.
    steps: list[TraceStepDTO] | None = None
    created_at: datetime

    @field_validator("steps", mode="wrap")
    @classmethod
    def _steps_or_none(cls, value: Any, handler: ValidatorFunctionWrapHandler) -> list[TraceStepDTO] | None:
        """A step list that breaks the contract is left out, not the request: the console falls back."""
        try:
            return handler(value)
        except ValidationError:
            logger.warning("A request's steps do not match the step contract; left out")
            return None


class ToolCallLogDTO(BaseModel):
    id: str
    request_id: str
    iteration: int
    tool_name: str
    mcp_server: str | None = None
    latency_ms: int
    is_error: bool = False
    #: ``failed``, ``timeout``, ``refused`` or ``error``; the failure's text is sealed and not shown here.
    error_kind: str | None = None
    created_at: datetime


class PaginatedRequestsDTO(BaseModel):
    items: list[RequestLogDTO]
    total: int
    page: int
    limit: int


# ── Session cost ──────────────────────────────────────────────────


class SessionCostDTO(BaseModel):
    session_id: str
    total_requests: int = 0
    total_tokens: int = 0
    estimated_total_cost: Decimal | None = None


# ── Pricing ───────────────────────────────────────────────────────


class PricingEntryDTO(BaseModel):
    id: str
    provider: str
    model: str
    input_price_per_1k: Decimal
    output_price_per_1k: Decimal
    currency: str = "USD"
    effective_from: datetime
    active: bool
    source: str | None = None
    notes: str | None = None
    created_at: datetime
    updated_at: datetime


class PricingCreateDTO(BaseModel):
    provider: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=256)
    input_price_per_1k: Decimal = Field(ge=0)
    output_price_per_1k: Decimal = Field(ge=0)
    currency: str = Field(default="USD", max_length=3)
    notes: str | None = None


class PricingUpdateDTO(BaseModel):
    input_price_per_1k: Decimal = Field(ge=0)
    output_price_per_1k: Decimal = Field(ge=0)
    currency: str | None = Field(default=None, max_length=3)
    notes: str | None = None
