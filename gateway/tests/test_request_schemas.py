"""Tests for the guided-output schema size budget (``request_schemas``)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import LLMGatewayRequestLog, ProviderType
from faden_gateway.services.gateway import request_schemas as rs
from faden_gateway.services.gateway.errors import GatewayError
from tests.test_gateway_pipeline_combined import ALIAS, _Observability, _seed, _token
from tests.test_request_fields import asked  # noqa: F401 - the fixture the chat route needs


def nest(n: int) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string"}
    for _ in range(n):
        schema = {"type": "object", "properties": {"a": schema}}
    return schema


def wide(w: int, prefix: str = "p") -> dict[str, Any]:
    return {"type": "object", "properties": {f"{prefix}{i}": {"type": "string"} for i in range(w)}}


def enum_paths(k: int) -> dict[str, Any]:
    return {"type": "string", "enum": [f"/srv/data/item_{i}" for i in range(k)]}


def pat(expr: str) -> dict[str, Any]:
    return {"type": "string", "pattern": expr}


def invoice(nprops: int) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {f"line_item_field_{i}": {"type": "string"} for i in range(nprops)},
        "required": ["line_item_field_0"],
    }


def rf(schema: dict[str, Any]) -> dict[str, Any]:
    return {"response_format": {"type": "json_schema", "json_schema": {"name": "x", "schema": schema}}}


def tool(schema: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"tools": [{"type": "function", "function": {"name": "f", "parameters": schema}}], **extra}


def distinct_tools(n: int, choice: str = "required", nprops: int = 8) -> dict[str, Any]:
    # Unique property names per tool, so the forced grammar is the sum, not a deduped single schema.
    return {"tools": [{"type": "function", "function": {"name": f"f{i}", "parameters": {
        "type": "object", "properties": {f"t{i}a{j}": {"type": "string"} for j in range(nprops)}}}}
        for i in range(n)], "tool_choice": choice}


def legacy_stag(schema: dict[str, Any]) -> dict[str, Any]:
    return {"response_format": {"type": "structural_tag",
            "structures": [{"begin": "<x>", "schema": schema, "end": "</x>"}], "triggers": ["<x>"]}}


# --- cost() ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "schema",
    [nest(50), wide(300), enum_paths(1000), pat("^[a-f0-9]{32}$"), invoice(150), {"type": "string"}],
)
def test_ordinary_schemas_are_under_the_budget(schema: dict[str, Any]) -> None:
    assert rs.cost(schema) < rs.SCHEMA_MAX_COST


@pytest.mark.parametrize(
    "schema",
    [nest(150), wide(1000), enum_paths(10_000), pat("a{10000}"), {"type": "string", "maxLength": 100_000}],
)
def test_oversized_schemas_reach_the_budget(schema: dict[str, Any]) -> None:
    assert rs.cost(schema) >= rs.SCHEMA_MAX_COST


def test_a_legit_invoice_passes_with_room() -> None:
    assert rs.cost(invoice(150)) < rs.SCHEMA_MAX_COST // 2


def test_a_pattern_repetition_count_is_what_costs_not_its_length() -> None:
    # Two short patterns, same text length, very different repetition counts.
    assert rs.cost(pat("a{50}")) < rs.cost(pat("a{50000}"))
    assert rs.cost(pat("a{50000}")) >= rs.SCHEMA_MAX_COST


def test_a_large_single_bound_is_refused_a_small_one_is_not() -> None:
    assert rs.cost({"type": "string", "maxLength": 1_000}) < rs.SCHEMA_MAX_COST
    assert rs.cost({"type": "array", "items": {"type": "string"}, "maxItems": 1_000_000}) >= rs.SCHEMA_MAX_COST


def test_a_boolean_bound_is_not_counted_as_a_number() -> None:
    # additionalProperties is a bool here; a bool must not be summed as a huge bound.
    assert rs.cost({"type": "object", "additionalProperties": False}) < rs.SCHEMA_MAX_COST


# --- check(): scope --------------------------------------------------------------------------------------

def test_response_format_over_budget_is_refused() -> None:
    with pytest.raises(GatewayError) as err:
        rs.check(rf(wide(2000)))
    assert err.value.status_code == 400
    assert err.value.param == "response_format"
    assert err.value.code == "schema_too_large"


def test_a_structural_tag_schema_is_weighed_too() -> None:
    body = {"response_format": {"type": "structural_tag",
                                "format": {"type": "json_schema",
                                           "json_schema": {"name": "x", "schema": wide(2000)}}}}
    with pytest.raises(GatewayError):
        rs.check(body)


def test_auto_tool_choice_builds_no_grammar_so_a_tool_schema_is_not_weighed() -> None:
    rs.check(tool(wide(2000), tool_choice="auto"))  # no raise
    rs.check(tool(wide(2000)))  # tool_choice absent -> no raise


def test_a_forced_tool_schema_is_refused_and_names_tools() -> None:
    with pytest.raises(GatewayError) as err:
        rs.check(tool(wide(2000), tool_choice="required"))
    assert err.value.param == "tools"


def test_only_the_named_tool_is_weighed() -> None:
    big = {"tools": [{"type": "function", "function": {"name": "f", "parameters": wide(2000)}}]}
    with pytest.raises(GatewayError):
        rs.check({**big, "tool_choice": {"type": "function", "function": {"name": "f"}}})
    # A name that matches no tool weighs nothing.
    rs.check({**big, "tool_choice": {"type": "function", "function": {"name": "g"}}})


def test_an_ordinary_request_passes() -> None:
    rs.check({"messages": [{"role": "user", "content": "hi"}]})
    rs.check(rf(invoice(150)))
    rs.check(tool(invoice(150), tool_choice="required"))


def test_forced_tools_are_summed_so_many_small_ones_cannot_pass_one_by_one() -> None:
    one = {"type": "object", "properties": {f"a{j}": {"type": "string"} for j in range(8)}}
    assert rs.cost(one) < rs.SCHEMA_MAX_COST // 10  # each tool is tiny on its own
    rs.check(distinct_tools(40))  # a realistic forced set still passes
    with pytest.raises(GatewayError) as err:
        rs.check(distinct_tools(120))  # but enough of them together reach the budget
    assert err.value.param == "tools"


def test_response_format_and_forced_tools_add_up() -> None:
    # Each alone passes; together they reach the budget and the larger grammar is named.
    rf_part = rf(invoice(150))
    tools_part = distinct_tools(40)
    rs.check(rf_part)
    rs.check(tools_part)
    with pytest.raises(GatewayError) as err:
        rs.check({**rf_part, **tools_part})
    assert err.value.param == "tools"


def test_a_structural_tag_schema_in_a_legacy_shape_is_weighed() -> None:
    rs.check(legacy_stag(invoice(150)))  # a legit schema in the legacy shape passes
    with pytest.raises(GatewayError) as err:
        rs.check(legacy_stag(wide(2000)))  # a big one in structures[].schema is caught
    assert err.value.param == "response_format"


def test_a_raw_regex_in_a_structural_tag_is_repetition_counted() -> None:
    stag = {"response_format": {"type": "structural_tag", "format": {"kind": "regex", "regex": "a{50000}"}}}
    with pytest.raises(GatewayError):
        rs.check(stag)
    # The same text as a description in a plain json_schema is not a regex and is not counted.
    rs.check(rf({"type": "string", "description": "a{50000}"}))


# --- check(): through the chat route ---------------------------------------------------------------------

#: An over-budget schema from each source the check weighs, with the field the 400 names.
OVER_ROUTE: dict[str, tuple[dict[str, Any], str]] = {
    "response_format": (rf(wide(2000)), "response_format"),
    "forced-tool": (tool(wide(2000), tool_choice="required"), "tools"),
}


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
@pytest.mark.parametrize("kind", OVER_ROUTE)
async def test_an_oversized_schema_gets_a_clean_400_through_the_chat_route(
    kind: str, stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    asked: list[dict[str, Any]],  # noqa: F811 - the fixture the chat route needs
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    fields, named = OVER_ROUTE[kind]

    r = await client.post(
        "/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"},
        json={"model": ALIAS, "stream": stream, "messages": [{"role": "user", "content": "hi"}], **fields},
    )

    assert r.status_code == 400, r.text
    error = r.json()["error"]
    assert (error["code"], error["param"], error["type"]) == ("schema_too_large", named, "invalid_request_error")
    assert asked == [], "refused before the first try, and not tried again"

    rows = (await db_session.execute(select(LLMGatewayRequestLog))).scalars().all()
    assert [(row.status_code, row.error_code) for row in rows] == [(400, "schema_too_large")]
