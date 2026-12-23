"""Inference environment CRUD endpoints.

Phase 1: desired-state only.  The reconcile endpoint is an honest stub; the
``add-node``/``remove-node`` sub-routes register desired membership only — no
node is contacted.
"""

from __future__ import annotations

import json
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dao.audit_dao import AuditDAO
from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.containers import AuditResult
from faden_backend.db.models.users import User
from faden_backend.services import secret_redaction
from faden_backend.services.inference import takeover
from faden_backend.services.inference.artifacts import ArtifactReadiness
from faden_backend.services.inference.observability import (
    EnvironmentMetrics,
    ObservabilityUnsupported,
)
from faden_backend.services.inference.planner import InferenceEnvironmentPlan
from faden_backend.services.inference.registry import registry
from faden_backend.services.inference.service import (
    EnvironmentService,
    InferenceError,
)
from faden_backend.services.nodes.service import NodeControlService
from faden_backend.web.api.inference.control_planes import _map_inference_error
from faden_backend.web.api.inference.found_clusters import _gateway as _command_gateway
from faden_backend.web.api.inference.observability import (
    get_node_control_service,
    resolve_driver_for_environment,
    unsupported,
)
from faden_backend.web.api.inference.schema import (
    ApplyPlanRequest,
    ComputePoolDTO,
    EnvironmentCreate,
    EnvironmentDTO,
    EnvironmentNodeAdd,
    EnvironmentNodeDTO,
    EnvironmentUpdate,
)
from faden_backend.web.api.rbac import require_permission

router = APIRouter()
_ENV = "inference.environments"

#: Statuses in which a member machine may be reporting progress worth showing.
_COMING_UP = frozenset({"pending", "preparing"})


@router.get("", response_model=list[EnvironmentDTO])
@router.get("/", response_model=list[EnvironmentDTO], include_in_schema=False)
async def list_environments(
    control_plane_id: uuid.UUID | None = None,
    _user: User = Depends(require_permission(_ENV, "read")),
    service: EnvironmentService = Depends(),
) -> list[EnvironmentDTO]:
    """List inference environments, optionally filtered by control plane."""
    from faden_backend.services.inference import model_tls  # noqa: PLC0415

    environments = await service.list(control_plane_id=control_plane_id)
    open_models = await model_tls.plain_counts(service.session, [env.id for env in environments])
    dtos = []
    for env in environments:
        dto = _dto_from_env(env)
        dto.open_models = open_models.get(env.id, 0)
        if env.status in _COMING_UP:
            dto.progress = await service.lifecycle_progress(env.id)
        dtos.append(dto)
    return dtos


@router.post("", response_model=EnvironmentDTO, status_code=status.HTTP_201_CREATED)
@router.post("/", response_model=EnvironmentDTO, status_code=status.HTTP_201_CREATED, include_in_schema=False)
async def create_environment(
    body: EnvironmentCreate,
    _user: User = Depends(require_permission(_ENV, "create")),
    service: EnvironmentService = Depends(),
    audit_dao: AuditDAO = Depends(),
) -> EnvironmentDTO:
    """Create an inference environment under an existing control plane."""
    _check_open_listener(body.config, None, _user)
    try:
        env = await service.create(
            control_plane_id=body.control_plane_id,
            name=body.name,
            description=body.description,
            runtime_version=body.runtime_version,
            head_node_id=body.head_node_id,
            address=body.address,
            config=_restored_config(body.config, None),
        )
    except InferenceError as exc:
        raise _map_inference_error(exc)
    await _record_open_listener(audit_dao, env, None, _user)
    return _dto_from_env(env)


class StandaloneCreate(BaseModel):
    """Request body for putting one Mac in its own standalone environment."""

    node_id: uuid.UUID
    name: str | None = Field(None, min_length=1, max_length=128)


@router.post("/standalone", response_model=EnvironmentDTO, status_code=status.HTTP_201_CREATED)
async def create_standalone_environment(
    body: StandaloneCreate,
    response: Response,
    _user: User = Depends(require_permission(_ENV, "create")),
    _can_add: User = Depends(require_permission(_ENV, "update")),
    service: EnvironmentService = Depends(),
) -> EnvironmentDTO:
    """Serve models on one Mac, on its own: the environment, its machine and the standalone control plane.

    Idempotent per machine (200 with the one it already has, 201 when made);
    409 with a sentence when its agent cannot serve natively.
    """
    entry_point = "environment_per_machine"
    driver = registry.entry_point(entry_point)
    if driver is None:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="No registered driver sets up an environment on a single machine.",
        )
    try:
        env, created = await driver.entry_points[entry_point](service.session, body.node_id, body.name)
    except InferenceError as exc:
        raise _map_inference_error(exc)
    if not created:
        response.status_code = status.HTTP_200_OK
    return _dto_from_env(env)


@router.get("/{environment_id}", response_model=EnvironmentDTO)
async def get_environment(
    environment_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "read")),
    service: EnvironmentService = Depends(),
) -> EnvironmentDTO:
    """Get a single inference environment by ID."""
    from faden_backend.services.inference import model_tls  # noqa: PLC0415

    try:
        env = await service.get(environment_id)
    except InferenceError as exc:
        raise _map_inference_error(exc)
    dto = _dto_from_env(env)
    dto.open_models = (await model_tls.plain_counts(service.session, [env.id])).get(env.id, 0)
    if env.status in _COMING_UP:
        dto.progress = await service.lifecycle_progress(env.id)
    return dto


@router.patch("/{environment_id}", response_model=EnvironmentDTO)
async def update_environment(
    environment_id: uuid.UUID,
    body: EnvironmentUpdate,
    _user: User = Depends(require_permission(_ENV, "update")),
    service: EnvironmentService = Depends(),
    audit_dao: AuditDAO = Depends(),
) -> EnvironmentDTO:
    """Patch environment fields. Omitted fields are left unchanged."""
    kwargs = body.model_dump(exclude_unset=True)
    stored: dict | None = None
    if isinstance(kwargs.get("config"), dict):
        try:
            stored = dict((await service.get(environment_id)).config_json or {})
        except InferenceError as exc:
            raise _map_inference_error(exc) from exc
        kwargs["config"] = _restored_config(kwargs["config"], stored)
        _check_open_listener(kwargs["config"], stored, _user)
    try:
        env = await service.update(environment_id, **kwargs)
    except InferenceError as exc:
        raise _map_inference_error(exc)
    if stored is not None:
        await _record_open_listener(audit_dao, env, stored, _user)
    return _dto_from_env(env)


def _check_open_listener(config: dict | None, before: dict | None, user: User) -> None:
    """Only a superuser turns on an open Serve listener: models then answer without the gateway's checks.

    Deny by default (ASVS 5.0 V8.2.1); turning it off is open to anyone who may change the cluster.
    """
    if not isinstance(config, dict) or "serve_open_listener" not in config:
        return
    was_on = bool((before or {}).get("serve_open_listener"))
    turning_on = bool(config.get("serve_open_listener")) and not was_on
    if turning_on and not user.is_superuser:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a superuser can let Serve listen on the network without model TLS "
            "(serve_open_listener).",
        )


async def _record_open_listener(audit_dao: AuditDAO, env: Any, before: dict | None, user: User) -> None:
    """Record turning a cluster's open Serve listener on or off (ASVS 5.0 V16.3.3).

    It decides whether models answer on the network without mutual TLS.
    """
    was = bool((before or {}).get("serve_open_listener"))
    now = bool((env.config_json or {}).get("serve_open_listener"))
    if was == now:
        return
    await audit_dao.log(
        action="inference.serve_open_listener",
        target_type="inference_environment",
        target_id=str(env.id),
        result=AuditResult.ALLOW,
        actor_id=user.id,
        severity="high" if now else "normal",
        metadata_json=json.dumps({"name": env.name, "open_listener": now}),
    )


@router.delete("/{environment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_environment(
    environment_id: uuid.UUID,
    force: bool = Query(False, description="Delete a running cluster whose machines are all offline."),
    _user: User = Depends(require_permission(_ENV, "delete")),
    service: EnvironmentService = Depends(),
) -> None:
    """Delete an environment. Refused while deployments exist, or while it runs."""
    try:
        await service.delete(environment_id, force=force)
    except InferenceError as exc:
        raise _map_inference_error(exc)


@router.post("/{environment_id}/reconcile", response_model=EnvironmentDTO)
async def reconcile_environment(
    environment_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "operate")),
    service: EnvironmentService = Depends(),
) -> EnvironmentDTO:
    """Request a reconcile: queue the environment for the background reconciler.

    Returns immediately with the current environment; observed state is
    updated by the next reconciler pass.
    """
    try:
        env = await service.request_reconcile(environment_id)
    except InferenceError as exc:
        raise _map_inference_error(exc)
    return _dto_from_env(env)


@router.post(
    "/{environment_id}/nodes",
    response_model=EnvironmentDTO,
    status_code=status.HTTP_201_CREATED,
)
async def add_environment_node(
    environment_id: uuid.UUID,
    body: EnvironmentNodeAdd,
    _user: User = Depends(require_permission(_ENV, "update")),
    service: EnvironmentService = Depends(),
) -> EnvironmentDTO:
    """Register an infra node as a desired environment member (Phase 1)."""
    try:
        await service.add_node(environment_id, body.node_id, body.role)
    except InferenceError as exc:
        raise _map_inference_error(exc)
    env = await service.get(environment_id)
    return _dto_from_env(env)


@router.delete(
    "/{environment_id}/nodes/{node_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_environment_node(
    environment_id: uuid.UUID,
    node_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "update")),
    service: EnvironmentService = Depends(),
) -> None:
    """Drop a node from an environment's desired membership.

    The counterpart to ``POST .../nodes``.  Without it an operator who added
    the wrong node could only undo it in the database.  Desired state only:
    no node is contacted, and the reconciler converges on the next pass.
    """
    try:
        await service.remove_node(environment_id, node_id)
    except InferenceError as exc:
        raise _map_inference_error(exc)


class MembersAdd(BaseModel):
    """Machines to add to a running cluster."""

    node_ids: list[uuid.UUID] = Field(min_length=1)


def _membership_error(exc: Exception) -> HTTPException:
    return HTTPException(status_code=getattr(exc, "status_code", 409), detail=str(exc))


@router.get("/{environment_id}/candidates")
async def list_member_candidates(
    environment_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """The machines that could join this cluster, and why the others cannot."""
    from faden_backend.services.inference import membership  # noqa: PLC0415

    try:
        return await membership.candidates(session, environment_id)
    except membership.MembershipError as exc:
        raise _membership_error(exc) from exc


@router.post("/{environment_id}/members", status_code=status.HTTP_202_ACCEPTED)
async def add_members(
    environment_id: uuid.UUID,
    body: MembersAdd,
    request: Request,
    _user: User = Depends(require_permission(_ENV, "update")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Add machines to a running cluster.

    Each must reach the head on the cluster's network (a short TCP challenge,
    seconds); the reconciler then brings it up the way the cluster came up,
    and the models' files follow. Running copies stay as they are.
    """
    from faden_backend.services.inference import membership  # noqa: PLC0415

    try:
        return await membership.add_members(session, _command_gateway(request), environment_id, body.node_ids)
    except membership.MembershipError as exc:
        raise _membership_error(exc) from exc


@router.get("/{environment_id}/members/{node_id}/removal-plan")
async def member_removal_plan(
    environment_id: uuid.UUID,
    node_id: uuid.UUID,
    request: Request,
    _user: User = Depends(require_permission(_ENV, "update")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """What removing this machine from the cluster would do: which copies move, which would stop."""
    from faden_backend.services.inference import membership  # noqa: PLC0415

    try:
        return await membership.removal_plan(session, _command_gateway(request), environment_id, node_id)
    except membership.MembershipError as exc:
        raise _membership_error(exc) from exc


@router.delete("/{environment_id}/members/{node_id}", status_code=status.HTTP_202_ACCEPTED)
async def remove_member(
    environment_id: uuid.UUID,
    node_id: uuid.UUID,
    request: Request,
    stop_unmovable: bool = Query(default=False),
    _user: User = Depends(require_permission(_ENV, "update")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Take a machine out of the cluster: drained first if the cluster runs, then out of Ray."""
    from faden_backend.services.inference import membership  # noqa: PLC0415

    try:
        return await membership.remove_member(
            session, _command_gateway(request), environment_id, node_id, stop_unmovable=stop_unmovable,
        )
    except membership.MembershipError as exc:
        raise _membership_error(exc) from exc


@router.get("/{environment_id}/pools", response_model=list[ComputePoolDTO])
async def list_environment_pools(
    environment_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "read")),
    service: EnvironmentService = Depends(),
) -> list[ComputePoolDTO]:
    """List the compute pools derived for this cluster.

    Read-only.  A single-vendor cluster has exactly one, which is why nothing
    has to be configured; a mixed cluster has one per compatibility class, and
    that is what placement and runtime-bundle matching both key off.
    """
    try:
        await service.get(environment_id)
    except InferenceError as exc:
        raise _map_inference_error(exc)

    from faden_backend.services.inference.pools import ComputePoolCoordinator

    coordinator = ComputePoolCoordinator(service.session)
    pools = await coordinator.list_for_environment(environment_id)
    counts = await coordinator.member_counts(environment_id)
    result = []
    for pool in pools:
        dto = ComputePoolDTO.model_validate(pool)
        dto.member_count = counts.get(pool.id, 0)
        result.append(dto)
    return result


@router.get("/{environment_id}/nodes", response_model=list[EnvironmentNodeDTO])
async def list_environment_nodes(
    environment_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "read")),
    service: EnvironmentService = Depends(),
) -> list[EnvironmentNodeDTO]:
    """List the nodes registered as members of an environment.

    Read-only: it reports desired membership and whatever the last reconcile
    observed per node, and contacts nothing.
    """
    try:
        await service.get(environment_id)
    except InferenceError as exc:
        raise _map_inference_error(exc)
    memberships = await service.node_dao.list_for_environment(environment_id)
    return [EnvironmentNodeDTO.model_validate(m) for m in memberships]


@router.post(
    "/{environment_id}/plan",
    response_model=InferenceEnvironmentPlan,
)
async def plan_environment(
    environment_id: uuid.UUID,
    request: Request,
    validate: bool | None = Query(
        None,
        description=(
            "Run the cheap agent-to-agent TCP reachability challenge on the recommended "
            "candidate. Defaults to running it when the nodes are reachable; pass false to "
            "plan from passive facts only."
        ),
    ),
    _user: User = Depends(require_permission(_ENV, "operate")),
    service: EnvironmentService = Depends(),
) -> InferenceEnvironmentPlan:
    """Generate ephemeral interconnect fabric plan with recommendation scores.

    The probe needs its own short transactions (the command has to be committed
    before the websocket dispatcher can hand it to an agent), so the request's
    session factory is passed through rather than this request's session.
    """
    gateway = None
    if validate is not False:
        factory = getattr(request.app.state, "db_session_factory", None)
        if factory is not None:
            from faden_backend.services.inference.drivers.ray.commands import (
                NodeCommandGateway,
            )

            gateway = NodeCommandGateway(factory)
    try:
        return await service.plan_fabric(environment_id, gateway=gateway, validate=validate)
    except InferenceError as exc:
        raise _map_inference_error(exc)


@router.post(
    "/{environment_id}/apply-plan",
    response_model=EnvironmentDTO,
)
async def apply_environment_plan(
    environment_id: uuid.UUID,
    body: ApplyPlanRequest,
    _user: User = Depends(require_permission(_ENV, "operate")),
    service: EnvironmentService = Depends(),
) -> EnvironmentDTO:
    """Apply an approved interconnect fabric plan to the environment.

    The plan is re-derived server-side from the live inventory; the submitted
    document is an approval receipt, checked against the re-derived inventory
    digests to reject a plan the operator approved against a topology that has
    since moved.
    """
    try:
        env = await service.apply_fabric_plan(
            environment_id,
            body.plan,
            selected_candidate_id=body.selected_candidate_id,
        )
    except InferenceError as exc:
        raise _map_inference_error(exc)
    return _dto_from_env(env)


@router.post(
    "/{environment_id}/artifacts/{model_id}/sync",
    response_model=ArtifactReadiness,
)
async def sync_environment_artifact(
    environment_id: uuid.UUID,
    model_id: uuid.UUID,
    request: Request,
    _user: User = Depends(require_permission(_ENV, "operate")),
    service: EnvironmentService = Depends(),
) -> ArtifactReadiness:
    """Evaluate readiness and trigger artifact synchronization for model on environment nodes."""
    gateway = None
    factory = getattr(request.app.state, "db_session_factory", None)
    if factory is not None:
        from faden_backend.services.inference.drivers.ray.commands import (
            NodeCommandGateway,
        )

        gateway = NodeCommandGateway(factory)
    try:
        return await service.sync_artifact(environment_id, model_id, gateway=gateway)
    except InferenceError as exc:
        raise _map_inference_error(exc)


@router.get(
    "/{environment_id}/artifacts/{model_id}",
    response_model=ArtifactReadiness,
)
async def get_environment_artifact_readiness(
    environment_id: uuid.UUID,
    model_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "read")),
    service: EnvironmentService = Depends(),
) -> ArtifactReadiness:
    """Report artifact readiness for a model across environment nodes.

    Read-only: unlike the sync route this never reconciles rows, so a caller
    holding only ``read`` cannot mutate availability state by polling.
    """
    try:
        return await service.evaluate_artifact(environment_id, model_id)
    except InferenceError as exc:
        raise _map_inference_error(exc)


def _dto_from_env(env) -> EnvironmentDTO:
    dto = EnvironmentDTO.model_validate(env)
    env_vars = (dto.config or {}).get("node_env_vars")
    if isinstance(env_vars, dict):
        # The machines' environment may carry tokens: hidden in what the console sees.
        dto.config = {**dto.config, "node_env_vars": secret_redaction.mask_mapping(env_vars)}
    return dto


def _restored_config(config: dict | None, stored: dict | None) -> dict | None:
    """A config as sent, with node environment values sent back hidden put back from *stored*."""
    if not config or not isinstance(config.get("node_env_vars"), dict):
        return config
    before = (stored or {}).get("node_env_vars")
    try:
        env_vars = secret_redaction.restore_mapping(
            config["node_env_vars"], before if isinstance(before, dict) else None,
        )
    except secret_redaction.HiddenValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    return {**config, "node_env_vars": env_vars}


@router.get("/{environment_id}/metrics", response_model=EnvironmentMetrics)
async def get_environment_metrics(
    environment_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "read")),
    service: EnvironmentService = Depends(),
    node_control: NodeControlService = Depends(get_node_control_service),
) -> EnvironmentMetrics:
    """Aggregated cluster metrics for an environment.

    Read-only, and honest about gaps: nodes that export no metrics port are
    reported in ``partials`` rather than counted as zero.
    """
    try:
        environment = await service.get(environment_id)
    except InferenceError as exc:
        raise _map_inference_error(exc)

    driver = await resolve_driver_for_environment(service.session, environment)
    try:
        return await driver.environment_metrics(
            service.session, environment, node_control=node_control
        )
    except ObservabilityUnsupported as exc:
        raise unsupported(exc)


# ── Models the cluster runs that no deployment here owns ─────────────────


class TakeOverModelsRequest(BaseModel):
    """Which of a cluster's stray models to take over, and their gateway names."""

    #: The Ray apps to take over, as the list names them (``faden-<id>``).
    app_names: list[str] = Field(min_length=1)
    #: The name each is offered under at the gateway, by app name; the
    #: model's own name, lower-cased, where none is given.
    aliases: dict[str, str] = Field(default_factory=dict)


@router.get("/{environment_id}/stray-models")
async def list_stray_models(
    environment_id: uuid.UUID,
    request: Request,
    _user: User = Depends(require_permission(_ENV, "read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Models this cluster runs that no deployment here owns, read from Ray by the head's agent.

    Left behind by a deployment deleted while the cluster could not be
    reached: they hold GPUs and answer at the gateway, and nothing else
    shows them.
    """
    try:
        return await takeover.stray_models(session, _command_gateway(request), environment_id)
    except takeover.TakeoverError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{environment_id}/stray-models/take-over", status_code=status.HTTP_201_CREATED)
async def take_over_stray_models(
    environment_id: uuid.UUID,
    body: TakeOverModelsRequest,
    request: Request,
    user: User = Depends(require_permission("inference.deployments", "create")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Take them over as they run -- nothing restarts -- as ordinary deployments of this cluster."""
    try:
        return await takeover.take_over_models(
            session, _command_gateway(request),
            environment_id=environment_id, app_names=body.app_names, aliases=body.aliases, user_id=user.id,
        )
    except takeover.TakeoverError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


class RemoveStrayModelsRequest(BaseModel):
    """Which of a cluster's stray models to delete on its head."""

    #: The Ray apps, as the list names them (``faden-<id>``).
    app_names: list[Annotated[str, StringConstraints(pattern=r"^faden-[0-9a-f-]{36}$")]] = Field(
        min_length=1, max_length=32,
    )


@router.post("/{environment_id}/stray-models/remove", status_code=status.HTTP_202_ACCEPTED)
async def remove_stray_models(
    environment_id: uuid.UUID,
    body: RemoveStrayModelsRequest,
    request: Request,
    user: User = Depends(require_permission("inference.deployments", "delete")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Delete them on the cluster: what deleting their deployments would have done.

    Only models the cluster runs now and no deployment here owns; the deletes
    are queued on the head, and the list shows them gone once they are.
    """
    try:
        return await takeover.remove_stray_models(
            session, _command_gateway(request),
            environment_id=environment_id, app_names=list(dict.fromkeys(body.app_names)), user_id=user.id,
        )
    except takeover.TakeoverError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.get("/{environment_id}/model-tls")
async def model_tls_status(
    environment_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Which of this cluster's models the gateway reaches over mutual TLS, and which not yet."""
    from faden_backend.services.inference import model_tls  # noqa: PLC0415

    try:
        return await model_tls.environment_status(session, environment_id)
    except model_tls.ModelTlsMoveError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{environment_id}/model-tls/move")
async def move_behind_model_tls(
    environment_id: uuid.UUID,
    request: Request,
    _user: User = Depends(require_permission(_ENV, "update")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Restart Serve on the cluster so its models are served behind the head's model-TLS proxy.

    The models stop and load again -- minutes for a large one.
    """
    from faden_backend.services.inference import model_tls  # noqa: PLC0415

    try:
        return await model_tls.move(session, _command_gateway(request), environment_id)
    except model_tls.ModelTlsMoveError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


class RayTlsSwitch(BaseModel):
    """Request body for switching Ray TLS: on or off."""

    on: bool


@router.get("/{environment_id}/ray-tls")
async def ray_tls_status(
    environment_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Whether Ray's traffic between this cluster's machines is encrypted (mutual TLS)."""
    from faden_backend.services.inference import ray_tls  # noqa: PLC0415

    try:
        return await ray_tls.environment_status(session, environment_id)
    except ray_tls.RayTlsError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{environment_id}/ray-tls")
async def switch_ray_tls(
    environment_id: uuid.UUID,
    body: RayTlsSwitch,
    _user: User = Depends(require_permission(_ENV, "update")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Switch Ray's mutual TLS between the machines on or off. The cluster restarts."""
    from faden_backend.services.inference import ray_tls  # noqa: PLC0415

    try:
        return await ray_tls.switch(session, environment_id, on=body.on)
    except ray_tls.RayTlsError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


class RuntimeSwitch(BaseModel):
    """Request body for switching a cluster's runtime: the runtime id."""

    runtime: str


@router.get("/{environment_id}/runtime")
async def runtime_status(
    environment_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Which runtime each of this cluster's machines runs, the ones it could, and whether an update is out."""
    from faden_backend.services.inference import runtime_choice  # noqa: PLC0415

    try:
        return await runtime_choice.environment_status(session, environment_id)
    except runtime_choice.RuntimeChoiceError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{environment_id}/runtime")
async def switch_runtime(
    environment_id: uuid.UUID,
    body: RuntimeSwitch,
    _user: User = Depends(require_permission(_ENV, "update")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Switch the cluster to another runtime. The cluster restarts on it."""
    from faden_backend.services.inference import runtime_choice  # noqa: PLC0415

    try:
        return await runtime_choice.switch(session, environment_id, body.runtime)
    except runtime_choice.RuntimeChoiceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("/{environment_id}/runtime/apply-settings")
async def apply_runtime_settings(
    environment_id: uuid.UUID,
    _user: User = Depends(require_permission(_ENV, "update")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Restart the cluster so its runtime containers start with this release's settings (mounts)."""
    from faden_backend.services.inference import runtime_choice  # noqa: PLC0415

    try:
        return await runtime_choice.apply_settings(session, environment_id)
    except runtime_choice.RuntimeChoiceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


class ModelDownloadsSwitch(BaseModel):
    """Request body for the machines-download switch: on or off."""

    on: bool


@router.get("/{environment_id}/model-downloads")
async def model_downloads_status(
    environment_id: uuid.UUID,
    request: Request,
    fresh: bool = Query(False, description="Ask the machines again rather than use an answer from the last minutes."),
    _user: User = Depends(require_permission(_ENV, "read")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Whether this cluster's machines download models from Hugging Face themselves, and whether each could."""
    from faden_backend.services.inference import machine_downloads  # noqa: PLC0415

    try:
        return await machine_downloads.environment_status(
            session, _command_gateway(request), environment_id, fresh=fresh,
        )
    except machine_downloads.MachineDownloadsError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{environment_id}/model-downloads")
async def switch_model_downloads(
    environment_id: uuid.UUID,
    body: ModelDownloadsSwitch,
    request: Request,
    _user: User = Depends(require_permission(_ENV, "update")),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Have the machines download models themselves, or copy them from this server. On needs every machine online."""
    from faden_backend.services.inference import machine_downloads  # noqa: PLC0415

    try:
        return await machine_downloads.switch(
            session, _command_gateway(request), environment_id, on=body.on, actor_id=_user.id,
        )
    except machine_downloads.MachineDownloadsError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
