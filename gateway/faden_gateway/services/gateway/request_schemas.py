"""A size budget for a chat request's guided-output schemas, checked before they reach a model server.

A model server turns a JSON schema into a grammar before it answers: the schema of a ``response_format``
with a ``json_schema``, every shape of a ``response_format`` with a ``structural_tag``, and the parameters
of a tool the request forces with ``tool_choice``. A very deep schema, a very wide one, one with very many
enum values, or one whose ``pattern`` asks for a very large number of repetitions makes that step take a
long time even when the schema is valid. This module holds a request's schemas to one combined size budget,
so building their grammars stays in proportion to their size. ASVS 5.0 V2.2.1 (validate input to logical
limits), V15.2.2 (defend availability against time-consuming functionality).

The budget is a cost over a schema: its nesting depth, its number of properties (and the most in any one
object, counted squared, as a wide object's grammar grows faster than its width), its number of ``$ref``
uses, its number of enum values, the total length of its strings (property names, enum values, ``const``,
``pattern``, ``format``, ``$ref`` targets, ``$defs`` names), the repetition counts asked for in its
``pattern`` and ``patternProperties`` regexes, and its large size bounds. A ``structural_tag`` is weighed
whole, so a schema in any of its shapes counts and its strings count as regexes too. The costs are summed
per grammar: all tools a request forces build one grammar, so their schemas are summed, and a
``response_format`` grammar is added. Each term is weighted so that one grammar on its own reaches the
budget at about two seconds of grammar building on the release runtime. A request whose total reaches the
budget gets a 400 that names ``response_format`` or ``tools`` and never quotes it.

A ``tool_choice`` of ``auto`` or ``none`` builds no grammar, so a tool's parameters are weighed only when
the request forces a tool (``required``, ``any`` or a named tool).

Runs where a request leaves (``LLMAdapter.completion``), for the gateway's own engines. The budget may be
raised by an administrator (``FADEN_GATEWAY_SCHEMA_MAX_COST``).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from faden_gateway.services.gateway.errors import GatewayError

#: The combined cost one guided-output schema may reach before it is refused. An administrator may raise it
#: (``FADEN_GATEWAY_SCHEMA_MAX_COST``).
SCHEMA_MAX_COST = 1_000_000

# Weight per unit of each dimension: each is chosen so the dimension on its own reaches SCHEMA_MAX_COST at
# about two seconds of grammar building on the release runtime (vLLM 0.31.0).
_W_DEPTH = 7_600
_W_PROPS = 1_800
_W_REFS = 1_750
_W_ENUMS = 170
_W_STR = 6
_W_PATTERN = 360
_W_BOUNDS = 10
#: The time to build one object's grammar grows faster than its number of properties, so the most
#: properties in any single object counts squared: a very wide object reaches the budget at about the same
#: two seconds, while the same properties spread across many small objects (such as a request's tools) stay
#: cheap.
_W_WIDE = 1
#: A single repetition count or size bound counts for at most this much, so one huge number cannot expand
#: the grammar without limit and still stay under the budget.
_PATTERN_CAP = 100_000
_BOUND_CAP = 100_000

_CHILD_KEYS = ("items", "additionalProperties", "contains", "not", "propertyNames", "if", "then", "else")
_LIST_KEYS = ("allOf", "anyOf", "oneOf", "prefixItems")
_DEF_KEYS = ("$defs", "definitions", "dependentSchemas")
_BOUND_KEYS = ("maxLength", "minLength", "maxItems", "minItems", "maxProperties", "minProperties")
_STR_KEYS = ("const", "pattern", "format")
_FORCED = frozenset({"required", "any"})
#: A ``{n}``, ``{n,}`` or ``{m,n}`` repetition in a regex. Its count is what the engine would unroll.
_QUANTIFIER = re.compile(r"\{(\d+)(?:,(\d*))?\}")


def _reps(pattern: str) -> int:
    """The repetition counts a regex *pattern* asks for, added up and each capped."""
    total = 0
    for lower, upper in _QUANTIFIER.findall(pattern):
        count = int(upper) if upper not in ("", None) else int(lower)
        total += min(count, _PATTERN_CAP)
    return total


def cost(schema: Any, *, all_strings: bool = False) -> int:  # noqa: C901, PLR0912 - one schema walk, kept readable in one place
    """The size cost of *schema* (:data:`SCHEMA_MAX_COST`). Walks it once, without recursion.

    With *all_strings*, every other string value also counts for its length and its repetition counts, for a
    ``structural_tag`` whose strings may be raw regexes or grammars the engine builds too.
    """
    depth = props = refs = enums = str_len = reps = bounds = widest = 0
    stack: list[tuple[Any, int]] = [(schema, 0)]
    while stack:
        node, at = stack.pop()
        depth = max(depth, at)
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "properties" and isinstance(value, dict):
                    props += len(value)
                    widest = max(widest, len(value))
                    for name, sub in value.items():
                        str_len += len(name) if isinstance(name, str) else 0
                        stack.append((sub, at + 1))
                elif key == "patternProperties" and isinstance(value, dict):
                    for name, sub in value.items():
                        if isinstance(name, str):
                            str_len += len(name)
                            reps += _reps(name)
                        stack.append((sub, at + 1))
                elif key == "$ref":
                    refs += 1
                    str_len += len(value) if isinstance(value, str) else 0
                elif key == "enum" and isinstance(value, list):
                    enums += len(value)
                    str_len += sum(len(item) for item in value if isinstance(item, str))
                elif key == "pattern" and isinstance(value, str):
                    str_len += len(value)
                    reps += _reps(value)
                elif key in _STR_KEYS and isinstance(value, str):
                    str_len += len(value)
                elif key in _BOUND_KEYS and isinstance(value, int) and not isinstance(value, bool):
                    bounds += min(value, _BOUND_CAP)
                elif key in _CHILD_KEYS:
                    stack.append((value, at + 1))
                elif key in _LIST_KEYS and isinstance(value, list):
                    stack.extend((sub, at + 1) for sub in value)
                elif key in _DEF_KEYS and isinstance(value, dict):
                    for name, sub in value.items():
                        str_len += len(name) if isinstance(name, str) else 0
                        stack.append((sub, at + 1))
                elif isinstance(value, dict | list):
                    stack.append((value, at))
                elif all_strings and isinstance(value, str):
                    str_len += len(value)
                    reps += _reps(value)
        elif isinstance(node, list):
            for sub in node:
                if isinstance(sub, dict | list):
                    stack.append((sub, at))
                elif all_strings and isinstance(sub, str):
                    str_len += len(sub)
                    reps += _reps(sub)
    return (
        depth * _W_DEPTH
        + props * _W_PROPS
        + refs * _W_REFS
        + enums * _W_ENUMS
        + str_len * _W_STR
        + reps * _W_PATTERN
        + bounds * _W_BOUNDS
        + widest * widest * _W_WIDE
    )


def _weighed(request: dict[str, Any]) -> Iterator[tuple[str, Any, bool]]:  # noqa: C901 - the sources in one place
    """Each schema the engine builds a grammar from.

    Yields the field to name, the schema, and whether every string in it counts (a ``structural_tag`` is
    weighed whole, as its strings may be regexes or grammars). A ``tool_choice`` of ``required`` or ``any``
    forces one grammar over all the tools, so each tool is yielded.
    """
    wanted = request.get("response_format")
    if isinstance(wanted, dict):
        kind = wanted.get("type")
        if kind == "json_schema":
            inner = wanted.get("json_schema")
            if isinstance(inner, dict) and isinstance(inner.get("schema"), dict):
                yield "response_format", inner["schema"], False
        elif kind == "structural_tag":
            yield "response_format", wanted, True
    choice = request.get("tool_choice")
    if not (isinstance(choice, dict) or choice in _FORCED):
        return
    named = None
    if isinstance(choice, dict):
        function = choice.get("function")
        named = function.get("name") if isinstance(function, dict) else None
    tools = request.get("tools")
    for tool in tools if isinstance(tools, list) else ():
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict):
            continue
        if named is not None and function.get("name") != named:
            continue
        if isinstance(function.get("parameters"), dict):
            yield "tools", function["parameters"], False


def _refused(field: str) -> GatewayError:
    return GatewayError(
        status_code=400,
        message=(
            f"{field}: its schema is too large. Make it smaller "
            "(fewer properties or levels, shorter patterns, smaller maxLength or maxItems) "
            "and send the request again."
        ),
        error_type="invalid_request_error",
        code="schema_too_large",
        param=field,
    )


def check(request: dict[str, Any], *, schema_max_cost: int = SCHEMA_MAX_COST) -> None:
    """Raise a 400 for a *request* whose guided-output schemas are past the size budget; see the module.

    The cost is summed per grammar: all forced tools build one grammar, so their schemas are summed, and a
    ``response_format`` grammar is added. The 400 names the field whose grammar is the larger of the two.
    """
    by_field: dict[str, int] = {}
    for field, schema, all_strings in _weighed(request):
        by_field[field] = by_field.get(field, 0) + cost(schema, all_strings=all_strings)
    if by_field and sum(by_field.values()) >= schema_max_cost:
        raise _refused(max(by_field, key=lambda field: by_field[field]))
