"""A request's detail carries the steps the gateway recorded for it; the request list does not.

The console's trace draws them. They are checked here against the step contract (ASVS 5.0 V2.2.1): a list
that breaks it is left out, and the console falls back to building the steps from the row's other fields.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from tests.usage_fixtures import gateway, person, request_log, sign_in

__all__ = ["gateway"]

pytestmark = pytest.mark.anyio()

AT = datetime.now(UTC) - timedelta(minutes=5)

STEPS = [
    {"id": "request", "kind": "request", "status": "ok", "started_ms": 0, "duration_ms": 840,
     "attrs": {"endpoint": "/v1/chat/completions", "stream": True}},
    {"id": "s1", "kind": "model.call", "status": "ok", "parent_id": "request", "started_ms": 20,
     "duration_ms": 610, "attrs": {"tokens": 42, "ttft_ms": 95}},
    {"id": "s2", "kind": "tool.call", "status": "error", "parent_id": "request", "started_ms": 640,
     "duration_ms": 180, "label": "knowledge_search", "attrs": {"round": 1}, "reason": "timeout"},
    {"id": "s3", "kind": "response", "status": "ok", "parent_id": "request",
     "attrs": {"status_code": 200, "finish_reason": "stop"}},
]


async def _with_steps(db: AsyncSession, request_id: str, steps: Any) -> None:
    await request_log(db, "person-a", AT, request_id=request_id, trace_id=f"t-{request_id}")
    await db.execute(
        text("UPDATE llm_gateway_request_log SET steps = CAST(:steps AS json) WHERE request_id = :request_id"),
        {"steps": json.dumps(steps), "request_id": request_id},
    )


@pytest.fixture
async def admin(fastapi_app: FastAPI, gateway: AsyncSession) -> Any:
    user = await person(gateway, f"a-{uuid.uuid4().hex[:6]}@example.com", roles=["admin"])
    sign_in(fastapi_app, user)
    return user


async def test_the_detail_and_the_trace_carry_the_steps_the_list_does_not(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    await _with_steps(gateway, "r-steps", STEPS)

    detail = await client.get("/api/admin/observability/requests/r-steps")
    assert detail.status_code == status.HTTP_200_OK, detail.text
    assert detail.json()["steps"] == [
        {"parent_id": None, "started_ms": None, "duration_ms": None, "label": None, "attrs": None, "reason": None,
         **step} for step in STEPS
    ]
    by_trace = await client.get("/api/admin/observability/requests/by-trace/t-r-steps")
    assert by_trace.json()["steps"][2]["label"] == "knowledge_search"

    listed = (await client.get("/api/admin/observability/requests")).json()["items"]
    assert [item["steps"] for item in listed] == [None], "the list stays small"


@pytest.mark.parametrize("broken", [
    [{"id": "s1", "kind": "model.call", "status": "done"}],
    [{"id": "s1", "kind": "model.call", "status": "ok", "attrs": {"prompt": {"text": "nested"}}}],
    [{"id": "s1", "kind": "model.call", "status": "ok", "attrs": {"note": "x" * 500}}],
    [{"id": "s1", "kind": "Model Call!", "status": "ok"}],
    [{"id": "s1", "kind": "model.call", "status": "ok", "reason": "The upstream said: no"}],
    {"not": "a list"},
], ids=["status", "nested-attr", "long-attr", "kind", "reason-text", "not-a-list"])
async def test_steps_that_break_the_contract_are_left_out_not_the_request(
    broken: Any, client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    await _with_steps(gateway, "r-broken", broken)

    detail = await client.get("/api/admin/observability/requests/r-broken")
    assert detail.status_code == status.HTTP_200_OK, detail.text
    assert detail.json()["steps"] is None


async def test_a_row_written_before_steps_were_recorded_has_none(
    client: AsyncClient, gateway: AsyncSession, admin: Any,
) -> None:
    await request_log(gateway, "person-a", AT, request_id="r-old")
    assert (await client.get("/api/admin/observability/requests/r-old")).json()["steps"] is None
