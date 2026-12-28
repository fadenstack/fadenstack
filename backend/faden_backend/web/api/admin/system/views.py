"""Admin system control-plane endpoints."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import json
import logging
import time
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.audit_dao import AuditDAO
from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.dao.system_settings_dao import SystemSettingsDAO
from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.containers import AuditResult
from faden_backend.db.models.system_settings import InfraAgentStatus
from faden_backend.db.models.users import User
from faden_backend.services.docker.client import DockerService
from faden_backend.services.module_registry import module_registry
from faden_backend.services.nodes import NodeControlService
from faden_backend.services.nodes.service import DispatchClaim
from faden_backend.services.nodes import signing as command_signing
from faden_backend.services.nodes import this_host
from faden_backend.services.nodes.service import ProfileNameTaken
from faden_backend.services.nodes.wakeup import get_command_notifier
from faden_backend.services.system_settings import SettingsCrypto, SystemSettingsService
from faden_backend.services.system_settings.executors import AgentApplyExecutor, LocalApplyExecutor
from faden_backend.services.system_settings.runtime_mapping import resolve_runtime_attr
from faden_backend.settings import settings
from faden_backend.web.api.admin.hardware.schema import (
    GpuDeviceDTO,
    GpuInventoryDTO,
    GpuMetricsDTO,
    HardwareDTO,
    VllmImagePresetDTO,
)
from faden_backend.web.api.admin.hardware.views import _build_presets, _VLLM_IMAGES
from faden_backend.web.api.admin.dependencies import audit_action, get_root_mode_active
from faden_backend.web.api.admin.system.schema import (
    AgentApplyRequest,
    AgentApplyResponse,
    AgentDTO,
    AgentHeartbeatRequest,
    AgentRegisterRequest,
    ApplyJobResponse,
    GrafanaWebhookPayloadDTO,
    GrafanaWebhookResponseDTO,
    NodeCommandDTO,
    NodeProfileAssignRequest,
    NodeProfileCreateRequest,
    NodeProfileDTO,
    NodeProfileUpdateRequest,
    NodeCommandIssueRequest,
    NodeCommandTimelineDTO,
    NodeDTO,
    NodeDrainRequest,
    NodeEnrollRequest,
    NodeJoinCollectRequest,
    NodeJoinCollectResponse,
    NodeJoinDecisionRequest,
    NodeJoinRequestCreate,
    NodeJoinRequestCreated,
    NodeJoinRequestDTO,
    NodeEnrollResponse,
    NodeEnrollmentTokenCreateRequest,
    NodeEnrollmentTokenCreateResponse,
    NodeMaintenanceRequest,
    NodeRotateCredentialResponse,
    SettingsSchemaItemDTO,
    SettingsValuesResponse,
    SettingUpdateRequest,
    SettingUpdateResponse,
    WizardApplyRequest,
    WizardApplyResponse,
    WizardStepDTO,
    WizardStepsResponse,
)
from faden_backend.web.api.rbac import require_permission

router = APIRouter()


def get_system_settings_service(
    request: Request,
    dao: SystemSettingsDAO = Depends(),
) -> SystemSettingsService:
    """Build request-scoped system settings service."""
    docker = getattr(request.app.state, "docker", None)
    if docker is None:
        docker = DockerService()
    crypto = SettingsCrypto.from_settings()
    local_executor = LocalApplyExecutor(
        docker,
        compose_file=settings.system_compose_file,
    )
    agent_executor = AgentApplyExecutor()
    return SystemSettingsService(
        dao=dao,
        crypto=crypto,
        local_executor=local_executor,
        agent_executor=agent_executor,
        agent_enabled=settings.system_agent_enabled,
    )


def get_node_control_service(
    request: Request,
    dao: NodeControlDAO = Depends(),
) -> NodeControlService:
    """Build request-scoped node control service."""
    llm_service = getattr(request.app.state, "llm_service", None)
    gateway_sync = getattr(llm_service, "gateway_sync", None)
    return NodeControlService(
        dao=dao,
        pepper=settings.machine_pepper,
        enrollment_ttl_minutes=settings.node_enrollment_ttl_minutes,
        default_command_timeout_sec=settings.node_command_default_timeout_sec,
        gateway_sync=gateway_sync,
    )


def _refuse_unconfirmed_switch_off(key: str, value: object) -> None:
    """A module that asks before it is switched off (provenance) is switched off only by its own route.

    That route (``PUT /api/admin/services/{name}/disable``) needs ``confirm: true`` and records the switch;
    setting the module's flag here would skip both.
    """
    if value is not False:
        return
    attr = resolve_runtime_attr(key)
    for mod in module_registry.list_modules():
        if mod.disable_warning and attr is not None and mod.settings_flag == attr:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "use_module_switch",
                    "message": (
                        f"{key} switches the {mod.display_name} module off. Switch it off under "
                        "Settings > Modules, which asks for confirmation and records it."
                    ),
                },
            )


#: The settings whose every change is recorded with its old and new value (M08: the person-level switch, k,
#: granularity, retention), as ``/api/admin/usage/settings`` records them; and the websites apps may call from.
_RECORDED_WITH_VALUES = ("usage.", "approvals.", "api.app_origins")


async def _values_before(service: SystemSettingsService, keys: list[str]) -> dict[str, object]:
    """The values in force of those of *keys* recorded with their old and new value."""
    return {key: await service.value_of(key) for key in keys if key.startswith(_RECORDED_WITH_VALUES)}


@router.get("/settings/schema", response_model=list[SettingsSchemaItemDTO], name="system_settings_schema")
async def system_settings_schema(
    _user: Annotated[User, Depends(require_permission("system.settings", "read"))],
    service: SystemSettingsService = Depends(get_system_settings_service),
) -> list[SettingsSchemaItemDTO]:
    """Return settings schema metadata for UI rendering."""
    return [SettingsSchemaItemDTO(**item) for item in service.schema()]


@router.get("/settings/values", response_model=SettingsValuesResponse, name="system_settings_values")
async def system_settings_values(
    _user: Annotated[User, Depends(require_permission("system.settings", "read"))],
    service: SystemSettingsService = Depends(get_system_settings_service),
) -> SettingsValuesResponse:
    """Return effective settings values."""
    return SettingsValuesResponse(items=await service.list_values())


@router.put(
    "/settings/values/{key}",
    response_model=SettingUpdateResponse,
    name="system_settings_update",
)
async def system_settings_update(
    key: str,
    body: SettingUpdateRequest,
    user: Annotated[User, Depends(require_permission("system.settings", "update"))],
    root_mode_active: bool = Depends(get_root_mode_active),
    service: SystemSettingsService = Depends(get_system_settings_service),
    audit_dao: AuditDAO = Depends(),
) -> SettingUpdateResponse:
    """Update one setting and run immediate apply when required.

    A ``usage.*`` or ``approvals.*`` setting is recorded with its old and new value (``from``, ``to``), and
    with whether Root Mode was on: turning Bypass off needs none, so the record says it was done without.
    """
    _refuse_unconfirmed_switch_off(key, body.value)
    before = await _values_before(service, [key])
    try:
        result = await service.update_value(
            key=key,
            value=body.value,
            actor_id=user.id,
            root_mode_active=root_mode_active,
            target_host=body.target_host,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc

    metadata: dict[str, object] = {
        "apply_status": result.apply_status,
        "apply_scope": result.apply_scope,
        "apply_job_id": str(result.job_id),
    }
    if key in before:
        metadata |= {"from": before[key], "to": await service.value_of(key), "root_mode": root_mode_active}
    await audit_action(
        action="system.settings.update",
        target_type="system_setting",
        target_id=key,
        result=AuditResult.ALLOW if result.apply_status == "success" else AuditResult.DENY,
        actor_id=user.id,
        severity="high" if root_mode_active or key.startswith("approvals.") else "normal",
        audit_dao=audit_dao,
        metadata_json=json.dumps(metadata, ensure_ascii=False),
    )

    return SettingUpdateResponse(
        key=key,
        apply_status=result.apply_status,
        apply_scope=result.apply_scope,
        apply_job_id=result.job_id,
        messages=result.messages,
    )


@router.get("/apply/{job_id}", response_model=ApplyJobResponse, name="system_apply_job")
async def system_apply_job(
    job_id: str,
    _user: Annotated[User, Depends(require_permission("system.apply", "read"))],
    service: SystemSettingsService = Depends(get_system_settings_service),
) -> ApplyJobResponse:
    """Get apply job status and event timeline."""
    try:
        parsed = uuid.UUID(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid job id.") from exc
    payload = await service.get_apply_job(parsed)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Apply job not found.")
    return ApplyJobResponse(**payload)


@router.get("/wizard/steps", response_model=WizardStepsResponse, name="system_wizard_steps")
async def wizard_steps(
    _user: Annotated[User, Depends(require_permission("system.wizard", "read"))],
) -> WizardStepsResponse:
    """Return static step layout for system initialization wizard."""
    return WizardStepsResponse(
        steps=[
            WizardStepDTO(
                id="host",
                title="Host Target",
                description="Select host/agent execution target.",
                setting_keys=[],
            ),
            WizardStepDTO(
                id="core-data",
                title="Core Data Services",
                description="Postgres and Redis core credentials.",
                setting_keys=["shared.postgres.password", "shared.redis.password"],
            ),
            WizardStepDTO(
                id="auth",
                title="Auth and Secrets",
                description="JWT signing/verification secrets.",
                setting_keys=["faden_backend.users_secret", "faden_gateway.jwt_secret"],
            ),
            WizardStepDTO(
                id="gateway",
                title="LLM Gateway",
                description="Gateway and endpoint integration settings.",
                setting_keys=["api.server.endpoint_url", "api.server.container_name"],
            ),
            WizardStepDTO(
                id="observability",
                title="Langfuse / Grafana / Loki",
                description="Observability credentials and feature switches.",
                setting_keys=[
                    "faden_gateway.langfuse_enabled",
                    "faden_gateway.langfuse_host",
                    "faden_gateway.langfuse_public_key",
                    "faden_gateway.langfuse_secret_key",
                    "shared.grafana.admin_password",
                ],
            ),
            WizardStepDTO(
                id="pii",
                title="PII Protection",
                description="Enable PII detection and configure redaction policy.",
                setting_keys=[
                    "faden_gateway.pii_service_url",
                    "faden_gateway.pii_default_policy",
                ],
            ),
            WizardStepDTO(
                id="verify",
                title="Health Verification",
                description="Confirm resulting service health after applies.",
                setting_keys=[],
            ),
        ]
    )


@router.post("/wizard/apply", response_model=WizardApplyResponse, name="system_wizard_apply")
async def wizard_apply(
    body: WizardApplyRequest,
    user: Annotated[User, Depends(require_permission("system.wizard", "execute"))],
    root_mode_active: bool = Depends(get_root_mode_active),
    service: SystemSettingsService = Depends(get_system_settings_service),
    audit_dao: AuditDAO = Depends(),
) -> WizardApplyResponse:
    """Apply a wizard step payload via shared settings path.

    Each ``usage.*`` setting it changes is recorded on its own, with its old and new value.
    """
    for key, value in body.values.items():
        _refuse_unconfirmed_switch_off(key, value)
    before = await _values_before(service, list(body.values))
    results: list[SettingUpdateResponse] = []
    for key, value in body.values.items():
        result = await service.update_value(
            key=key,
            value=value,
            actor_id=user.id,
            root_mode_active=root_mode_active,
            target_host=body.target_host,
        )
        results.append(
            SettingUpdateResponse(
                key=key,
                apply_status=result.apply_status,
                apply_scope=result.apply_scope,
                apply_job_id=result.job_id,
                messages=result.messages,
            ),
        )
    await audit_action(
        action="system.wizard.apply",
        target_type="system_wizard",
        target_id=body.target_host,
        result=AuditResult.ALLOW,
        actor_id=user.id,
        severity="high" if root_mode_active else "normal",
        audit_dao=audit_dao,
        metadata_json=f'{{"keys":{list(body.values.keys())}}}',
    )
    for key, old in before.items():
        new = await service.value_of(key)
        if new == old:
            continue
        await audit_action(
            action="system.settings.update",
            target_type="system_setting",
            target_id=key,
            result=AuditResult.ALLOW,
            actor_id=user.id,
            severity="high" if root_mode_active else "normal",
            audit_dao=audit_dao,
            metadata_json=json.dumps({"from": old, "to": new, "via": "wizard"}, ensure_ascii=False),
        )
    return WizardApplyResponse(results=results)


def _require_agent_token(request: Request) -> None:
    token = settings.system_agent_token
    if not token:
        return
    header = request.headers.get("Authorization", "")
    # In constant time: a plain comparison stops at the first differing byte, and its timing tells a
    # caller how much of a guess was right (OWASP ASVS 5.0, V11: secrets compared in constant time).
    if not hmac.compare_digest(header.encode(), f"Bearer {token}".encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid agent token.")


@router.post("/agents/register", response_model=AgentDTO, name="system_agent_register")
async def system_agent_register(
    body: AgentRegisterRequest,
    request: Request,
    _user: Annotated[User, Depends(require_permission("system.agents", "manage"))],
    service: SystemSettingsService = Depends(get_system_settings_service),
) -> AgentDTO:
    """Register an infra agent."""
    _require_agent_token(request)
    payload = await service.register_agent(
        agent_id=body.id,
        host=body.host,
        capabilities=body.capabilities,
        version=body.version,
    )
    return AgentDTO(**payload)


@router.post("/agents/heartbeat", response_model=AgentDTO, name="system_agent_heartbeat")
async def system_agent_heartbeat(
    body: AgentHeartbeatRequest,
    request: Request,
    _user: Annotated[User, Depends(require_permission("system.agents", "manage"))],
    service: SystemSettingsService = Depends(get_system_settings_service),
) -> AgentDTO:
    """Update infra agent heartbeat."""
    _require_agent_token(request)
    try:
        heartbeat_status = InfraAgentStatus(body.status)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid status",
        ) from exc
    payload = await service.heartbeat_agent(
        agent_id=body.id,
        host=body.host,
        capabilities=body.capabilities,
        version=body.version,
        status=heartbeat_status,
    )
    return AgentDTO(**payload)


@router.get("/agents", response_model=list[AgentDTO], name="system_agents_list")
async def system_agents_list(
    _user: Annotated[User, Depends(require_permission("system.agents", "read"))],
    service: SystemSettingsService = Depends(get_system_settings_service),
) -> list[AgentDTO]:
    """List known infra agents."""
    return [AgentDTO(**item) for item in await service.list_agents()]


@router.post("/agents/{agent_id}/apply", response_model=AgentApplyResponse, name="system_agent_apply")
async def system_agent_apply(
    agent_id: str,
    body: AgentApplyRequest,
    _user: Annotated[User, Depends(require_permission("system.agents", "manage"))],
    service: SystemSettingsService = Depends(get_system_settings_service),
) -> AgentApplyResponse:
    """Agent apply endpoint contract placeholder."""
    if not settings.system_agent_enabled:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="Remote agent execution is disabled.",
        )
    payload = await service.create_remote_apply_job(
        agent_id=agent_id,
        signed_bundle=body.signed_bundle,
        actor_id=None,
    )
    return AgentApplyResponse(**payload)


@router.get("/agents/{agent_id}/jobs/{job_id}", name="system_agent_job_status")
async def system_agent_job_status(
    agent_id: str,
    job_id: str,
    _user: Annotated[User, Depends(require_permission("system.agents", "read"))],
    service: SystemSettingsService = Depends(get_system_settings_service),
) -> dict[str, Any]:
    """Map agent job status endpoint to local apply jobs in v1."""
    _ = agent_id
    try:
        parsed = uuid.UUID(job_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid job id.") from exc
    payload = await service.get_apply_job(parsed)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Apply job not found.")
    return payload


def _forwarded_address(value: str | None) -> str | None:
    """The first entry of ``X-Forwarded-For``, only when it is an address (ASVS 5.0 V2.2.1).

    It can become the address the server dials.
    """
    first = (value or "").split(",")[0].strip()
    try:
        return str(ipaddress.ip_address(first))
    except ValueError:
        return None


def _request_source_ip(request: Request) -> str | None:
    """Where the request actually came from, honouring one proxy hop."""
    forwarded = _forwarded_address(request.headers.get("x-forwarded-for"))
    if forwarded:
        return forwarded
    return request.client.host if request.client else None


def _resolve_agent_host(claimed: str, request: Request) -> str:
    """Trust the agent's host only when it is an address we can dial.

    Bare hostnames are not resolvable from inside a container, so a node that
    enrolled as ``gpu-01`` would be unreachable.  Falling back to the
    request's own source address is what makes onboarding work on a plain LAN
    with no DNS.

    The whole claim is read (ASVS 5.0 V2.2.1): an address with a zone that names
    no interface is not one, and counts like a name.
    """
    return this_host.canonical_address(claimed) or _request_source_ip(request) or claimed


def _refusal(exc: PermissionError, claimed: str, setting: str) -> str:
    """What a machine refused for its host is told: with a name, the address it came from was refused.

    *setting* is the agent's setting that reported it: enrolling sends FADEN_NODE_AGENT_HOST, asking to join
    FADEN_NODE_AGENT_ADVERTISE_HOST.
    """
    if this_host.is_address(claimed):
        return str(exc)
    return (f"{exc} It reported a name, and the address it came from leads to this server's own host: "
            f"report this machine's own address ({setting}).")


@router.post(
    "/nodes/enrollment-tokens",
    response_model=NodeEnrollmentTokenCreateResponse,
    name="system_node_enrollment_token_create",
)
async def system_node_enrollment_token_create(
    body: NodeEnrollmentTokenCreateRequest,
    user: Annotated[User, Depends(require_permission("system.nodes", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeEnrollmentTokenCreateResponse:
    """Create one-time enrollment token for a node agent."""
    payload = await service.create_enrollment_token(
        issued_by=user.id, note=body.note, this_host=body.this_host,
    )
    return NodeEnrollmentTokenCreateResponse(**payload)


@router.post("/nodes/enroll", response_model=NodeEnrollResponse, name="system_node_enroll")
async def system_node_enroll(
    body: NodeEnrollRequest,
    request: Request,
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeEnrollResponse:
    """Exchange enrollment token for node credentials."""
    host = _resolve_agent_host(body.host, request)

    try:
        payload = await service.enroll_node(
            enrollment_token=body.enrollment_token,
            agent_id=body.agent_id,
            host=host,
            capabilities=body.capabilities,
            version=body.version,
        )
    except this_host.HostRefusedError as exc:  # the token is fine: the host is not
        detail = _refusal(exc, body.host, "FADEN_NODE_AGENT_HOST")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    return NodeEnrollResponse(**payload)


# -- join requests: the machine asks, a human approves ------------------
#
# Unauthenticated by necessity: a machine that has never been enrolled has no
# credential to present.  What stands in for authentication is that nothing is
# granted until an administrator approves it in the browser, and that the
# credential goes only to a caller holding the poll secret.


@router.post(
    "/nodes/join-requests",
    response_model=NodeJoinRequestCreated,
    name="system_node_join_request",
)
async def system_node_join_request(
    body: NodeJoinRequestCreate,
    request: Request,
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeJoinRequestCreated:
    """Ask to join the fleet.  Returns a code for a human to compare.

    This is the half of onboarding that works when the operator cannot paste
    into the machine: nothing long is typed, because the secret never travels
    towards the node.
    """
    try:
        payload = await service.request_join(
            agent_id=body.agent_id,
            host=_resolve_agent_host(body.host, request),
            capabilities=body.capabilities,
            version=body.version,
            source_ip=_request_source_ip(request),
        )
    except this_host.HostRefusedError as exc:  # final: asking again later changes nothing
        detail = _refusal(exc, body.host, "FADEN_NODE_AGENT_ADVERTISE_HOST")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc
    return NodeJoinRequestCreated(**payload)


@router.post(
    "/nodes/join-requests/{request_id}/collect",
    response_model=NodeJoinCollectResponse,
    name="system_node_join_collect",
)
async def system_node_join_collect(
    request_id: uuid.UUID,
    body: NodeJoinCollectRequest,
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeJoinCollectResponse:
    """Has a human decided yet?  The credential is handed over exactly once."""
    try:
        payload = await service.collect_join_result(
            request_id=request_id, poll_secret=body.poll_secret
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except this_host.HostRefusedError as exc:  # approved, but the host it asked with is refused now
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    return NodeJoinCollectResponse(**payload)


@router.get(
    "/nodes/join-requests",
    response_model=list[NodeJoinRequestDTO],
    name="system_node_join_requests_list",
)
async def system_node_join_requests_list(
    _user: Annotated[User, Depends(require_permission("system.nodes", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> list[NodeJoinRequestDTO]:
    """Machines waiting for approval, oldest first."""
    rows = await service.list_pending_join_requests()
    return [
        NodeJoinRequestDTO(
            id=str(row.id),
            code=row.code,
            agent_id=row.agent_id,
            host=row.host,
            source_ip=row.source_ip,
            version=row.version,
            capabilities=row.capabilities_json or {},
            created_at=row.created_at.isoformat(),
            expires_at=row.expires_at.isoformat(),
        )
        for row in rows
    ]


@router.post(
    "/nodes/join-requests/{request_id}/approve",
    response_model=NodeJoinRequestDTO,
    name="system_node_join_approve",
)
async def system_node_join_approve(
    request_id: uuid.UUID,
    body: NodeJoinDecisionRequest,
    user: Annotated[User, Depends(require_permission("system.nodes", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeJoinRequestDTO:
    """Let this machine in.  The waiting agent collects its credential next."""
    return _join_dto(await _decide(service, request_id, True, user, body.message))


@router.post(
    "/nodes/join-requests/{request_id}/reject",
    response_model=NodeJoinRequestDTO,
    name="system_node_join_reject",
)
async def system_node_join_reject(
    request_id: uuid.UUID,
    body: NodeJoinDecisionRequest,
    user: Annotated[User, Depends(require_permission("system.nodes", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeJoinRequestDTO:
    """Turn this machine away, and tell it so rather than letting it time out."""
    return _join_dto(await _decide(service, request_id, False, user, body.message))


async def _decide(
    service: NodeControlService,
    request_id: uuid.UUID,
    approve: bool,
    user: User,
    message: str | None,
):
    try:
        return await service.decide_join_request(
            request_id=request_id, approve=approve, decided_by=user.id, message=message
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


def _join_dto(row) -> NodeJoinRequestDTO:
    return NodeJoinRequestDTO(
        id=str(row.id),
        code=row.code,
        agent_id=row.agent_id,
        host=row.host,
        source_ip=row.source_ip,
        version=row.version,
        capabilities=row.capabilities_json or {},
        created_at=row.created_at.isoformat(),
        expires_at=row.expires_at.isoformat(),
    )


@router.post(
    "/nodes/credentials/rotate",
    response_model=NodeRotateCredentialResponse,
    name="system_node_rotate_credential",
)
async def system_node_rotate_credential(
    request: Request,
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeRotateCredentialResponse:
    """Rotate node credential using current credential bearer token."""
    try:
        payload = await service.rotate_credential(authorization=request.headers.get("Authorization"))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    return NodeRotateCredentialResponse(**payload)


@router.get("/nodes", response_model=list[NodeDTO], name="system_nodes_list")
async def system_nodes_list(
    _user: Annotated[User, Depends(require_permission("system.nodes", "read"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> list[NodeDTO]:
    """List managed nodes."""
    return [NodeDTO(**item) for item in await service.list_nodes()]


@router.get("/nodes/{node_id}", response_model=NodeDTO, name="system_node_get")
async def system_node_get(
    node_id: str,
    _user: Annotated[User, Depends(require_permission("system.nodes", "read"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeDTO:
    """Get one node with latest inventory/utilization snapshot."""
    try:
        parsed = uuid.UUID(node_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid node id.") from exc
    payload = await service.get_node(node_id=parsed)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Node not found.")
    return NodeDTO(**payload)


@router.get(
    "/nodes/{node_id}/hardware",
    response_model=HardwareDTO,
    name="system_node_hardware",
    summary="Get GPU hardware info for a specific node",
)
async def system_node_hardware(
    node_id: str,
    _user: Annotated[User, Depends(require_permission("system.nodes", "read"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> HardwareDTO:
    """Return GPU inventory and vLLM image presets for a remote node.

    Transforms the node agent's ``latest_inventory`` into the same
    ``HardwareDTO`` schema used by the local ``/admin/hardware``
    endpoint so the provider wizard can treat local and node
    deployments identically.
    """
    try:
        parsed = uuid.UUID(node_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid node id.") from exc

    payload = await service.get_node(node_id=parsed)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Node not found.")

    inventory: dict[str, Any] = payload.get("latest_inventory") or {}
    utilization: dict[str, Any] = payload.get("latest_utilization") or {}
    gpu_raw: dict[str, Any] = inventory.get("gpu") or {}
    caps: dict[str, Any] = inventory.get("static_capabilities") or {}

    gpu_count: int = int(gpu_raw.get("count", 0))
    total_vram_bytes: int = int(gpu_raw.get("total_vram_bytes", 0))
    has_gpu = gpu_count > 0

    # Detect GPU vendor from the first device, fallback to capabilities
    detected_vendor = "nvidia"  # node agent currently only detects NVIDIA
    for dev in gpu_raw.get("devices") or []:
        v = dev.get("vendor")
        if v:
            detected_vendor = v
            break
    if not has_gpu:
        detected_vendor = caps.get("gpu_vendor", "unknown")

    # Detect ARM architecture — NVIDIA ARM / unified-memory systems
    # (Grace Hopper, DGX Spark / GB10, Jetson) need the NGC image.
    machine = caps.get("machine", "").lower()
    is_arm = machine in ("aarch64", "arm64")

    # Build device list from node agent format → GpuDeviceDTO
    devices: list[GpuDeviceDTO] = []
    for idx, dev in enumerate(gpu_raw.get("devices") or []):
        vram_mib = int(dev.get("memory_total_mib", 0))
        devices.append(
            GpuDeviceDTO(
                index=idx,
                vendor=dev.get("vendor", detected_vendor),
                model=dev.get("name", dev.get("model", f"GPU {idx}")),
                vram_bytes=vram_mib * 1024 * 1024,
                driver_version=dev.get("driver_version", ""),
                compute_api="cuda" if detected_vendor == "nvidia" else "unknown",
            ),
        )

    # Use architecture-qualified vendor so the correct image preset
    # is recommended (e.g. nvidia_arm → NGC image for GB10).
    primary_vendor = "unknown"
    if has_gpu:
        if detected_vendor == "nvidia" and is_arm:
            primary_vendor = "nvidia_arm"
        else:
            primary_vendor = detected_vendor
    primary_compute_api = "cuda" if has_gpu and detected_vendor == "nvidia" else "unknown"

    gpu_dto = GpuInventoryDTO(
        devices=devices,
        primary_vendor=primary_vendor,
        primary_compute_api=primary_compute_api,
        has_gpu=has_gpu,
        device_count=gpu_count,
        total_vram_bytes=total_vram_bytes,
    )

    # Utilization metrics from latest snapshot
    gpu_util_raw: dict[str, Any] = utilization.get("gpu") or {}
    used_vram: int | None = int(gpu_util_raw.get("used_vram_bytes", 0)) if has_gpu else None
    avg_util: float | None = None
    if has_gpu:
        utils = [
            d.get("utilization_pct")
            for d in (gpu_util_raw.get("devices") or [])
            if d.get("utilization_pct") is not None
        ]
        if utils:
            avg_util = sum(utils) / len(utils)

    metrics_dto = GpuMetricsDTO(
        util_percent=avg_util,
        vram_used_bytes=used_vram,
        vram_total_bytes=total_vram_bytes if has_gpu else None,
    )

    recommended_image = _VLLM_IMAGES.get(primary_vendor)
    presets = _build_presets(primary_vendor)

    return HardwareDTO(
        gpu=gpu_dto,
        gpu_metrics=metrics_dto,
        recommended_vllm_image=recommended_image,
        legacy_vllm_image=settings.default_vllm_legacy_image,
        vllm_image_presets=presets,
    )


@router.delete("/nodes/{node_id}", status_code=status.HTTP_204_NO_CONTENT, name="system_node_delete")
async def system_node_delete(
    node_id: str,
    _user: Annotated[User, Depends(require_permission("system.nodes", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> None:
    """Delete a registered node and all its associated data."""
    try:
        parsed = uuid.UUID(node_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid node id.") from exc
    deleted = await service.delete_node(node_id=parsed)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Node not found.")


@router.post("/nodes/{node_id}/maintenance", response_model=NodeDTO, name="system_node_maintenance")
async def system_node_maintenance(
    node_id: str,
    body: NodeMaintenanceRequest,
    user: Annotated[User, Depends(require_permission("system.node_maintenance", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeDTO:
    """Toggle maintenance mode for one node."""
    try:
        parsed = uuid.UUID(node_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid node id.") from exc
    try:
        payload = await service.set_node_maintenance(
            node_id=parsed,
            enabled=body.enabled,
            reason=body.reason,
            requested_by=user.id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return NodeDTO(**payload)


def _membership_http_error(exc: Exception) -> HTTPException:
    return HTTPException(status_code=getattr(exc, "status_code", 409), detail=str(exc))


@router.get("/nodes/{node_id}/drain-plan", name="system_node_drain_plan")
async def system_node_drain_plan(
    node_id: uuid.UUID,
    request: Request,
    _user: Annotated[User, Depends(require_permission("system.node_maintenance", "manage"))],
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """What draining this machine would do: which model copies move where, and which would stop.

    Asks the cluster's head where every copy runs (up to a minute and a half).
    """
    from faden_backend.services.inference import membership  # noqa: PLC0415
    from faden_backend.web.api.inference.found_clusters import _gateway  # noqa: PLC0415

    try:
        return await membership.drain_plan(session, _gateway(request), node_id)
    except membership.MembershipError as exc:
        raise _membership_http_error(exc) from exc


@router.post("/nodes/{node_id}/drain", response_model=NodeDTO, name="system_node_drain")
async def system_node_drain(
    node_id: str,
    body: NodeDrainRequest,
    request: Request,
    _user: Annotated[User, Depends(require_permission("system.node_maintenance", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
    session: AsyncSession = Depends(get_db_session),
) -> NodeDTO:
    """Drain one machine, or stop draining it.

    In a running cluster, draining moves the machine's model copies to the
    other machines first and keeps new ones off it; copies that cannot move
    stop only with ``stop_unmovable`` (see the drain plan). Stopping a drain
    has the machine leave Ray and join again.
    """
    from faden_backend.db.models.node_control import InfraNode  # noqa: PLC0415
    from faden_backend.services.inference import membership  # noqa: PLC0415
    from faden_backend.web.api.inference.found_clusters import _gateway  # noqa: PLC0415

    try:
        parsed = uuid.UUID(node_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid node id.") from exc
    try:
        if body.enabled:
            await membership.start_drain(session, _gateway(request), parsed, stop_unmovable=body.stop_unmovable)
        else:
            await membership.stop_drain(session, parsed)
    except membership.MembershipError as exc:
        raise _membership_http_error(exc) from exc
    node = await session.get(InfraNode, parsed)
    if node is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Node not found.")
    return NodeDTO(**service.serialize_node(node))


#: The commands the console sends a machine by hand (the machine pages and the
#: system update dialog), and the payload values each takes. Everything else --
#: a workload, a cluster, a model copy -- is issued by the service that owns it,
#: with the payload it builds: sent from here, a deploy ran any image on the
#: machine.
_HAND_NODE_COMMANDS: dict[str, dict[str, frozenset[str]]] = {
    "refresh_inventory": {},
    "collect_diagnostics": {},
    "check_system_updates": {},
    "apply_system_updates": {
        "scope": frozenset({"all", "system", "firmware"}),
        "reboot_policy": frozenset({"prompt", "if_required", "never"}),
    },
}


def _check_hand_command(command_type: str, payload: dict[str, Any]) -> None:
    """Refuse (422) a command the console does not send by hand, or a payload value it does not take."""
    allowed = _HAND_NODE_COMMANDS.get(command_type)
    if allowed is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"'{command_type}' is not sent to a machine by hand. "
                f"Commands here: {', '.join(_HAND_NODE_COMMANDS)}."
            ),
        )
    for key, value in payload.items():
        if key not in allowed or not isinstance(value, str) or value not in allowed[key]:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"'{command_type}' takes no {key}={value!r}.",
            )


@router.post("/nodes/{node_id}/commands", response_model=NodeCommandDTO, name="system_node_command_issue")
async def system_node_command_issue(
    node_id: str,
    body: NodeCommandIssueRequest,
    user: Annotated[User, Depends(require_permission("system.node_commands", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
    session: AsyncSession = Depends(get_db_session),
) -> NodeCommandDTO:
    """Issue one of the console's hand commands (``_HAND_NODE_COMMANDS``) to one node.

    System updates (Install, Reboot Now) are refused with 409 while the machine serves model copies
    (``update_guard``). Where the stored state proves its drain is done, the payload says so to the
    machine (``drain_checked``), which checks again either way; the console cannot send that key
    (``_check_hand_command``). Idempotency keys starting with ``sync-profile-`` are the profile
    sync's own (``NodeControlService._queue_profile_sync``): a hand command may not take one.
    An update gets at least ``_SYSTEM_UPDATE_TIMEOUT_SEC``: timed out, it would no longer hold back
    stopping the drain (``membership.stop_drain``) while the machine still installs.
    """
    from faden_backend.db.models.node_control import InfraNode  # noqa: PLC0415
    from faden_backend.services.nodes import update_guard  # noqa: PLC0415

    try:
        parsed = uuid.UUID(node_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid node id.") from exc
    _check_hand_command(body.command_type, body.payload)
    if (body.idempotency_key or "").startswith("sync-profile-"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Idempotency keys starting with sync-profile- are reserved for profile syncs.",
        )
    payload = body.payload
    if body.command_type == "apply_system_updates":
        node = await session.get(InfraNode, parsed)
        if node is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Node not found.")
        check = await update_guard.system_update_check(session, node)
        if check.refusal:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=check.refusal)
        if check.drain_checked:
            payload = {**payload, "drain_checked": True}
    timeout_sec = body.timeout_sec
    if body.command_type == "apply_system_updates":
        timeout_sec = max(timeout_sec or 0, _SYSTEM_UPDATE_TIMEOUT_SEC)
    try:
        command = await service.issue_command(
            node_id=parsed,
            command_type=body.command_type,
            payload=payload,
            issued_by=user.id,
            correlation_id=body.correlation_id,
            timeout_sec=timeout_sec,
            idempotency_key=body.idempotency_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return NodeCommandDTO(**service.serialize_command(command))


@router.get("/nodes/{node_id}/commands", response_model=list[NodeCommandDTO], name="system_node_commands_list")
async def system_node_commands_list(
    node_id: str,
    _user: Annotated[User, Depends(require_permission("system.node_commands", "read"))],
    dao: NodeControlDAO = Depends(),
    service: NodeControlService = Depends(get_node_control_service),
) -> list[NodeCommandDTO]:
    """List commands for one node."""
    try:
        parsed = uuid.UUID(node_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid node id.") from exc
    rows = await dao.list_node_commands(node_id=parsed)
    return [NodeCommandDTO(**service.serialize_command(item)) for item in rows]


@router.get("/nodes/secrets/{credential_ref}", name="system_node_secret_delivery")
async def system_node_secret_delivery(
    credential_ref: str,
    request: Request,
    service: NodeControlService = Depends(get_node_control_service),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, str]:
    """Serve the Ray auth token to an *enrolled* node agent.

    The caller must (a) present valid node credentials AND (b) be a current
    member of an environment owned by the control plane the ``credential_ref``
    points to.  The raw token is decrypted and returned in that case only;
    every other caller gets an error and never a token.  The secret is never
    cached, logged, or embedded in command payloads.
    """
    from sqlalchemy import select

    from faden_backend.db.models.inference import (
        InferenceEnvironment,
        InferenceEnvironmentNode,
    )
    from faden_backend.services.inference.drivers.ray.secrets import (
        control_plane_id_from_credential_ref,
        retrieve_cluster_token,
    )

    try:
        node, _credential = await service.authenticate_agent(
            authorization=request.headers.get("authorization"),
        )
    except PermissionError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid node credentials.",
        )

    control_plane_id = control_plane_id_from_credential_ref(credential_ref)
    if control_plane_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Unknown credential reference.",
        )

    result = await session.execute(
        select(InferenceEnvironmentNode.node_id)
        .join(InferenceEnvironment, InferenceEnvironment.id == InferenceEnvironmentNode.environment_id)
        .where(InferenceEnvironment.control_plane_id == control_plane_id)
        .where(InferenceEnvironmentNode.node_id == node.id)
        .limit(1),
    )
    env_member = result.scalar_one_or_none()
    if env_member is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Unknown credential reference.",
        )

    token = await retrieve_cluster_token(session, credential_ref)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Unknown credential reference.",
        )
    return {"token": token}


@router.get(
    "/nodes/{node_id}/commands/{command_id}",
    response_model=NodeCommandTimelineDTO,
    name="system_node_command_timeline",
)
async def system_node_command_timeline(
    node_id: str,
    command_id: str,
    _user: Annotated[User, Depends(require_permission("system.node_commands", "read"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeCommandTimelineDTO:
    """Get one command timeline."""
    try:
        parsed_node = uuid.UUID(node_id)
        parsed_command = uuid.UUID(command_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid id.") from exc
    payload = await service.get_command_timeline(command_id=parsed_command)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Command not found.")
    command_node_id = payload.get("command", {}).get("node_id")
    if command_node_id != str(parsed_node):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Command not found.")
    return NodeCommandTimelineDTO(**payload)


async def _await_frame_or_wakeup(
    recv_task: "asyncio.Task[Any] | None",
    start_receive: Any,
    notifier: Any,
    node_id: Any,
    *,
    timeout: float,
) -> tuple[dict[str, Any] | None, "asyncio.Task[Any] | None"]:
    """Wait for whichever comes first: an agent frame, or a queued command.

    Returns ``(frame_or_None, receive_still_in_flight_or_None)``.

    The receive is handed back rather than cancelled when the wake-up wins.
    Cancelling a half-finished ``receive_json`` discards the frame it was
    assembling, which on this socket means losing a command result or a
    heartbeat -- so the same task is carried into the next pass and awaited
    again.  The wake-up task has no such state and is always cancelled.
    """
    if recv_task is None:
        recv_task = asyncio.create_task(start_receive())
    wake_task = asyncio.create_task(notifier.wait_for(node_id))
    try:
        done, _pending = await asyncio.wait(
            {recv_task, wake_task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        wake_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await wake_task

    if recv_task in done:
        # ``.result()`` re-raises WebSocketDisconnect, which is how the caller
        # learns the agent is gone.
        return recv_task.result(), None
    return None, recv_task


async def _drain_commands(
    websocket: WebSocket,
    service: NodeControlService,
    node: Any,
    session: AsyncSession,
    signing_key: bytes | None = None,
) -> None:
    """Send whatever is queued for *node*, its dispatch committed first.

    Called from every path out of the stream loop's wait -- an agent frame, a
    wake-up, or a replayed frame -- because a command that is ready and not
    sent is indistinguishable, from the operator's side, from a command that
    was never accepted. The commands are marked dispatched and committed
    before the send, so no row lock is held over network I/O; a send that
    fails queues them again (``_send_claimed``).
    """
    claimed: list[DispatchClaim] = []
    dispatch_items = await service.list_commands_for_dispatch(node_id=node.id, claimed=claimed)
    # Signed before the commit: a failure here rolls the dispatch back with the rest.
    items = command_signing.sign_all(dispatch_items, signing_key)
    await session.commit()
    if items:
        await _send_claimed(websocket, {"type": "commands", "items": items}, service, session, claimed)


async def _send_claimed(
    websocket: WebSocket,
    frame: dict[str, Any],
    service: NodeControlService,
    session: AsyncSession,
    claimed: list[DispatchClaim],
) -> None:
    """Send *frame*; when that fails, queue the *claimed* commands again, so they can still be cancelled."""
    try:
        await websocket.send_json(frame)
    except Exception:
        with contextlib.suppress(Exception):
            await service.release_unsent(claimed)
            await session.commit()
        raise


#: The least time an apply_system_updates command is given before it counts as timed out. The
#: agent's own step limits add up to about 3720 s (agent system_updater.py: package lists 300,
#: upgrade 1800, firmware 300 + 900, reboot 60, and the earlier sudo rule's second try and checks);
#: the rest is for commands the machine runs before it.
_SYSTEM_UPDATE_TIMEOUT_SEC = 4200

#: Close code for a stream whose session the stale-session reaper ended
#: (beside 4401 unauthorised and 4408 idle timeout).
STREAM_SESSION_REAPED = 4410


@router.websocket("/nodes/stream")
async def system_node_stream(websocket: WebSocket) -> None:
    """Persistent outbound stream channel used by node agents."""
    session_factory = getattr(websocket.app.state, "db_session_factory", None)
    if session_factory is None:
        await websocket.close(code=1011)
        return

    session = session_factory()
    session.expire_on_commit = False
    dao = NodeControlDAO(session)
    service = NodeControlService(
        dao=dao,
        pepper=settings.machine_pepper,
        enrollment_ttl_minutes=settings.node_enrollment_ttl_minutes,
        default_command_timeout_sec=settings.node_command_default_timeout_sec,
        gateway_sync=getattr(getattr(websocket.app.state, "llm_service", None), "gateway_sync", None),
    )
    stream_session = None
    # Set when the reaper already ended this session: its close is done.
    reaped = False
    try:
        node, credential = await service.authenticate_agent(
            authorization=websocket.headers.get("authorization"),
        )
    except PermissionError:
        await websocket.close(code=4401)
        await session.close()
        return

    _node_id = node.id  # cache before any commit may expire the object
    _credential_id = credential.id
    # Signed with the credential this agent connected with, when it checks.
    signing_key = command_signing.stream_key(websocket.headers, websocket.headers.get("authorization"))
    # Capture the real client IP for host updates.
    # Prefer X-Forwarded-For > websocket.client.host, but the
    # agent-reported advertise_host (sent in heartbeats) takes
    # final precedence — see heartbeat handling below.
    _client_ip: str | None = None
    if websocket.client:
        _client_ip = websocket.client.host
    forwarded = _forwarded_address(websocket.headers.get("x-forwarded-for"))
    if forwarded:
        _client_ip = forwarded
    await websocket.accept()
    # Declared out here so the cleanup below can reach it however we leave the
    # loop: an abandoned receive would keep the connection's reader alive.
    recv_task: asyncio.Task[Any] | None = None
    try:
        # Don't overwrite node.host on connect; wait for the first
        # heartbeat which carries advertise_host from the agent.
        try:
            stream_session = await service.create_stream_session(node=node, credential=credential)
        except PermissionError:
            # Revoked since the sign-in above (a rejoin): no session, no hello_ack.
            await websocket.close(code=4401, reason="Credential revoked")
            return
        _session_id = stream_session.id
        # What the agent says it is still running: the rest of what it had
        # accepted died with its last connection -- which this process may
        # never have seen close, if it is a new one after a restart.
        report = service.commands_reported(websocket.headers)
        replay: list[Any] = []
        if report is not None:
            running, finished = report
            replay = await service.settle_commands_on_connect(node_id=_node_id, running=running, finished=finished)
        # The profile the machine holds is confirmed by a command's answer; hello_ack's copy is not.
        await service.resync_profile_on_connect(node_id=_node_id)
        # Reconnect is the safe moment to re-send in-flight commands that
        # went past their timeout without a result (agent WS died mid-deploy,
        # result frame lost).  Done at hello_ack only — NOT on the per-message
        # path — so a long-running transfer is never re-sent every heartbeat
        # while the agent is still legitimately executing it.
        claimed: list[DispatchClaim] = []
        commands = await service.list_dispatchable_commands(node_id=_node_id, claimed=claimed)
        # Finished while the agent was away: sent again for the stored result.
        queued = {item["id"] for item in commands}
        for command in replay:
            if str(command.id) not in queued:
                commands.append(service.serialize_command(command, for_machine=True) | {"redispatch": True})
        profile_payload = await service.get_node_profile(node_id=_node_id)
        hello_ack = {
            "type": "hello_ack",
            "session_id": str(stream_session.id),
            "node_id": str(node.id),
            "commands": command_signing.sign_all(commands, signing_key),
            "profile": profile_payload,
            "signs_commands": signing_key is not None,
        }
        # Committed before the send, like every dispatch (_drain_commands).
        await session.commit()
        await _send_claimed(websocket, hello_ack, service, session, claimed)

        idle_timeout_sec = max(settings.node_stream_idle_timeout_sec, 5)
        notifier = get_command_notifier()

        # The loop waits on two things at once: a frame from the agent, and a
        # command queued for this node by any worker.  Waiting only on the
        # first is what made dispatch take 30-44s -- the queue was drained
        # after whatever the agent said next, so a command's latency was
        # really the time until the agent's next heartbeat.
        #
        # ``recv_task`` outlives an iteration on purpose.  Cancelling a
        # half-finished ``receive_json`` would drop the frame it was
        # assembling, so when the wake-up wins the race the receive is left
        # running and picked up again next time round.
        last_frame_at = time.monotonic()

        while True:
            payload, recv_task = await _await_frame_or_wakeup(
                recv_task,
                lambda: websocket.receive_json(),
                notifier,
                node.id,
                timeout=idle_timeout_sec,
            )
            if payload is not None:
                last_frame_at = time.monotonic()
            elif time.monotonic() - last_frame_at >= idle_timeout_sec:
                # Idle means the *agent* has gone quiet.  Measured from the
                # last frame rather than from the last loop pass, so a busy
                # node whose wake-ups keep the loop turning is not mistaken
                # for a silent one -- and a genuinely silent node still times
                # out on schedule however often we were woken.
                await websocket.close(code=4408, reason="Idle timeout")
                break

            # Checked on every frame and every wake-up, before anything is sent:
            # a rejoin revokes the machine's credentials, closes its open
            # sessions and wakes this loop, so the stream ends here and no
            # command goes out on it. ASVS 5.0 V7.4.1.
            if await service.stream_credential_was_revoked(credential_id=_credential_id, session_id=_session_id):
                logging.getLogger(__name__).info(
                    "Node agent %s: the credential of its stream was revoked; closing the stream.", _node_id,
                )
                await websocket.close(code=4401, reason="Credential revoked")
                break

            if payload is None:
                # Woken by a queued command: skip the frame handling and go
                # straight to the drain at the bottom of the loop.
                await _drain_commands(websocket, service, node, session, signing_key)
                continue

            seq_raw = payload.get("seq")
            if isinstance(seq_raw, int):
                accepted = await service.update_stream_offset(
                    session=stream_session,
                    offset=seq_raw,
                )
                if not accepted:
                    # A replayed frame carries no new information, but the
                    # queue may still have work -- skipping the drain here
                    # used to cost the node a whole dispatch cycle.
                    await _drain_commands(websocket, service, node, session, signing_key)
                    continue

            message_type = str(payload.get("type") or "").strip().lower()
            if message_type == "heartbeat" and await service.stream_session_was_closed(session=stream_session):
                # Reaped while silent: this connection's session is over. Close
                # it so the agent reconnects into a fresh one -- every agent
                # reconnects on any close -- rather than heartbeat on a session
                # the backend counts as gone, on a machine it counts as offline.
                logging.getLogger(__name__).info(
                    "Node agent %s heartbeated on a session closed as stale; closing its stream.", _node_id,
                )
                await websocket.close(code=STREAM_SESSION_REAPED, reason="Session closed as stale; reconnect")
                reaped = True
                break
            if message_type == "heartbeat":
                status_value = str(payload.get("status") or "healthy")
                capabilities_payload = payload.get("capabilities")
                capabilities = capabilities_payload if isinstance(capabilities_payload, dict) else None
                version = payload.get("version") if isinstance(payload.get("version"), str) else None
                # Prefer agent-reported advertise_host over connection IP,
                # but only when it's a valid IP address.  Bare hostnames
                # (e.g. "workstation") are NOT resolvable from inside the
                # Docker network so we fall back to the WebSocket client IP.
                _host_for_hb = _client_ip
                adv = payload.get("advertise_host")
                if isinstance(adv, str) and adv.strip():
                    adv_clean = adv.strip()
                    # Not an address, or a zone that names no interface: keep
                    # _client_ip (ASVS 5.0 V2.2.1).
                    _host_for_hb = this_host.canonical_address(adv_clean) or _host_for_hb
                await service.heartbeat_node(
                    node=node,
                    status=status_value,
                    capabilities=capabilities,
                    version=version,
                    host=_host_for_hb,
                )
            elif message_type == "inventory":
                inventory_payload = payload.get("inventory")
                utilization_payload = payload.get("utilization")
                inventory = inventory_payload if isinstance(inventory_payload, dict) else {}
                utilization = utilization_payload if isinstance(utilization_payload, dict) else {}
                await service.record_inventory(node=node, inventory=inventory, utilization=utilization)
            elif message_type == "command_ack":
                try:
                    command_id = uuid.UUID(str(payload.get("command_id")))
                except ValueError:
                    continue
                await service.record_command_ack(node_id=node.id, command_id=command_id, payload=payload)
            elif message_type == "command_progress":
                try:
                    command_id = uuid.UUID(str(payload.get("command_id")))
                except ValueError:
                    continue
                await service.record_command_progress(node_id=node.id, command_id=command_id, payload=payload)
            elif message_type == "command_result":
                try:
                    command_id = uuid.UUID(str(payload.get("command_id")))
                except ValueError:
                    continue
                await service.record_command_result(node_id=node.id, command_id=command_id, payload=payload)
            elif message_type == "event_batch":
                events = payload.get("events")
                if isinstance(events, list):
                    normalized = [item for item in events if isinstance(item, dict)]
                    if normalized:
                        await service.record_node_events(node_id=node.id, events=normalized)

            await _drain_commands(websocket, service, node, session, signing_key)
    except WebSocketDisconnect:
        logging.getLogger(__name__).info("Node agent %s disconnected from stream.", _node_id)
        await session.rollback()
    except Exception:
        logging.getLogger(__name__).exception("Node stream error for node %s.", _node_id)
        await session.rollback()
        raise
    finally:
        if recv_task is not None and not recv_task.done():
            recv_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await recv_task
        # A command queued for a node that is not connected is not lost: it
        # stays queued and goes out in ``hello_ack`` when the agent comes
        # back.  Dropping the event just stops the map growing forever.
        get_command_notifier().forget(_node_id)
        if stream_session is not None and not reaped:
            try:
                await service.close_stream_session(session=stream_session)
                await session.commit()
            except Exception:
                await session.rollback()
        await session.close()


@router.post(
    "/alerts/grafana/webhook",
    response_model=GrafanaWebhookResponseDTO,
    name="system_grafana_webhook",
)
async def system_grafana_webhook(
    body: GrafanaWebhookPayloadDTO,
    request: Request,
) -> GrafanaWebhookResponseDTO:
    """Ingest optional Grafana alert webhooks and enqueue admin alerts.

    This is an Enterprise-only endpoint.  Returns ``402 Payment Required``
    unless the Observability Pro plugin is loaded (which shadows this route).
    """
    raise HTTPException(
        status_code=status.HTTP_402_PAYMENT_REQUIRED,
        detail=(
            "Grafana webhook alerting requires the Observability Pro plugin. "
            "Install faden-ee to enable this endpoint."
        ),
    )


# ── Node profiles ──────────────────────────────────────────


@router.post("/node-profiles", response_model=NodeProfileDTO, status_code=status.HTTP_201_CREATED, name="system_node_profile_create")
async def system_node_profile_create(
    body: NodeProfileCreateRequest,
    _user: Annotated[User, Depends(require_permission("system.node_profiles", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeProfileDTO:
    """Create a node profile."""
    try:
        payload = await service.create_profile(data=body.model_dump())
    except ProfileNameTaken as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="A profile with this name exists.",
        ) from exc
    return NodeProfileDTO(**payload)


@router.get("/node-profiles", response_model=list[NodeProfileDTO], name="system_node_profiles_list")
async def system_node_profiles_list(
    _user: Annotated[User, Depends(require_permission("system.node_profiles", "read"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> list[NodeProfileDTO]:
    """List all node profiles."""
    return [NodeProfileDTO(**p) for p in await service.list_profiles()]


@router.get("/node-profiles/{profile_id}", response_model=NodeProfileDTO, name="system_node_profile_get")
async def system_node_profile_get(
    profile_id: str,
    _user: Annotated[User, Depends(require_permission("system.node_profiles", "read"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeProfileDTO:
    """Get a node profile."""
    try:
        parsed = uuid.UUID(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid profile id.") from exc
    payload = await service.get_profile(profile_id=parsed)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found.")
    return NodeProfileDTO(**payload)


@router.put("/node-profiles/{profile_id}", response_model=NodeProfileDTO, name="system_node_profile_update")
async def system_node_profile_update(
    profile_id: str,
    body: NodeProfileUpdateRequest,
    _user: Annotated[User, Depends(require_permission("system.node_profiles", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeProfileDTO:
    """Update a node profile."""
    try:
        parsed = uuid.UUID(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid profile id.") from exc
    updates = body.model_dump(exclude_unset=True)
    try:
        payload = await service.update_profile(profile_id=parsed, data=updates)
    except ProfileNameTaken as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="A profile with this name exists.",
        ) from exc
    if payload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found.")
    return NodeProfileDTO(**payload)


@router.delete("/node-profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT, name="system_node_profile_delete")
async def system_node_profile_delete(
    profile_id: str,
    _user: Annotated[User, Depends(require_permission("system.node_profiles", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> None:
    """Delete a node profile."""
    try:
        parsed = uuid.UUID(profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid profile id.") from exc
    if not await service.delete_profile(profile_id=parsed):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found.")


@router.put("/nodes/{node_id}/profile", response_model=NodeDTO, name="system_node_profile_assign")
async def system_node_profile_assign(
    node_id: str,
    body: NodeProfileAssignRequest,
    _user: Annotated[User, Depends(require_permission("system.node_profiles", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeDTO:
    """Assign a profile to a node."""
    try:
        parsed_node = uuid.UUID(node_id)
        parsed_profile = uuid.UUID(body.profile_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid id.") from exc
    try:
        payload = await service.assign_profile_to_node(node_id=parsed_node, profile_id=parsed_profile)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return NodeDTO(**payload)


@router.delete("/nodes/{node_id}/profile", response_model=NodeDTO, name="system_node_profile_unassign")
async def system_node_profile_unassign(
    node_id: str,
    _user: Annotated[User, Depends(require_permission("system.node_profiles", "manage"))],
    service: NodeControlService = Depends(get_node_control_service),
) -> NodeDTO:
    """Unassign the profile from a node."""
    try:
        parsed = uuid.UUID(node_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid node id.") from exc
    try:
        payload = await service.unassign_profile_from_node(node_id=parsed)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return NodeDTO(**payload)
