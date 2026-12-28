"""``/v1/agents/{agent}/...``: the routes an SDK agent calls.

The endpoint governs; the agent loop runs in the SDK. Each request:

1. verifies the token -- an agent token must name this agent (``aud``), any
   other token must belong to one of its maintainers;
2. checks access on cached data: grants to the user or their teams, the
   agent's state, Enterprise rules;
3. applies the agent's version: its instructions go first, its model is the
   model, the caller's tools outside its host tool contract are held back
   (and kept for review), and the gateway tools it offers are limited to
   those it allows;
4. runs the one chat pipeline the plain ``/v1/chat/completions`` runs, with no
   server session -- an agent's conversation stays on the device;
5. logs the agent, device, conversation and turn with the usage.

Responses are exactly the OpenAI shapes, streamed or whole.
"""

from __future__ import annotations

import dataclasses
import logging
import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette import status

from faden_gateway.db.dao.gateway_dao import GatewayDAO
from faden_gateway.db.models.gateway import AgentClientEvent
from faden_gateway.services.extensions import GrantContext, registry
from faden_gateway.services.gateway import (
    agent_manifests,
    approval_settings,
    grants,
    image_generation,
    picture_check,
    step_up,
    tool_classes,
)
from faden_gateway.services.gateway import governance as gov
from faden_gateway.services.gateway.agents import (
    AgentLookupError,
    AgentProfile,
    AgentRequest,
    decide,
)
from faden_gateway.services.gateway.auth import (
    AGENT_TOKEN_TYPE,
    AuthContext,
    caller_context,
    get_agent_route_claims,
    get_auth_context_from_claims,
    record_token_use,
    request_route,
    sign_in_ended_before,
)
from faden_gateway.services.gateway.errors import GatewayError, error_from, error_response, validation_message
from faden_gateway.services.gateway.host_policy import principal, stamp
from faden_gateway.services.gateway.mcp_client import MCPUnavailableError
from faden_gateway.services.gateway.mcp_tool_cache import MCP_TOOL_PREFIX
from faden_gateway.services.gateway.pii_policy import VALID_EGRESS_MODES, mode_switch_allowed
from faden_gateway.services.gateway.service import GatewayService
from faden_gateway.services.gateway.skills_client import SkillsUnavailableError
from faden_gateway.services.gateway.usage_group import policy_groups
from faden_gateway.web.api.v1.views import (
    get_gateway_service,
    serve_chat_completions,
    serve_images,
    skills_client_for,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
CONVERSATION_HEADER = "x-faden-conversation-id"
#: What a client announces it can do beyond the agent API it was written for (sdk/40 §3 rule 5): a list of
#: names, comma separated. New levels and fields are offered only to clients that name them.
CLIENT_SUPPORTS_HEADER = "x-faden-client-supports"
#: The client shows Bypass with its confirmation and marker, and makes its grant (sdk/40 A3).
SUPPORTS_BYPASS = "tool_mode.bypass"
#: The client can have the person sign in again in the browser before switching Bypass on (sdk/41).
#: offered only to clients that name both: one that cannot do the step-up could never make the grant.
SUPPORTS_STEP_UP = "bypass.step_up"


def client_supports(request: Request) -> frozenset[str]:
    """The names the client announced in ``x-faden-client-supports``."""
    raw = request.headers.get(CLIENT_SUPPORTS_HEADER, "")
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


async def tool_mode_ceiling(
    request: Request, auth: AuthContext, profile: Any, *, strict: bool = False,
) -> tool_classes.ToolMode | None:
    """The EE ceilings' narrowest for this person and agent; ``None``: none registered or none applies.

    With *strict*, a ceiling that cannot be read raises ``tool_classes.CeilingUnavailableError`` instead of
    counting as Read only.

    Groups that cannot be read are not "in no group" (0.15c): the ceilings are told, and the answer is at
    most Ask, so Bypass is not offered. With *strict* (a Bypass resuming) it raises instead: nothing resumes
    on a guess (ASVS 5.0 V16.5.3).
    """
    groups: tuple[str, ...] = ()
    unavailable = False
    if registry.tool_mode_ceilings:
        resolver = getattr(request.app.state, "group_membership_resolver", None)
        groups, unavailable = await policy_groups(resolver, auth.user_id)
    if unavailable and strict:
        raise tool_classes.CeilingUnavailableError("the person's groups could not be read")
    found = await tool_classes.ceiling(registry.tool_mode_ceilings, tool_classes.CeilingContext(
        tenant_id=auth.tenant_id, user_id=auth.user_id, agent_id=profile.id, groups=groups,
        groups_unavailable=unavailable,
    ), strict=strict)
    return tool_classes.narrowest(found, tool_classes.ToolMode.ASK) if unavailable else found


async def grant_limits(
    request: Request, auth: AuthContext, profile: Any, kind: str | None = None,
) -> grants.Limits:
    """What the registered grant limits say for this person, agent and *kind* (``None``: the profile's, any).

    Raises ``grants.LimitsUnavailableError`` when one fails: no grant is made then. So do groups that
    cannot be read (0.15c): a limit kept for a group must not be skipped on a failed read (ASVS 5.0 V16.5.3).
    """
    if not registry.grant_limits:
        return grants.Limits()
    resolver = getattr(request.app.state, "group_membership_resolver", None)
    groups, unavailable = await policy_groups(resolver, auth.user_id)
    if unavailable:
        msg = "the person's groups could not be read"
        raise grants.LimitsUnavailableError(msg)
    return await grants.extension_limits(registry.grant_limits, GrantContext(
        tenant_id=auth.tenant_id, user_id=auth.user_id, agent_id=profile.id, groups=groups, kind=kind,
    ))


def bypass_offered(
    profile: Any, ceiling: tool_classes.ToolMode | None, found: approval_settings.ApprovalSettings,
) -> bool:
    """Whether a person may choose Bypass with this agent now (sdk/09 L-57).

    The installation allows it, the agent's version goes up to it, and no ceiling is lower.
    """
    _, highest = profile.levels()
    return (
        found.bypass_allowed and highest is tool_classes.ToolMode.BYPASS
        and (ceiling is None or ceiling is tool_classes.ToolMode.BYPASS)
    )
TURN_HEADER = "x-faden-turn-id"
#: The tools held back from the request, because the agent's contract does not list them.
HELD_TOOLS_HEADER = "x-faden-held-tools"
#: The PII egress mode the conversation asks for (``redact``, ``tokenize_reversible``). Applied when
#: the agent (``pii.allow_mode_override``), or with none set the tenant, lets conversations switch it;
#: otherwise the request gets the tenant's mode.
PII_MODE_HEADER = "x-faden-pii-mode"
#: The model the SDKs send to an agent's route: "the agent's" -- the field is required.
SDK_MODEL_PLACEHOLDER = "agent"


def _error(exc: GatewayError) -> JSONResponse:
    return error_from(exc)


def _header_id(request: Request, name: str) -> str | None:
    value = request.headers.get(name, "").strip()
    if not value:
        return None
    if not _ID.match(value):
        raise GatewayError(
            status_code=400,
            message=f"{name} must be 1-128 characters of letters, digits and . _ : -",
            code="invalid_header",
            param=name,
        )
    return value


def _pii_mode(request: Request) -> str | None:
    value = request.headers.get(PII_MODE_HEADER, "").strip()
    if not value:
        return None
    if value not in VALID_EGRESS_MODES:
        raise GatewayError(
            status_code=400,
            message=f"{PII_MODE_HEADER} must be one of: " + ", ".join(sorted(VALID_EGRESS_MODES)),
            code="invalid_header",
            param=PII_MODE_HEADER,
        )
    return value


def _audiences(claims: dict[str, Any]) -> list[str]:
    aud = claims.get("aud")
    if isinstance(aud, list):
        return [str(a) for a in aud]
    return [str(aud)] if aud else []


async def agent_request(
    agent: str,
    request: Request,
    verified: Annotated[tuple[dict[str, Any], str], Depends(get_agent_route_claims)],
) -> tuple[AuthContext, AgentRequest]:
    """Who is calling which agent, once the token and access are checked; refused while the agent is off."""
    return await _agent_request(agent, request, verified, while_off=False)


async def agent_report_request(
    agent: str,
    request: Request,
    verified: Annotated[tuple[dict[str, Any], str], Depends(get_agent_route_claims)],
) -> tuple[AuthContext, AgentRequest]:
    """The same, for what an agent that is off still takes (sdk/51 8.3).

    Its profile, which says it is off, and its apps' events and manifests, so the record of what a device did
    and its inventory keep coming.
    """
    return await _agent_request(agent, request, verified, while_off=True)


async def _agent_request(
    agent: str, request: Request, verified: tuple[dict[str, Any], str], *, while_off: bool,
) -> tuple[AuthContext, AgentRequest]:
    claims, token = verified
    directory = getattr(request.app.state, "agent_directory", None)
    if directory is None:
        raise GatewayError(
            status_code=503,
            message="Agents are not available: the gateway cannot read the backend database.",
            error_type="server_error",
            code="agents_unavailable",
        )
    agent_token = claims.get("typ") == AGENT_TOKEN_TYPE
    # Any other token is checked as on the plain routes: a revoked or expired API token, an outdated
    # sign-in and a deactivated user are refused here too, and an API token's tenant is its row's.
    auth = (
        get_auth_context_from_claims(claims, token) if agent_token
        else await caller_context(request.app, claims, token)
    )
    await record_token_use(
        request.app, claims, address=request.client.host if request.client else None,
        client=request.headers.get("user-agent"), route=request_route(request.scope, request.method),
    )
    try:
        if agent_token:
            await directory.note_epoch()  # the other tokens' check read it (caller_context)
        profile = await directory.agent(auth.tenant_id, agent)
        if agent_token and (profile is None or f"agent:{profile.id}" not in _audiences(claims)):
            # The cache may hold an agent deleted since and made again under the same address, or miss one
            # made within the minute: the token's agent decides, so read it once more before refusing.
            profile = await directory.agent(auth.tenant_id, agent, fresh=True)
        user = await directory.user(auth.user_id) if profile is not None else None
        # The app's sign-in on the device the token names: a sign-out ends its access tokens at once.
        signed_out = (
            agent_token and profile is not None and f"agent:{profile.id}" in _audiences(claims)
            and await directory.device_signed_out(
                str(claims.get("did") or ""), user_id=auth.user_id, agent_id=profile.id,
            )
        )
    except AgentLookupError as exc:
        raise GatewayError(
            status_code=503,
            message="The agent could not be looked up; try again.",
            error_type="server_error",
            code="agent_lookup_failed",
        ) from exc
    if profile is None:
        raise GatewayError(status_code=404, message=f"No agent '{agent}'.", code="agent_not_found")
    if agent_token and (sign_in_ended_before(claims, user) or signed_out):
        raise GatewayError(
            status_code=401, message="This sign-in has ended. Sign in again.", code="sign_in_ended",
        )

    if agent_token and f"agent:{profile.id}" not in _audiences(claims):
        raise GatewayError(
            status_code=403,
            message="This token is for another agent.",
            error_type="permission_error",
            code="agent_mismatch",
        )
    # Groups here only grant (``grant_groups``); the access rules take no groups and can only deny. A failed
    # read is no group, so fewer grants: it fails closed, and no rule is skipped (0.15c).
    groups_resolver = getattr(request.app.state, "group_membership_resolver", None)
    groups = (await groups_resolver.resolve(auth.user_id) or ()) if groups_resolver is not None else ()
    decision = await decide(
        profile, user_id=auth.user_id, user=user, groups=groups, registry=registry, while_off=while_off,
    )
    if not decision.allowed:
        raise GatewayError(
            status_code=decision.status_code,
            message=decision.message,
            error_type="permission_error",
            code=decision.code,
        )
    if not agent_token and not decision.maintainer:
        raise GatewayError(
            status_code=403,
            message="Use an agent token: sign in to the agent (POST /api/agent-tokens).",
            error_type="permission_error",
            code="agent_token_required",
        )
    return auth, AgentRequest(
        agent=profile,
        device_id=str(claims["did"]) if claims.get("did") else None,
        conversation_id=_header_id(request, CONVERSATION_HEADER),
        turn_id=_header_id(request, TURN_HEADER),
        developer_mode=bool(claims.get("dev")),
        maintainer=decision.maintainer,
        pii_mode=_pii_mode(request),
    )


def _tool_name(tool: Any) -> str:
    return str((tool.get("function") or {}).get("name") or "") if isinstance(tool, dict) else ""


def hold_back(
    payload: dict[str, Any], allowed: frozenset[str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The request without the tools *allowed* does not name, and those tools.

    The model never sees a held tool, and a ``tool_choice`` that named one becomes ``auto``; with no tool
    left, the request has none.
    """
    tools = payload.get("tools") or []
    held = [t for t in tools if isinstance(t, dict) and _tool_name(t) not in allowed]
    if not held:
        return payload, []
    kept = [t for t in tools if not (isinstance(t, dict) and _tool_name(t) not in allowed)]
    shaped = dict(payload)
    if not kept:
        for field in ("tools", "tool_choice", "parallel_tool_calls"):
            shaped.pop(field, None)
        return shaped, held
    shaped["tools"] = kept
    choice = shaped.get("tool_choice")
    if isinstance(choice, dict) and _tool_name(choice) in {_tool_name(t) for t in held}:
        shaped["tool_choice"] = "auto"
    return shaped, held


#: The reasoning levels, lowest first (the scale the model adapter knows).
REASONING_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def reasoning_max(profile: AgentProfile) -> str | None:
    """The highest reasoning level the agent's version allows (``ui.reasoning.max``); ``None``: no cap.

    Anything that is not a level of the scale means no cap.
    """
    reasoning = profile.ui.get("reasoning") if isinstance(profile.ui, dict) else None
    top = reasoning.get("max") if isinstance(reasoning, dict) else None
    return top if isinstance(top, str) and top in REASONING_LEVELS else None


def cap_reasoning(payload: dict[str, Any], top: str | None) -> dict[str, Any]:
    """The request with its ``reasoning_effort`` held to *top*: lowered when above, set when missing.

    A level at or below the cap stays; so does everything when there is no cap. A value that is not on
    the scale counts as above it: the server decides, the client is the second line.
    """
    if top is None:
        return payload
    effort = payload.get("reasoning_effort")
    if isinstance(effort, str) and effort in REASONING_LEVELS and (
        REASONING_LEVELS.index(effort) <= REASONING_LEVELS.index(top)
    ):
        return payload
    return {**payload, "reasoning_effort": top}


def apply_agent(
    profile: AgentProfile, payload: dict[str, Any], *, local_mcp: bool = False, local_skills: bool = False,
    accepted_sdk: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The request body as the agent's version shapes it, and the tools it held back.

    Tools outside the host tool contract are held back, not refused: an app updated with new tools keeps
    working with the ones the agent allows, and the new ones wait for review (``agent_manifests``). Unless
    the device may attach local MCP servers (*local_mcp*): their tools are in no contract, and the tool mode
    treats them as unclassified. With no contract at all nothing is held back, and every tool is
    unclassified: the gateway marks its calls for the client to ask (``faden.approval_required``).

    The SDKs' own tools (``tool_classes.SDK_TOOLS``) are not the app's: the contract never holds back the
    ones the profile allows, and the ones it does not allow (*local_mcp*, *local_skills*:
    ``tool_classes.sdk_tools_allowed``) are held back with or without a contract.

    An SDK tool an admin accepted for this agent (*accepted_sdk*, ``tool_classes.accepted_sdk_tools``) is not
    held back by the contract either; one only declared is, as any tool the contract does not list.

    The version's ``ui.reasoning.max`` caps ``reasoning_effort``: see ``cap_reasoning``.
    """
    if "session_id" in payload:
        raise GatewayError(
            status_code=400,
            message="An agent's conversation stays on the device: session_id is not accepted here.",
            code="session_not_supported",
            param="session_id",
        )
    sdk_allowed = tool_classes.sdk_tools_allowed(local_mcp=local_mcp, local_skills=local_skills)
    names = {_tool_name(t) for t in payload.get("tools") or [] if isinstance(t, dict)}
    # The SDKs' tools the profile does not allow: held back whatever the contract says (see tool_classes).
    payload, held = hold_back(payload, frozenset(names - (tool_classes.SDK_TOOL_NAMES - sdk_allowed)))
    if profile.host_tool_contract and not local_mcp:
        # The SDKs' tools are theirs, not host tools the contract lists: the allowed ones are never held back.
        # An accepted SDK tool passes; the SDKs' reserved names stay with the profile's switches above.
        passes = profile.host_tools | sdk_allowed | (accepted_sdk - tool_classes.SDK_TOOL_NAMES)
        payload, more = hold_back(payload, passes)
        held += more
    shaped = cap_reasoning(dict(payload), reasoning_max(profile))
    if profile.model_alias:
        shaped["model"] = profile.model_alias
    elif shaped.get("model") in (None, "", SDK_MODEL_PLACEHOLDER):
        # The SDKs leave the model to the agent; an agent made without one cannot answer until it has one.
        raise GatewayError(
            status_code=409,
            message="The agent has no model yet: its maintainers pick one in the console "
            "(the agent's Definition, Model).",
            code="agent_has_no_model",
            param="model",
        )
    # Each picture the app sent, by its first bytes, refused (400) at the place the app put it: the instructions go
    # first below, and the gateway's own checks after this see the messages one place further on.
    picture_check.checked({"messages": shaped.get("messages")})
    if profile.instructions:
        messages = shaped.get("messages")
        if isinstance(messages, list):
            shaped["messages"] = [{"role": "system", "content": profile.instructions}, *messages]
    return shaped, held


async def _keep_held(
    request: Request, auth: AuthContext, agent: AgentRequest, held: list[dict[str, Any]],
) -> None:
    """The held-back tools, for the agent's review: once in a while per tool set, never failing the chat.

    On a session of their own: the request's may still serve a stream.
    """
    # The SDKs' own tools the profile switched off are not the app's tools to review: listing them would not allow them.
    manifest = agent_manifests.held_manifest([t for t in held if _tool_name(t) not in tool_classes.SDK_TOOL_NAMES])
    digest = agent_manifests.sha256_of(manifest)
    if not manifest["tools"] or agent_manifests.recently_recorded(agent.id, digest):
        return
    try:
        async with request.app.state.db_session_factory() as own:
            await agent_manifests.record(
                own, tenant_id=auth.tenant_id, agent_id=agent.id, user_id=auth.user_id,
                device_id=agent.device_id, manifest=manifest, source="request",
            )
    except Exception:  # the answer matters more than the note
        logger.warning("Could not keep the tools held back for agent %s", agent.id, exc_info=True)


@router.post("/v1/agents/{agent}/chat/completions", response_model=None)
async def agent_chat_completions(
    request: Request,
    caller: Annotated[tuple[AuthContext, AgentRequest], Depends(agent_request)],
    service: Annotated[GatewayService, Depends(get_gateway_service)],
) -> Response:
    """OpenAI-compatible chat under the agent's rules; streamed or whole.

    Tools the agent's contract does not list are held back: ``X-Faden-Held-Tools`` names them.
    """
    auth, agent = caller
    # Its knowledge searches stay within the collections it was given; with none, what its person may read.
    auth = dataclasses.replace(auth, knowledge=tuple(agent.agent.knowledge) or None)
    held: list[dict[str, Any]] = []
    # The SDK tools an admin accepted for this agent pass its contract (the class rows, at most 30 s old).
    # While no accept counts (0.7.5) the rows are not read here. Rows that cannot be read accept nothing:
    # the pipeline reads them again, and every call that would run asks (owner decision, 28 Dec 2026).
    accepted: frozenset[str] = frozenset()
    if tool_classes.SDK_ACCEPTED_COUNTS:
        rows = await service.tenant_class_rules(auth.tenant_id)
        accepted = tool_classes.accepted_sdk_tools(rows if rows is not None else (), agent.agent.id)

    def prepare(payload: dict[str, Any]) -> dict[str, Any]:
        shaped, held_now = apply_agent(
            agent.agent, payload, local_mcp=agent.local_mcp_allowed, local_skills=agent.local_skills_allowed,
            accepted_sdk=accepted,
        )
        held.extend(held_now)
        return shaped

    response = await serve_chat_completions(request, auth=auth, service=service, agent=agent, prepare=prepare)
    if held:
        response.headers[HELD_TOOLS_HEADER] = ",".join(sorted({_tool_name(t) or "?" for t in held}))
        await _keep_held(request, auth, agent, held)
    return response


@router.post("/v1/agents/{agent}/images/generations", response_model=None)
async def agent_images(
    request: Request,
    caller: Annotated[tuple[AuthContext, AgentRequest], Depends(agent_request)],
    service: Annotated[GatewayService, Depends(get_gateway_service)],
) -> Response:
    """Pictures for an agent's tools (a slide's picture): the tenant's image model, under its access."""
    auth, agent = caller
    return await serve_images(request, auth=auth, service=service, agent=agent)


#: A BCP 47 language tag, as the SDKs and the console write them: "de", "de-AT", "zh-Hans".
_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8}){0,3}$")


async def _user_language(request: Request, user_id: str) -> str | None:
    """The language the user picked for every client; ``None``: none picked, or it cannot be read now."""
    try:
        return await request.app.state.agent_directory.user_language(user_id)
    except AgentLookupError:
        return None


class UserSettings(BaseModel):
    """What a client may change about its user: what every client of theirs shares."""

    model_config = ConfigDict(extra="forbid")

    #: The language the user picked in a client's settings; ``None``: each client follows its host's.
    language: str | None = Field(default=None, max_length=35)


@router.get("/v1/agents/{agent}/profile")
async def agent_profile(
    request: Request,
    caller: Annotated[tuple[AuthContext, AgentRequest], Depends(agent_report_request)],
    dao: Annotated[GatewayDAO, Depends()],
) -> dict[str, Any]:
    """What the SDK caches about the agent: never its instructions, only their hash.

    Also while the agent is turned off: ``enabled`` says so, and its other routes answer ``agent_disabled``.
    """
    auth, agent = caller
    profile = agent.agent
    language = await _user_language(request, auth.user_id)
    tenant_policy = await dao.get_tenant_policy(auth.tenant_id)
    tenant_allows = bool(getattr(tenant_policy, "allow_mode_override", False)) if tenant_policy else False
    default, highest = profile.levels()
    ceiling = await tool_mode_ceiling(request, auth, profile)
    top = tool_classes.limited(ceiling, highest)
    found = await approval_settings.current(dao.session.bind)
    # Bypass only to clients that announce it (sdk/40 §3 rule 5) and only where it may be chosen; any other
    # Other clients see Auto as the highest level. Since the second sign-in (sdk/41), only clients that
    # also announce the step-up: an older one sees the block, but never Bypass allowed.
    supported = client_supports(request)
    supports_bypass = SUPPORTS_BYPASS in supported
    supports_step_up = SUPPORTS_STEP_UP in supported
    # The grant limits of extensions narrow the longest grant; one that fails leaves no grant to offer (0).
    try:
        limits: grants.Limits | None = await grant_limits(request, auth, profile)
    except grants.LimitsUnavailableError:
        limits = None
    offered = (
        supports_bypass and supports_step_up and limits is not None
        and bypass_offered(profile, ceiling, found)
    )
    bypass = tool_classes.ToolMode.BYPASS
    shown_max = highest if highest is not bypass or offered else tool_classes.ToolMode.AUTO
    longest = (
        grants.longest(profile, limits.longest(found.longest_grant_minutes)) if limits is not None else 0
    )
    approvals: dict[str, Any] = {
        "standing": list(profile.standing) if profile.standing is not None else None,
        "longest_grant_minutes": longest,
        "grant_classes": [
            c for c in grants.GRANT_CLASSES if profile.grant_classes is None or c in profile.grant_classes
        ],
    }
    if supports_bypass:
        # What the Bypass confirmation says: whether it may be chosen, for how long at most, what is recorded.
        approvals["bypass"] = {
            "allowed": offered, "longest_minutes": longest,
            "evidence": limits.evidence("bypass") if limits is not None else grants.EVIDENCE["bypass"],
            # Switching it on needs a fresh sign-in in the browser (sdk/41): where the app starts one, and how
            # old it may be. There is no setting to switch it off.
            "step_up": {"required": True, "max_age": step_up.MAX_AGE_S, "start": step_up.START},
        }
    return {
        "object": "agent.profile",
        "id": profile.id,
        "slug": profile.slug,
        "name": profile.name,
        "version": profile.version,
        "draft": not profile.published,
        # Whether the agent is on (sdk/51 8.3). Turned off, every route of it but this one, the events and the
        # manifest answers 403 ``agent_disabled``; the SDK stops its turns and grants and says so.
        "enabled": profile.enabled,
        "model": profile.model_alias,
        # Whether that model sees pictures, so the SDK sends a tool's picture (a rendered slide) or not.
        "vision": await dao.alias_vision(profile.model_alias) if profile.model_alias else None,
        # How many tokens that model takes (null: not known), so the SDK sizes its context to it (0.7.2 K).
        "context_length": (
            await dao.alias_context_length(profile.model_alias) if profile.model_alias else None
        ),
        # Which thinking levels that model tells apart (null: not known; 0.7.2 I.2).
        "reasoning_levels": (
            (await dao.alias_reasoning_levels([profile.model_alias])).get(profile.model_alias)
            if profile.model_alias else None
        ),
        # Whether its tools can make pictures (an image model is set up for the tenant). Never while image
        # generation is off in this version (``image_generation``): the SDKs then offer no picture tools.
        "images": image_generation.ENABLED and await dao.image_alias(auth.tenant_id) is not None,
        "instructions_sha256": profile.instructions_sha256,
        "host_tool_contract": list(profile.host_tool_contract),
        # The SDK's own tools this server knows for the tenant and agent, with their class: core's defaults and
        # the ones an admin accepted from the SDK's declaration (``sdk_tools`` in the manifest). One not listed
        # is unknown here, and held back where the agent has a contract.
        "sdk_tools": tool_classes.sdk_tools_of(tool_classes.Classifier(
            rules=await tool_classes.class_rules.for_tenant(dao.session, auth.tenant_id),
            contract={str(t.get("name", "")): str(t.get("risk") or "") for t in profile.host_tool_contract},
            agent_id=profile.id,
        )),
        "server_tools": list(profile.server_tools) if profile.server_tools is not None else None,
        "knowledge": list(profile.knowledge),
        "local_mcp": {
            "mode": profile.local_mcp_mode,
            # The user's developer mode lets them attach any local server,
            # unless an Enterprise lock says otherwise (in ``extensions``).
            "developer_mode": agent.developer_mode,
            # Whether such a server may be reached over plain http on the local network (sdk/51 F05): the
            # agent's ``allow`` or ``deny``, which developer mode does not override. The SDK keeps to it.
            "plain_http": profile.local_mcp_plain_http,
        },
        # Whether the person's own skills, kept on the device, may run (sdk/50 R3-7): ``allow``, or the user's
        # developer mode, as for local MCP. The SDK runs them; the gateway does nothing else with this.
        "local_skills": {
            "mode": profile.local_skills_mode,
            "developer_mode": agent.developer_mode,
        },
        # Sessions start in the agent's default level (sdk/38 §5); the SDK sends its session's mode
        # (X-Faden-Tool-Mode), never wider than the ceiling: the narrowest of the agent's highest level
        # (``max``) and the EE ceilings. An agent that goes up to Auto adds no ceiling.
        "tool_modes": {
            "default": tool_classes.narrowest(default, top).value,
            "ceiling": top.value if top else None,
            "max": shown_max.value,
            "open_world_enforced": tool_classes.OPEN_WORLD_ENFORCED,
        },
        # What the agent's approval card may offer (sdk/38 §5, §7): its standing approvals (``None``: any),
        # the longest grant (the agent's, never past the installation's) and the classes a grant may cover.
        # The gateway applies them again to each grant.
        "approvals": approvals,
        # Whether the conversation's own PII mode (X-Faden-PII-Mode) is applied: the agent's
        # setting, or the tenant's when the agent has none.
        "pii": {
            "allow_mode_override": profile.pii_allow_mode_override,
            "mode_switch_allowed": mode_switch_allowed(
                tenant_default=tenant_allows, agent_setting=profile.pii_allow_mode_override,
            ),
        },
        "ui": profile.ui,
        # Whether the Skills module runs here: the SDK shows a skill picker (GET .../skills) only then.
        "skills": skills_client_for(request) is not None,
        # The signed-in user's own settings every client shares: the language they picked (or ``None``).
        "user": {"language": language},
        "extensions": profile.extensions,
        "required_client_modules": registry.client_modules(profile.extensions),
        "edition": registry.edition,
        "features": sorted({
            *registry.features, "host_tools.dispatch_check", tool_classes.SDK_TOOLS_DECLARE_FEATURE,
        }),
        "principal": principal(auth, agent),
    }


class HostToolCheck(BaseModel):
    """A host dispatch check, never an arbitrary gateway tool execution."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    arguments: dict[str, Any] = Field(default_factory=dict)
    #: The session's level; ``bypass`` is checked as Auto here: a command is not a call a grant covers.
    tool_mode: Literal["off", "read_only", "ask", "auto", "bypass"]
    origin: Literal["user_command", "user_history", "model_tool"] = "user_command"
    call_id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[\x20-\x7e]+$")
    phase: Literal["prepare", "dispatch"] = "prepare"
    schema_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prepared_profile: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    prepared_arguments: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    prepared_decision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


@router.post("/v1/agents/{agent}/tools/check", response_model=None)
async def agent_host_tool_check(
    request: Request,
    caller: Annotated[tuple[AuthContext, AgentRequest], Depends(agent_request)],
    service: Annotated[GatewayService, Depends(get_gateway_service)],
    dao: Annotated[GatewayDAO, Depends()],
) -> Response:
    """Current central policy for one host call; no model/tool execution.

    This is not a signed grant or a substitute for native permissions. Clients
    recheck after approval, compare all three preparation stamps and stop on
    change. Normal profile/access/rule cache boundaries still apply.
    """
    auth, agent = caller
    raw = await request.body()
    if len(raw) > 524288:
        raise GatewayError(
            status_code=413,
            message="The command is too large.",
            code="command_too_large",
        )
    try:
        check = HostToolCheck.model_validate_json(raw)
        if check.origin == "model_tool" and not check.call_id:
            raise ValueError("A model host call needs its call id.")
        # Bind attribution as well as arguments across the human wait. Legacy
        # callers treat stamps as opaque and retain their unchanged wire.
        arguments_stamp = stamp(
            {"arguments": check.arguments, "origin": check.origin, "call_id": check.call_id},
        )
    except (ValidationError, ValueError, RecursionError) as exc:
        raise GatewayError(
            status_code=400,
            message="Invalid host command check.",
            code="invalid_host_command",
        ) from exc
    profile_stamp = stamp(
        {
            "version": agent.agent.version,
            "contract": agent.agent.host_tool_contract,
            "instructions": agent.agent.instructions_sha256,
            "principal": principal(auth, agent),
        },
    )
    row = next(
        (t for t in agent.agent.host_tool_contract if t.get("name") == check.name), {},
    )
    # A command a person starts runs a host tool by itself, so its schema must be pinned in the published contract. A
    # model's call (``model_tool``) is the model's tool call already offered under the contract: its check adds the
    # current policy right before it runs and binds the call's id; an agent whose contract pins no schema keeps its
    # tools. A pinned schema is still compared for every origin.
    if row and not row.get("schema_sha256") and check.origin != "model_tool":
        raise GatewayError(
            status_code=409,
            message="Publish a pinned schema before enabling direct host commands.",
            code="host_schema_required",
        )
    if row.get("schema_sha256") and row["schema_sha256"] != check.schema_sha256:
        raise GatewayError(
            status_code=409,
            message="This tool schema has changed.",
            code="host_schema_changed",
        )
    request_id = str(getattr(request.state, "request_id", None) or uuid.uuid4())
    result, verdict = await service.check_host_tool(
        auth=auth,
        agent=agent,
        name=check.name,
        arguments=check.arguments,
        mode=check.tool_mode,
        request_id=request_id,
    )
    decision_stamp = stamp(result)
    if check.phase == "dispatch" and (
        check.prepared_profile != profile_stamp
        or check.prepared_arguments != arguments_stamp
        or check.prepared_decision != decision_stamp
    ):
        raise GatewayError(
            status_code=409,
            message="The command or its policy changed. Review it again.",
            code="host_command_changed",
        )
    decision_id = None
    if verdict is not None:
        decision_id, _ = await gov.record(
            dao.session,
            gov.GovernanceContext(
                stage=gov.GovernanceStage.TOOL,
                tenant_id=auth.tenant_id,
                user_id=auth.user_id,
                agent_id=agent.id,
                session_id=agent.conversation_id,
                request_id=request_id,
                tool_id=check.name,
                arguments=check.arguments,
            ),
            verdict,
            text=None,
        )
    dao.session.add(
        AgentClientEvent(
            tenant_id=auth.tenant_id,
            agent_id=agent.id,
            user_id=auth.user_id,
            device_id=agent.device_id,
            conversation_id=agent.conversation_id,
            type="host_tool.checked",
            data={
                "tool": check.name,
                "phase": check.phase,
                "origin": check.origin,
                **({"call_id": check.call_id} if check.call_id else {}),
                "decision": result["decision"],
                "tool_class": result["tool_class"],
            },
        ),
    )
    await dao.session.commit()
    return JSONResponse(
        {
            **result,
            "profile_stamp": profile_stamp,
            "arguments_stamp": arguments_stamp,
            "decision_stamp": decision_stamp,
            "decision_id": str(decision_id) if decision_id else None,
            "principal": principal(auth, agent),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/v1/agents/{agent}/models")
async def agent_models(
    caller: Annotated[tuple[AuthContext, AgentRequest], Depends(agent_request)],
    service: Annotated[GatewayService, Depends(get_gateway_service)],
) -> Response:
    """The agent's model, in the OpenAI list shape; the tenant's models when it names none.

    The agent's own entry says, as the tenant's list does, whether the model sees pictures and how many
    tokens it takes (``context_length``, null when not known; 0.7.2 K).
    """
    auth, agent = caller
    if agent.agent.model_alias:
        alias = agent.agent.model_alias
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {
                        "id": alias, "object": "model", "created": 0, "owned_by": "faden",
                        "vision": await service.dao.alias_vision(alias),
                        "context_length": await service.dao.alias_context_length(alias),
                        "reasoning_levels": (await service.dao.alias_reasoning_levels([alias])).get(alias),
                    },
                ],
            },
        )
    try:
        return JSONResponse(await service.list_models(auth))
    except GatewayError as exc:
        return _error(exc)


# -- tools ----------------------------------------------------------------------------

#: The longest tool description the list carries; a server writes it, so it is bounded.
TOOL_DESCRIPTION_MAX = 500


@router.get("/v1/agents/{agent}/tools")
async def agent_tools(
    caller: Annotated[tuple[AuthContext, AgentRequest], Depends(agent_request)],
    service: Annotated[GatewayService, Depends(get_gateway_service)],
) -> dict[str, Any]:
    """The MCP tools of the caller's tenant on this server, for a "from your server" list.

    Names and descriptions only, never how a server is reached. ``server``: the server's name as the
    console shows it. ``allowed``: the agent's version lets the model be offered the tool
    (``server_tools``). ``enabled``: the administrator has the tool and its server switched on in the
    MCP Hub; a tool switched off is listed too. Gateway tools (current time, knowledge, attachments)
    are not MCP tools and are left out. Sorted by server, then name. With no MCP module the list is
    empty; with the MCP service failing it is a gateway error, as the skills list gives.
    """
    auth, agent = caller
    client = service.mcp_client
    try:
        listing = await client.list_tools(auth.tenant_id) if client is not None else []
    except MCPUnavailableError as exc:
        logger.warning("Could not list the MCP tools for agent %s (reached: %s)", agent.id, exc.reached)
        raise GatewayError(
            status_code=502 if exc.reached else 503,
            message="The tools could not be listed right now; try again.",
            error_type="server_error",
            code="mcp_unavailable",
        ) from exc
    tools: list[dict[str, Any]] = []
    for entry in listing:
        name = str(entry.get("qualified_name") or "")
        if not name.startswith(MCP_TOOL_PREFIX):
            continue
        description = entry.get("description")
        tools.append({
            "name": name,
            "server": str(entry.get("server_name") or ""),
            "description": description.strip()[:TOOL_DESCRIPTION_MAX] if isinstance(description, str) else "",
            "allowed": agent.allows_server_tool(name),
            "enabled": entry.get("enabled") is True,
        })
    tools.sort(key=lambda tool: (tool["server"], tool["name"]))
    return {"tools": tools}


# -- skills ---------------------------------------------------------------------------

#: How many skills one list holds at most, and by default.
SKILLS_LIMIT_MAX = 100
SKILLS_LIMIT_DEFAULT = 50
#: The longest search for a skill.
SKILLS_QUERY_MAX = 200


def _skills_query(request: Request) -> tuple[str | None, int]:
    """The list's ``q`` and ``limit``, refused in the gateway's error shape when out of bounds."""
    query = (request.query_params.get("q") or "").strip() or None
    if query is not None and len(query) > SKILLS_QUERY_MAX:
        raise GatewayError(
            status_code=400,
            message=f"q may be {SKILLS_QUERY_MAX} characters at most.",
            code="invalid_query",
            param="q",
        )
    raw = (request.query_params.get("limit") or "").strip()
    try:
        limit = int(raw) if raw else SKILLS_LIMIT_DEFAULT
    except ValueError:
        limit = 0
    if not 1 <= limit <= SKILLS_LIMIT_MAX:
        raise GatewayError(
            status_code=400,
            message=f"limit must be a whole number from 1 to {SKILLS_LIMIT_MAX}.",
            code="invalid_query",
            param="limit",
        )
    return query, limit


@router.get("/v1/agents/{agent}/skills")
async def agent_skills(
    request: Request,
    caller: Annotated[tuple[AuthContext, AgentRequest], Depends(agent_request)],
) -> dict[str, Any]:
    """The skills its person may pick in the agent's chats (a chat request's ``skills``), for a picker.

    What the console chat's picker lists for them -- their own, the tenant's, those shared with them or one
    of their groups; published and switched on -- and only what a picker shows, never their instructions.
    ``q`` searches, ``limit`` (1-100, 50) bounds the list. With no Skills module on this server the list is
    empty and ``available`` false.
    """
    auth, agent = caller
    query, limit = _skills_query(request)
    client = skills_client_for(request)
    if client is None:
        return {"object": "list", "available": False, "data": []}
    resolver = getattr(request.app.state, "group_membership_resolver", None)
    groups = tuple(await resolver.resolve(auth.user_id) or ()) if resolver is not None else ()
    try:
        found = await client.list_usable(
            tenant_id=auth.tenant_id, user_id=auth.user_id, group_ids=groups, query=query, limit=limit,
        )
    except SkillsUnavailableError as exc:
        logger.warning("Could not list the skills of user %s for agent %s: %s", auth.user_id, agent.id, exc)
        raise GatewayError(
            status_code=502 if exc.reached else 503,
            message="The skills could not be listed right now; try again.",
            error_type="server_error",
            code="skills_unavailable",
        ) from exc
    return {"object": "list", "available": True, "data": [dataclasses.asdict(skill) for skill in found]}


# -- events -------------------------------------------------------------------------


#: Who started a tool call: the model, the user, or a UI module by its plugin name.
_TRIGGER_PATTERN = r"^(model|user|module:[a-z0-9][a-z0-9-]{0,62})$"


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid")

    occurred_at: datetime | None = None
    conversation_id: str | None = Field(default=None, max_length=128, pattern=_ID.pattern)


#: The SHA-256 of a call's arguments as the device's audit log hashes them (sdk/51 8.10): the arguments' JSON
#: text exactly as the tool call carried it, UTF-8, in lowercase hex. Kept as sent, never recomputed: it ties
#: the server's record to the device's log entry, and carries nothing of the arguments.
_ARGUMENTS_SHA256 = r"^[0-9a-f]{64}$"


class ToolExecuted(_Event):
    """A tool ran on the device: which, where, how long, and how it ended."""

    type: Literal["tool.executed"]
    tool: str = Field(max_length=128)
    source: Literal["host", "mcp", "gateway"] | None = None
    server: str | None = Field(default=None, max_length=128)
    duration_ms: int = Field(ge=0)
    outcome: Literal["ok", "error", "denied", "cancelled"]
    #: What started the call: the model, the user, or a UI module (``module:<plugin>``).
    trigger: str | None = Field(default=None, pattern=_TRIGGER_PATTERN)
    arguments_sha256: str | None = Field(default=None, pattern=_ARGUMENTS_SHA256)


class ApprovalDecided(_Event):
    """A tool call that needed approval was decided: by the user, or by an approval that stood."""

    type: Literal["approval.decided"]
    tool: str = Field(max_length=128)
    decision: Literal["approved", "denied", "timeout"]
    #: How long the user took; none when nobody was asked.
    wait_ms: int | None = Field(default=None, ge=0)
    #: What let an approved call through: the user for this call, this chat, always on the device, the
    #: app's bypass mode (development and trusted automation), or a grant (``grant_id``, sdk/38 §6).
    scope: Literal["once", "chat", "always", "bypass", "grant"] | None = None
    grant_id: uuid.UUID | None = None
    #: What started the call: the model, the user, or a UI module (``module:<plugin>``).
    trigger: str | None = Field(default=None, pattern=_TRIGGER_PATTERN)
    arguments_sha256: str | None = Field(default=None, pattern=_ARGUMENTS_SHA256)


class LocalMcpAttached(_Event):
    """A local MCP server was attached, and the tools it offers."""

    type: Literal["local_mcp.attached"]
    label: str = Field(max_length=128)
    command: str | None = Field(default=None, max_length=512)
    url: str | None = Field(default=None, max_length=512)
    tools: list[str] = Field(default_factory=list, max_length=500)


#: An HTTP server's origin over plain http, ``http://host[:port]``: no user, path, query or fragment, so no
#: secret or content travels in the event (ASVS 5.0 V2.2.1).
_PLAIN_HTTP_SOURCE = r"^http://[A-Za-z0-9._~%\[\]:-]+$"


class LocalMcpPlainHttp(_Event):
    """A person switched plain http on the local network on or off for one of their MCP servers (sdk/51 F05).

    The SDK sends it only where the profile's ``features`` list ``client_events.local_mcp_plain_http``.
    """

    type: Literal["local_mcp.plain_http"]
    #: The server's source: its origin.
    source: str = Field(max_length=300, pattern=_PLAIN_HTTP_SOURCE)
    state: Literal["on", "off"]


class SessionStats(_Event):
    """Counts of one local session, and the local retention settings."""

    type: Literal["session.stats"]
    turns: int = Field(ge=0)
    compactions: int = Field(default=0, ge=0)
    retention_sessions: int | None = Field(default=None, ge=0)
    retention_days: int | None = Field(default=None, ge=0)


ClientEvent = Annotated[
    ToolExecuted | ApprovalDecided | LocalMcpAttached | LocalMcpPlainHttp | SessionStats,
    Field(discriminator="type"),
]


def _event_data(event: BaseModel) -> dict[str, Any]:
    """What an event keeps beside its type and times.

    ``arguments_sha256`` only when sent, so an older SDK's events keep their shape.
    """
    data = event.model_dump(mode="json", exclude={"type", "occurred_at", "conversation_id"})
    if data.get("arguments_sha256") is None:
        data.pop("arguments_sha256", None)
    return data


class ClientEvents(BaseModel):
    """A batch of what the SDK did -- names, counts, outcomes; never content."""

    model_config = ConfigDict(extra="forbid")

    events: list[ClientEvent] = Field(min_length=1, max_length=100)


@router.post("/v1/agents/{agent}/events", status_code=status.HTTP_202_ACCEPTED, response_model=None)
async def agent_events(
    request: Request,
    caller: Annotated[tuple[AuthContext, AgentRequest], Depends(agent_report_request)],
    dao: Annotated[GatewayDAO, Depends()],
) -> Response:
    """Store the SDK's content-free events for usage and audit; also while the agent is turned off."""
    auth, agent = caller
    try:
        batch = ClientEvents.model_validate_json(await request.body())
    except ValidationError as exc:
        return error_response(
            status_code=400,
            message=validation_message(exc),
            error_type="invalid_request_error",
            code="invalid_events",
        )
    dao.session.add_all([
        AgentClientEvent(
            tenant_id=auth.tenant_id,
            agent_id=agent.id,
            user_id=auth.user_id,
            device_id=agent.device_id,
            conversation_id=event.conversation_id or agent.conversation_id,
            type=event.type,
            data=_event_data(event),
            occurred_at=event.occurred_at,
        )
        for event in batch.events
    ])
    await dao.session.commit()
    return JSONResponse({"accepted": len(batch.events)}, status_code=status.HTTP_202_ACCEPTED)


# -- the user's settings ---------------------------------------------------------------


@router.patch("/v1/agents/{agent}/user", response_model=None)
async def agent_user(
    request: Request,
    caller: Annotated[tuple[AuthContext, AgentRequest], Depends(agent_request)],
) -> Response:
    """Keep the user's own settings that every client shares: the language they picked in a panel's settings.

    The user's, from their own token: it goes into their preferences, where the console keeps its language
    too. ``{"language": null}`` forgets it (each client follows its host's again); a body without it changes
    nothing.
    """
    auth, _agent = caller
    try:
        update = UserSettings.model_validate_json(await request.body() or b"{}")
    except ValidationError as exc:
        return error_response(
            status_code=400,
            message=validation_message(exc),
            error_type="invalid_request_error",
            code="invalid_user_settings",
        )
    directory = request.app.state.agent_directory
    if "language" in update.model_fields_set:
        if update.language is not None and not _LANGUAGE_TAG.match(update.language):
            return error_response(
                status_code=400,
                message="language must be a language tag such as de, de-AT or zh-Hans, or null.",
                error_type="invalid_request_error",
                code="invalid_language",
            )
        try:
            kept = await directory.set_language(auth.user_id, update.language)
        except AgentLookupError:
            kept = False
        if not kept:
            return error_response(
                status_code=503,
                message="The language could not be kept right now; it still holds on this device.",
                error_type="server_error",
                code="user_settings_unavailable",
            )
    return JSONResponse({"object": "agent.user", "language": await _user_language(request, auth.user_id)})


# -- what the app brings --------------------------------------------------------------


@router.put("/v1/agents/{agent}/manifest", response_model=None)
async def agent_manifest(
    request: Request,
    caller: Annotated[tuple[AuthContext, AgentRequest], Depends(agent_report_request)],
    dao: Annotated[GatewayDAO, Depends()],
) -> Response:
    """Keep what the app brings -- its tools with their classes, its context and defaults -- for review.

    Sent by the SDK when it starts; the same manifest again is only counted. Nothing in it changes what the
    agent may do: its maintainers compare it with the contract in the console and take in what they accept.

    Its ``device`` block (sdk/51 8.3) is the device's, not the app's: kept per device, the latest report
    replacing the one before, and left out of the manifest compared across devices (and of its ``sha256``).
    Taken also while the agent is turned off.
    """
    auth, agent = caller
    body = await request.body()
    if len(body) > agent_manifests.MAX_MANIFEST_BYTES:
        return error_response(
            status_code=413,
            message=f"A manifest may be {agent_manifests.MAX_MANIFEST_BYTES} bytes at most.",
            error_type="invalid_request_error",
            code="manifest_too_large",
        )
    try:
        manifest = agent_manifests.AppManifest.model_validate_json(body)
    except ValidationError as exc:
        return error_response(
            status_code=400, message=validation_message(exc), error_type="invalid_request_error",
            code="invalid_manifest",
        )
    if manifest.device is not None and agent.device_id:
        # A token with no device (a maintainer's own) has no device to keep it for.
        await agent_manifests.keep_device(
            dao.session, tenant_id=auth.tenant_id, agent_id=agent.id, user_id=auth.user_id,
            device_id=agent.device_id, device=manifest.device,
        )
    try:
        digest, new = await agent_manifests.record(
            dao.session, tenant_id=auth.tenant_id, agent_id=agent.id, user_id=auth.user_id,
            device_id=agent.device_id, manifest=manifest.stored(), source="app",
        )
    except agent_manifests.ManifestLimitError:
        return error_response(
            status_code=429,
            message=f"The agent keeps {agent_manifests.MAX_MANIFESTS_PER_AGENT} manifests at most.",
            error_type="rate_limit_error",
            code="too_many_manifests",
        )
    return JSONResponse({"sha256": digest, "new": new})


# -- features --------------------------------------------------------------------------


@router.get("/v1/features")
async def features(
    verified: Annotated[tuple[dict[str, Any], str], Depends(get_agent_route_claims)],
) -> dict[str, Any]:
    """The edition and what it offers, for any signed-in caller (agent tokens too)."""
    del verified
    return {
        "edition": registry.edition,
        "features": sorted({
            *registry.features, "host_tools.dispatch_check", tool_classes.SDK_TOOLS_DECLARE_FEATURE,
        }),
    }
