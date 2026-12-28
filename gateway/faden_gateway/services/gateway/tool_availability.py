"""Session-scoped tool availability service.

Builds the effective tool catalog for a session by merging MCP tools
with session execution policy and per-tool overrides.

An MCP tool is off in a chat until it is switched on -- by the user, or by
the model with get_available_tools (see ``system_tools``). They were all on,
and every one of them went to the model on every turn.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from typing import Any

from faden_gateway.db.dao.gateway_dao import GatewayDAO
from faden_gateway.db.models.gateway import ExecutionMode, ToolRealm
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway import tool_classes
from faden_gateway.services.gateway.mcp_client import MCPClient
from faden_gateway.services.gateway.mcp_tool_cache import MCP_TOOL_PREFIX, MCPToolCache
from faden_gateway.services.gateway.policy_engine import PolicyAction, PolicyEngine
from faden_gateway.services.gateway.schemas import (
    ExecutionModeEnum,
    ToolAvailabilityDTO,
    ToolAvailabilityResponse,
)

logger = logging.getLogger(__name__)

# Realms permitted per execution mode.
_MODE_ALLOWED_REALMS: dict[str, set[str]] = {
    ExecutionMode.SERVER_ONLY: {
        ToolRealm.SERVER_MANAGED,
        ToolRealm.MCP_REMOTE,
    },
    ExecutionMode.LOCAL_ONLY: {
        ToolRealm.CLIENT_LOCAL,
        ToolRealm.CLIENT_PROXIED,
    },
    ExecutionMode.HYBRID: {
        ToolRealm.SERVER_MANAGED,
        ToolRealm.MCP_REMOTE,
        ToolRealm.CLIENT_LOCAL,
        ToolRealm.CLIENT_PROXIED,
    },
}


def _classify(
    raw_tools: list[dict[str, Any]],
    tool_mode: tool_classes.EffectiveMode | None,
    rules: tuple[tool_classes.ClassRule, ...],
    tool_rules: Sequence[gov.Rule] = (),
) -> Any:
    """``tool_id -> the class fields of its entry`` (and what the mode does with it).

    What the mode does is what a call would meet (``tool_classes.permit``): a tool an admin's ``allow`` rule
    lifts shows as running, with that rule named, unless a deny or an "Ask first" rule also matches it
    (*tool_rules*: the tenant's and the person's own, as a chat reads them). An agent's own rules count in
    that agent's requests only, so this list, which has no agent, leaves them out.
    """
    check = gov.ToolRuleCheck(tool_rules)
    classifier = tool_classes.Classifier(
        rules=rules,
        annotations={t["tool_id"]: t["annotations"] for t in raw_tools if t.get("annotations")},
        allows=check.allows(),
    )

    def fields(tool_id: str) -> dict[str, Any]:
        tool = classifier.classify(tool_id)
        out = tool.as_dict()
        if tool_mode is not None:
            found = tool_classes.permit(tool_mode.mode, classifier, tool_id)
            decision, lifted = found.decision, found.lifted_by
            stricter = check.match(tool_id)
            if lifted is not None and stricter is not None and stricter.action != "allow":
                decision, lifted = tool_classes.decide(tool_mode.mode, tool), None
            out["mode_decision"] = decision.value
            if lifted is not None:
                out["mode_reason"] = f'Runs without asking: administrator rule "{lifted.pattern}" (allow).'
            else:
                out["mode_reason"] = (
                    None if decision is tool_classes.Decision.RUN
                    else tool_classes.reason(tool_mode.mode, decision)
                )
        return out

    return fields


def _on_by_default(tool_id: str) -> bool:
    """MCP tools start off; a connected client's own tools start on."""
    return not tool_id.startswith(MCP_TOOL_PREFIX)


class ToolAvailabilityService:
    """Computes the effective tool catalog for a chat session."""

    def __init__(
        self,
        *,
        dao: GatewayDAO,
        mcp_client: MCPClient | None = None,
        mcp_tool_cache: MCPToolCache | None = None,
        policy_engine: PolicyEngine | None = None,
    ) -> None:
        self._dao = dao
        self._mcp_client = mcp_client
        self._mcp_tool_cache = mcp_tool_cache
        self._policy_engine = policy_engine or PolicyEngine()

    async def get_global_catalog(
        self,
        *,
        tenant_id: str,
        execution_mode: str = ExecutionMode.SERVER_ONLY,
        tool_mode: tool_classes.EffectiveMode | None = None,
        class_rules: tuple[tool_classes.ClassRule, ...] = (),
        tool_rules: Sequence[gov.Rule] = (),
    ) -> ToolAvailabilityResponse:
        """Return the global tool catalog without requiring a session.

        Used for pre-session discovery so users can browse available tools
        before starting a conversation.  No session-specific overrides or
        policy checks are applied — every tool is shown with default state.
        """
        mode_str = execution_mode
        allowed_realms = _MODE_ALLOWED_REALMS.get(mode_str, set())

        raw_tools = await self._gather_tools(tenant_id, session_id=None)
        classify = _classify(raw_tools, tool_mode, class_rules, tool_rules)

        entries: list[ToolAvailabilityDTO] = []
        for tool in raw_tools:
            realm = tool.get("realm", "mcp_remote")
            tool_id = tool["tool_id"]
            available = tool.get("available", True)
            mode_allows = realm in allowed_realms
            user_enabled = _on_by_default(tool_id)
            effective_enabled = mode_allows and available and user_enabled

            reason = None
            if not mode_allows:
                reason = f"realm_not_allowed_in_{mode_str}_mode"
            elif not available:
                reason = "tool_unavailable"
            classes = classify(tool_id)
            if classes.get("mode_decision") == "hidden":
                effective_enabled = False
                reason = reason or f"tool_mode_{tool_mode.mode.value}" if tool_mode else reason

            entries.append(
                ToolAvailabilityDTO(
                    tool_id=tool_id,
                    display_name=tool.get("display_name"),
                    description=tool.get("description"),
                    realm=realm,
                    source=tool.get("source", "mcp"),
                    effective_enabled=effective_enabled,
                    policy_allowed=True,
                    user_enabled=user_enabled,
                    available=available,
                    availability_reason=reason,
                    **classes,
                ),
            )

        return ToolAvailabilityResponse(
            session_id=None,
            execution_mode=ExecutionModeEnum(mode_str),
            effective_catalog_version=0,
            tools=entries,
            **(tool_mode.as_dict() if tool_mode else {}),
        )

    async def get_available_tools(
        self,
        *,
        session_id: uuid.UUID,
        tenant_id: str,
        include_disabled: bool = True,
        include_unavailable: bool = True,
        mcp_catalog: list[dict[str, Any]] | None = None,
        tool_mode: tool_classes.EffectiveMode | None = None,
        class_rules: tuple[tool_classes.ClassRule, ...] = (),
        tool_rules: Sequence[gov.Rule] = (),
    ) -> ToolAvailabilityResponse:
        """Return the merged effective tool catalog for a session.

        *mcp_catalog* is the MCP catalog when the caller has it already (a
        chat request does); it is fetched otherwise.
        """

        # 1. Resolve execution mode
        execution_mode = await self._dao.get_session_execution_mode(session_id)
        mode_str = execution_mode.value

        # 2. Load policy (catalog version)
        policy = await self._dao.get_session_execution_policy(session_id)
        catalog_version = policy.catalog_version if policy else 0

        # 3. Load user overrides
        overrides = await self._dao.get_session_tool_overrides(session_id)
        override_map: dict[str, bool] = {o.tool_id: o.enabled for o in overrides}

        # 4. Gather raw tools from all sources
        raw_tools = await self._gather_tools(
            tenant_id, session_id=session_id, mcp_catalog=mcp_catalog,
        )

        # 5. Compute effective state for each tool
        allowed_realms = _MODE_ALLOWED_REALMS.get(mode_str, set())
        classify = _classify(raw_tools, tool_mode, class_rules, tool_rules)
        entries: list[ToolAvailabilityDTO] = []

        for tool in raw_tools:
            realm = tool.get("realm", "mcp_remote")
            tool_id = tool["tool_id"]

            # Policy engine evaluation
            policy_decision = await self._policy_engine.evaluate(
                tool_id=tool_id,
                arguments={},
                session_id=session_id,
                tenant_id=tenant_id,
                realm=realm,
            )
            policy_allowed = policy_decision.action != PolicyAction.DENY

            # Mode realm filter
            mode_allows = realm in allowed_realms

            # User override
            user_enabled = override_map.get(tool_id, _on_by_default(tool_id))

            # Availability (connectivity/health)
            available = tool.get("available", True)

            # Effective enabled
            effective_enabled = (
                policy_allowed and mode_allows and user_enabled and available
            )

            # Why it cannot be used. A tool switched off can be: the switch
            # says so, and the model can switch it on.
            reason = None
            if not policy_allowed:
                reason = policy_decision.reason or "denied_by_policy"
            elif not mode_allows:
                reason = f"realm_not_allowed_in_{mode_str}_mode"
            elif not available:
                reason = "tool_unavailable"
            # The chat's tool mode hides it: not offered, and the switch cannot bring it back.
            classes = classify(tool_id)
            if classes.get("mode_decision") == "hidden" and tool_mode is not None:
                effective_enabled = False
                reason = reason or f"tool_mode_{tool_mode.mode.value}"

            # Apply inclusion filters
            if not include_disabled and not effective_enabled:
                continue
            if not include_unavailable and not available:
                continue

            entries.append(
                ToolAvailabilityDTO(
                    tool_id=tool_id,
                    display_name=tool.get("display_name"),
                    description=tool.get("description"),
                    realm=realm,
                    source=tool.get("source", "mcp"),
                    effective_enabled=effective_enabled,
                    policy_allowed=policy_allowed,
                    user_enabled=user_enabled,
                    available=available,
                    availability_reason=reason,
                    **classes,
                ),
            )

        return ToolAvailabilityResponse(
            session_id=str(session_id),
            execution_mode=ExecutionModeEnum(mode_str),
            effective_catalog_version=catalog_version,
            tools=entries,
            **(tool_mode.as_dict() if tool_mode else {}),
        )

    async def chat_mcp_tools(
        self,
        *,
        session_id: uuid.UUID,
        tenant_id: str,
        mcp_catalog: list[dict[str, Any]],
    ) -> tuple[set[str], set[str]]:
        """The MCP tools of *mcp_catalog* a chat may use, and those switched on.

        One may be used when the policy and the chat's execution mode allow
        it and it is available; switched on, it is also offered to the model.
        """
        catalog = await self.get_available_tools(
            session_id=session_id, tenant_id=tenant_id, mcp_catalog=mcp_catalog,
        )
        usable = {
            t.tool_id for t in catalog.tools
            if t.tool_id.startswith(MCP_TOOL_PREFIX) and t.availability_reason is None
        }
        return usable, {t.tool_id for t in catalog.tools if t.tool_id in usable and t.user_enabled}

    async def _gather_tools(
        self,
        tenant_id: str,
        session_id: uuid.UUID | None = None,
        mcp_catalog: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Collect tools from all registered sources into a flat list."""
        tools: list[dict[str, Any]] = []

        # MCP tools
        if mcp_catalog is not None or self._mcp_tool_cache is not None:
            try:
                catalog = mcp_catalog
                if catalog is None:
                    assert self._mcp_tool_cache is not None  # noqa: S101
                    catalog = await self._mcp_tool_cache.get_tools(tenant_id)
                for entry in catalog:
                    qualified_name = entry.get("qualified_name", "")
                    openai_tool = entry.get("openai_tool", {})
                    func_spec = openai_tool.get("function", {})

                    tools.append({
                        "tool_id": qualified_name,
                        "display_name": func_spec.get("name", qualified_name),
                        "description": func_spec.get("description", ""),
                        "realm": entry.get("realm", "mcp_remote"),
                        "source": entry.get("source", "mcp"),
                        "available": True,
                        "annotations": entry.get("annotations"),
                    })
            except Exception:
                logger.debug("Failed to load MCP tools for catalog", exc_info=True)

        # Client-local tools (from connected agents)
        if session_id is not None:
            try:
                capabilities = await self._dao.get_session_client_capabilities(session_id)
                for cap in capabilities:
                    tools.append({
                        "tool_id": cap.tool_id,
                        "display_name": cap.tool_id.rsplit(".", 1)[-1],
                        "description": (cap.schema_json or {}).get("description", ""),
                        "realm": cap.realm.value if hasattr(cap.realm, "value") else str(cap.realm),
                        "source": "local_agent",
                        "available": cap.available,
                    })
            except Exception:
                logger.debug("Failed to load client capabilities", exc_info=True)

        return tools
