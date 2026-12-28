"""The model marketplace: browse Hugging Face, see what fits your clusters, host a model.

Every list answers with ``hub``: ``online`` or ``offline``. A server without
internet access is a normal installation: it still gets the curated list and
the models it already keeps, with a note, rather than an error page.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.inference.drivers.vllm_metal import metal_policy
from faden_backend.services.llm import image_generation
from faden_backend.services.marketplace import compat as compat_mod
from faden_backend.services.marketplace import curated as curated_mod
from faden_backend.services.marketplace import facts as facts_mod
from faden_backend.services.marketplace import fit as fit_mod
from faden_backend.services.marketplace import recipes as recipes_mod
from faden_backend.services.marketplace import settings as settings_mod
from faden_backend.services.marketplace.hardware import cluster_hardware
from faden_backend.services.marketplace.host import HostError, HostRequest, host
from faden_backend.services.marketplace.hub import HubClient, HubNotFound, HubUnavailable
from faden_backend.web.api.llm.dependencies import get_llm_service
from faden_backend.web.api.rbac import require_permission

log = logging.getLogger(__name__)
router = APIRouter()

_READ = require_permission("llm.models", "read")


async def _hub(session: AsyncSession) -> HubClient:
    """A Hub client carrying this server's Hugging Face token, when one is set."""
    from faden_backend.services.llm import hf_token  # noqa: PLC0415

    token, _source = await hf_token.resolve(session)
    return HubClient(token=token)


async def _local(session: AsyncSession) -> dict[str, dict[str, Any]]:
    """The models this server keeps, by repository.

    Each with its status, how many deployments use it, and whether its files
    are here (``on_server``): a catalogue entry alone is not a copy.
    """
    from sqlalchemy import func, select  # noqa: PLC0415

    from faden_backend.db.models.inference import InferenceDeployment  # noqa: PLC0415
    from faden_backend.db.models.llm import LLMModel, ModelStatus  # noqa: PLC0415
    from faden_backend.services.llm.artifacts import server_has_files  # noqa: PLC0415

    counts = dict((await session.execute(
        select(InferenceDeployment.model_id, func.count()).group_by(InferenceDeployment.model_id),
    )).all())
    kept: dict[str, dict[str, Any]] = {}
    for model in (await session.execute(select(LLMModel).where(LLMModel.status != ModelStatus.DELETING))).scalars():
        if not model.hf_repo_id:
            continue
        entry = kept.get(model.hf_repo_id)
        rank = {"available": 0, "downloading": 1}.get(str(model.status.value if hasattr(model.status, "value") else model.status), 2)
        if entry is None or rank < entry["_rank"]:
            kept[model.hf_repo_id] = {
                "model_id": str(model.id),
                "status": str(model.status.value if hasattr(model.status, "value") else model.status),
                "deployments": int(counts.get(model.id, 0)),
                "_rank": rank,
            }
    for repo_id, entry in kept.items():
        entry.pop("_rank", None)
        entry["on_server"] = server_has_files(repo_id)
    return kept


def _cluster(hardware: list[fit_mod.ClusterHardware], cluster_id: str | None) -> fit_mod.ClusterHardware | None:
    if cluster_id:
        return next((c for c in hardware if c.environment_id == cluster_id), None)
    usable = [c for c in hardware if c.gpus]
    return usable[0] if usable else (hardware[0] if hardware else None)


def _for_cluster(card: dict[str, Any], cluster: fit_mod.ClusterHardware | None) -> dict[str, Any]:
    """The card as *cluster* sees it: MLX weights run on a Mac, and nowhere else."""
    if card.get("format") != "mlx" or cluster is None or not cluster.metal:
        return dict(card)
    task = str(card.get("task") or "")
    runnable, why_not = facts_mod.vllm_runnable("mlx", task, card.get("pipeline"), mac=True)
    return {**card, "runnable": runnable, "not_runnable_reason": why_not}


def _decorate(card: dict[str, Any], cluster: fit_mod.ClusterHardware | None,
              local: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """A card with its fit on *cluster* and whether this server keeps it."""
    item = _for_cluster(card, cluster)
    if cluster is not None and item.get("runnable", True):
        needs = fit_mod.quick_needs(item.get("weights_bytes"), single_device=item.get("task") == "images")
        item["fit"] = fit_mod.plan(needs, cluster).to_dict()
    else:
        item["fit"] = None
    item["local"] = local.get(item["repo_id"])
    return item


def _curated_card(entry: curated_mod.Curated) -> dict[str, Any]:
    """What can be shown for a curated model without the Hub."""
    return {
        "repo_id": entry.repo_id,
        "name": entry.repo_id.split("/")[-1],
        "author": entry.repo_id.split("/")[0],
        "params_b": entry.params_b,
        "weights_bytes": None,
        "capabilities": list(entry.capabilities),
        "task": entry.group if entry.group in {"embedding", "vision", "images"} else "chat",
        "runnable": True,
        "format": "diffusers" if entry.group == "images" else "safetensors",
    }


@router.get("/image-generation")
async def image_generation_state(_user: User = Depends(current_active_user)) -> dict[str, Any]:
    """Whether this version makes pictures; any signed-in person may ask.

    Off in 0.7.1 (``services/llm/image_generation``): the console then offers no image hosting and
    shows the note.
    """
    return {"enabled": image_generation.ENABLED, "code": image_generation.CODE}


@router.get("/clusters")
async def clusters(
    _user: User = Depends(_READ),
    session: AsyncSession = Depends(get_db_session),
) -> list[dict[str, Any]]:
    """Each cluster with its accelerators: what the fit check measures against."""
    return [c.to_dict() for c in await cluster_hardware(session)]


@router.get("/recommended")
async def recommended(
    cluster_id: str | None = None,
    _user: User = Depends(_READ),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """The curated list, grouped, with each model's fit on the chosen cluster."""
    hardware = await cluster_hardware(session)
    cluster = _cluster(hardware, cluster_id)
    local = await _local(session)
    hub_state = "online"
    try:
        cards = await (await _hub(session)).cards_for([c.repo_id for c in curated_mod.CURATED])
    except HubUnavailable:
        hub_state, cards = "offline", {}
    items = []
    for entry in curated_mod.CURATED:
        card = cards.get(entry.repo_id) or _curated_card(entry)
        if entry.capabilities:
            card = {**card, "capabilities": sorted(set(card.get("capabilities") or []) | set(entry.capabilities))}
        item = _decorate(card, cluster, local)
        item["curated"] = {"group": entry.group, "blurb": entry.blurb, "verified": entry.verified}
        items.append(item)
    return {
        "hub": hub_state,
        "cluster_id": cluster.environment_id if cluster else None,
        "groups": list(curated_mod.GROUPS),
        "items": items,
    }


@router.get("/search")
async def search(
    q: str = "",
    sort: Literal["trending", "downloads", "likes", "recent"] = "trending",
    task: Literal["chat", "embedding", "vision", "images"] = "chat",
    limit: int = Query(40, ge=1, le=100),
    cluster_id: str | None = None,
    author: str | None = Query(None, max_length=96, pattern=r"^[A-Za-z0-9][\w.-]*$"),
    _user: User = Depends(_READ),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Models on the Hub, with their fit on the chosen cluster.

    *q* may use ``*`` (any text) and ``?`` (one character); *author* keeps one
    organisation's or person's models.
    """
    hardware = await cluster_hardware(session)
    cluster = _cluster(hardware, cluster_id)
    local = await _local(session)
    try:
        cards = await (await _hub(session)).search(q, sort=sort, task=task, limit=limit, author=author)
    except HubUnavailable:
        return {"hub": "offline", "cluster_id": cluster.environment_id if cluster else None, "items": []}
    for card in cards:
        entry = curated_mod.curated_for(card["repo_id"])
        if entry is not None:
            card["curated"] = {"group": entry.group, "blurb": entry.blurb, "verified": entry.verified}
    return {
        "hub": "online",
        "cluster_id": cluster.environment_id if cluster else None,
        "items": [_decorate(card, cluster, local) for card in cards],
    }


@router.get("/avatars/{author}")
async def avatar(
    author: str,
    _user: User = Depends(_READ),
) -> Response:
    """The Hub picture of a model's owner, for its card; 404 when there is none."""
    from faden_backend.services.marketplace.hub import fetch_avatar  # noqa: PLC0415

    found = await fetch_avatar(author)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="No avatar.")
    content_type, content = found
    return Response(
        content=content,
        media_type=content_type,
        headers={
            "Cache-Control": "private, max-age=86400",
            # Someone else's upload, on our origin: never sniffed, never scripted.
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@router.get("/kept")
async def kept(
    _user: User = Depends(_READ),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """Every model this server keeps, for managing them: status, size, download, what uses it.

    One answer for the whole "On this server" view, polled while anything
    downloads. A download is the worker's job, not the page's: leaving and
    coming back finds it where it has got to.
    """
    from sqlalchemy import func, select  # noqa: PLC0415

    from faden_backend.db.models.inference import InferenceDeployment, InferenceEnvironment  # noqa: PLC0415
    from faden_backend.db.models.llm import (  # noqa: PLC0415
        DownloadJob,
        LLMModel,
        LLMRuntime,
        ModelArtifact,
        ModelStatus,
    )

    def _value(v: Any) -> Any:
        return getattr(v, "value", v)

    models = list((await session.execute(
        select(LLMModel).where(LLMModel.status != ModelStatus.DELETING).order_by(LLMModel.created_at.desc()),
    )).scalars())
    sizes = dict((await session.execute(
        select(ModelArtifact.model_id, func.coalesce(func.sum(ModelArtifact.size_bytes), 0))
        .group_by(ModelArtifact.model_id),
    )).all())
    latest_jobs: dict[Any, Any] = {}
    for job in (await session.execute(select(DownloadJob).order_by(DownloadJob.created_at.asc()))).scalars():
        latest_jobs[job.model_id] = job
    deployments: dict[Any, list[dict[str, Any]]] = {}
    rows = await session.execute(
        select(InferenceDeployment, InferenceEnvironment.name)
        .join(InferenceEnvironment, InferenceEnvironment.id == InferenceDeployment.environment_id, isouter=True),
    )
    for dep, env_name in rows.all():
        deployments.setdefault(dep.model_id, []).append({
            "id": str(dep.id),
            "name": dep.name,
            "cluster": env_name,
            "phase": dep.phase,
            "desired_state": dep.desired_state,
        })
    runtimes: dict[Any, list[dict[str, Any]]] = {}
    for rt in (await session.execute(select(LLMRuntime))).scalars():
        runtimes.setdefault(rt.model_id, []).append({"id": str(rt.id), "name": rt.name, "status": _value(rt.status)})

    items = []
    for model in models:
        job = latest_jobs.get(model.id)
        items.append({
            "model_id": str(model.id),
            "display_name": model.display_name,
            "hf_repo_id": model.hf_repo_id,
            "hf_revision": model.hf_revision,
            "source": _value(model.source),
            "status": _value(model.status),
            "created_at": model.created_at.isoformat() if model.created_at else None,
            "size_bytes": int(sizes.get(model.id) or 0) or None,
            "download": None if job is None else {
                "job_id": str(job.id),
                "status": _value(job.status),
                "progress": job.progress,
                "error": job.error_message,
                "updated_at": job.updated_at.isoformat() if job.updated_at else None,
            },
            "deployments": deployments.get(model.id, []),
            "runtimes": runtimes.get(model.id, []),
        })
    return {"items": items}


def _needs(detail: dict[str, Any]) -> fit_mod.ModelNeeds:
    """What serving the model takes, from its card."""
    arch = detail.get("architecture_facts") or {}
    return fit_mod.ModelNeeds(
        weights_bytes=detail.get("weights_bytes"),
        kv_bytes_per_token=detail.get("kv_bytes_per_token"),
        max_context=detail.get("max_context"),
        attention_heads=arch.get("num_attention_heads"),
        kv_heads=arch.get("num_kv_heads"),
        kv_replicated=bool(arch.get("kv_lora_rank")),
        single_device=detail.get("task") == "images",
        recurrent=bool(arch.get("recurrent_layers")),
        state_bytes_per_sequence=arch.get("state_bytes_per_sequence"),
    )


@router.get("/models/{repo_id:path}")
async def model_detail(
    repo_id: str,
    cluster_id: str | None = None,
    context: int | None = Query(None, ge=256, le=4_194_304),
    #: Mac only: re-plan for this many requests at once and this dtype (the form's choices).
    sequences: int | None = Query(None, ge=1, le=100_000),
    dtype: str | None = Query(None, max_length=32),
    _user: User = Depends(_READ),
    session: AsyncSession = Depends(get_db_session),
) -> dict[str, Any]:
    """One model: what it is, how it fits each cluster, and the settings suggested for it."""
    hardware = await cluster_hardware(session)
    local = await _local(session)
    entry = curated_mod.curated_for(repo_id)
    hub_state = "online"
    hub = await _hub(session)
    try:
        detail = await hub.detail(repo_id)
    except HubNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"{repo_id} is not on Hugging Face, or needs access.") from exc
    except HubUnavailable:
        # The card a list fetched a moment ago still knows the model's size,
        # which is what the fit needs; the curated entry alone does not.
        cached = hub.cached_card(repo_id)
        if cached is None and entry is None and repo_id not in local:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="Hugging Face is not reachable from this server.") from None
        hub_state = "offline"
        detail = dict(cached) if cached else _curated_card(entry) if entry else {
            "repo_id": repo_id, "name": repo_id.split("/")[-1], "capabilities": [], "task": "chat", "runnable": True,
        }
    if entry is not None:
        detail["curated"] = {"group": entry.group, "blurb": entry.blurb, "verified": entry.verified}
        if entry.capabilities:
            detail["capabilities"] = sorted(set(detail.get("capabilities") or []) | set(entry.capabilities))
    arch = detail.get("architecture_facts") or {}
    needs = _needs(detail)
    def _plan(c: fit_mod.ClusterHardware) -> fit_mod.Fit:
        if c.metal:
            return fit_mod.plan(needs, c, context=context, sequences=sequences,
                                kv_dtype_bytes=fit_mod.kv_dtype_bytes_for(dtype))
        return fit_mod.plan(needs, c, context=context)

    fits = {c.environment_id: _plan(c).to_dict() for c in hardware}
    # Whether each cluster's runtime can load it at all -- said here, before
    # anyone downloads 132 GB to find out (services/marketplace/compat.py).
    compatibility = {c.environment_id: compat_mod.check(arch, c.runtime).to_dict() for c in hardware}
    chosen = _cluster(hardware, cluster_id)
    chosen_fit = _plan(chosen) if chosen is not None else None
    suggestion = settings_mod.suggest(detail, chosen_fit if chosen_fit and chosen_fit.status == "fits" else None)
    # vLLM's own recipe, when it publishes one: ahead of our family rules,
    # behind the settings we tested ourselves (curated, below).
    recipe = None
    if hub_state == "online":
        recipe = await recipes_mod.recipe_for(repo_id, accelerator=chosen.accelerator_name if chosen else None)
    if recipe is not None:
        for key, value in recipe.config.items():
            suggestion["config"][key] = value
            suggestion["reasons"][key] = "recipe"
    if entry is not None and entry.settings:
        suggestion["config"].update(entry.settings)
        suggestion["reasons"].update({k: "curated" for k in entry.settings})
    # A recipe is written for its own hardware: the fit checks what it set for this cluster.
    checked_fit = chosen_fit if chosen_fit and chosen_fit.status == "fits" else None
    if chosen is not None and chosen.metal:
        # A Mac: only what vLLM-Metal can run, with the memory of its own plan.
        metal_policy.restrict(suggestion)
        metal_policy.apply_fit(suggestion, checked_fit)
    settings_mod.reconcile(suggestion, checked_fit, needs)
    return {
        "hub": hub_state,
        "model": _for_cluster(detail, chosen),
        "clusters": [c.to_dict() for c in hardware],
        "cluster_id": chosen.environment_id if chosen else None,
        "fits": fits,
        "compatibility": compatibility,
        "suggested": suggestion,
        "metal_policy": metal_policy.form_policy() if chosen is not None and chosen.metal else None,
        "recipe": recipe.to_dict(vllm_version=chosen.vllm_version if chosen else None) if recipe else None,
        "local": local.get(repo_id),
    }


class HostBody(BaseModel):
    repo_id: str = Field(min_length=3, max_length=256)
    revision: str | None = Field(default=None, max_length=128)
    environment_id: uuid.UUID
    name: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9-]*$")
    alias: str | None = Field(default=None, max_length=128)
    copies: int = Field(default=1, ge=1, le=64)
    gpus_per_copy: float = Field(default=1, gt=0, le=64)
    engine_config: dict[str, Any] = Field(default_factory=dict)
    #: Host it even though the cluster's runtime cannot load it (it will fail to start).
    ignore_compatibility: bool = False
    #: The cluster machine every copy runs on (its name); omit to let Ray place them.
    machine: str | None = Field(default=None, max_length=255)


async def _refuse_if_it_cannot_run(session: AsyncSession, repo_id: str, environment_id: uuid.UUID) -> None:
    """409 when the cluster's runtime cannot load the model; nothing is downloaded then.

    Not knowing -- the Hub unreachable, no config -- is no reason to refuse.
    """
    try:
        detail = await (await _hub(session)).detail(repo_id)
    except (HubNotFound, HubUnavailable):
        return
    cluster = next((c for c in await cluster_hardware(session) if c.environment_id == str(environment_id)), None)
    if cluster is None:
        return
    if detail.get("format") == "mlx" and not cluster.metal:
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="MLX weights run only on a Mac with Apple silicon.",
        )
    verdict = compat_mod.check(detail.get("architecture_facts"), cluster.runtime)
    if verdict.status == compat_mod.CANNOT_RUN:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=verdict.message)


async def _capabilities(session: AsyncSession, repo_id: str) -> list[str] | None:
    """The model's capabilities from its facts (the Hub's answer is cached), the curated list's when
    the Hub is out of reach; None when neither knows."""
    try:
        detail = await (await _hub(session)).detail(repo_id)
    except (HubNotFound, HubUnavailable):
        entry = curated_mod.curated_for(repo_id)
        if entry is None:
            return None
        return list(entry.capabilities) + (["images"] if entry.group == "images" else [])
    capabilities = detail.get("capabilities")
    return list(capabilities) if isinstance(capabilities, list) else None


async def _sees_pictures(session: AsyncSession, repo_id: str) -> bool | None:
    """Whether the model sees pictures, from its facts (the Hub's answer is cached); None when not known."""
    capabilities = await _capabilities(session, repo_id)
    return "vision" in capabilities if capabilities is not None else None


async def _check_for_mac(session: AsyncSession, body: HostBody) -> dict[str, Any]:
    """On a Mac environment: refuse settings vLLM-Metal cannot run and a model that does not fit.

    Returns the engine settings to use, with the Mac plan's memory share
    filled in where the form left it out. Other clusters: unchanged.
    """
    cluster = next((c for c in await cluster_hardware(session) if c.environment_id == str(body.environment_id)), None)
    if cluster is None or not cluster.metal:
        return body.engine_config
    problem = metal_policy.check(body.engine_config)
    if problem:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=problem)
    config = dict(body.engine_config)
    try:
        detail = await (await _hub(session)).detail(body.repo_id.strip())
    except (HubNotFound, HubUnavailable):
        return config  # size unknown: the machine's own admission has the last word
    asked_len = config.get("max_model_len")
    asked_seqs = config.get("max_num_seqs")
    needs = _needs(detail)
    chosen = fit_mod.plan_metal(
        needs, cluster.metal, context=int(asked_len) if asked_len else None,
        sequences=int(asked_seqs) if asked_seqs else None,
        kv_dtype_bytes=fit_mod.kv_dtype_bytes_for(config.get("dtype")),
    )
    info = chosen.metal or {}
    if chosen.status == "too_large":
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"This model does not fit this Mac: it needs about {(chosen.needed_bytes_per_gpu or 0) / 2**30:.1f} GiB "
                f"and the engine may use {(info.get('ceiling_bytes') or 0) / 2**30:.1f} GiB"
                f"{' (estimated)' if info.get('estimated') else ''}."
            ),
        )
    if chosen.status != "fits":
        return config
    if asked_len and chosen.context is not None and int(asked_len) != chosen.context:
        if needs.max_context and int(asked_len) > needs.max_context:
            config["max_model_len"] = chosen.context  # the model's own limit: a start with more would fail
        else:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"A context of {int(asked_len)} tokens does not fit this Mac; {chosen.context} does.",
            )
    asked_share = config.get("gpu_memory_utilization")
    working_set = int(info.get("working_set_bytes") or 0)
    if asked_share and working_set and float(asked_share) * working_set < (chosen.needed_bytes_per_gpu or 0):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"A memory share of {float(asked_share):.0%} is too little: the model needs about "
                f"{(chosen.needed_bytes_per_gpu or 0) / 2**30:.1f} GiB of {working_set / 2**30:.1f} GiB."
            ),
        )
    config.setdefault("gpu_memory_utilization", chosen.suggested_gpu_memory_utilization)
    config.setdefault("max_num_seqs", chosen.max_num_seqs)
    config.setdefault("max_model_len", chosen.context)
    return config


@router.post("/host", status_code=status.HTTP_201_CREATED)
async def host_model(
    body: HostBody,
    _can_download: User = Depends(require_permission("llm.models", "download")),
    _can_deploy: User = Depends(require_permission("inference.deployments", "create")),
    session: AsyncSession = Depends(get_db_session),
    llm_service: Any = Depends(get_llm_service),
) -> dict[str, Any]:
    """Keep the model on this server (downloading it if needed) and deploy it to a cluster.

    Engine settings that run code or read node files are a superuser's to set (403 otherwise).
    """
    from faden_backend.services.inference.service import (  # noqa: PLC0415
        ForbiddenError,
        ImagesDisabledError,
        InferenceError,
    )

    if not body.ignore_compatibility:
        await _refuse_if_it_cannot_run(session, body.repo_id.strip(), body.environment_id)
    engine_config = await _check_for_mac(session, body)
    capabilities = await _capabilities(session, body.repo_id.strip()) or []
    try:
        return await host(session, llm_service, HostRequest(
            repo_id=body.repo_id.strip(),
            environment_id=body.environment_id,
            name=body.name,
            alias=(body.alias or "").strip() or None,
            copies=body.copies,
            gpus_per_copy=body.gpus_per_copy,
            engine_config=engine_config,
            revision=(body.revision or "").strip() or None,
            vision=await _sees_pictures(session, body.repo_id.strip()),
            images="images" in capabilities,
            machine=(body.machine or "").strip() or None,
        ), allow_guarded=bool(_can_deploy.is_superuser), approved_by=str(_can_deploy.id))
    except HostError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ImagesDisabledError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=exc.detail) from exc
    except ForbiddenError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail=exc.detail) from exc
    except InferenceError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
