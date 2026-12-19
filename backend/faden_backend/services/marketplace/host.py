"""Host a model from the marketplace: download it to this server if needed, then deploy it.

One step for the operator, two for the server, in this order and in one
transaction: the model record (joining a download already running, or reusing
a copy already kept) and the deployment. The deployment waits for the files --
the reconciler holds it in "preparing" until the download finishes and the
files are copied to the machines -- so nothing here waits for gigabytes.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any

from faden_backend.services.llm.hub_repo import REFUSED as HUB_REPO_REFUSED
from faden_backend.services.llm.hub_repo import is_hub_repo_id

#: Settings that belong to the copy's shape, set from the host form rather
#: than typed as engine flags: the cluster decides these.
SHAPE_KEYS = frozenset({"tensor_parallel_size", "pipeline_parallel_size", "served_model_name", "model", "port", "host"})


class HostError(ValueError):
    """The request cannot be hosted as asked; the message says why."""


@dataclass
class HostRequest:
    repo_id: str
    environment_id: uuid.UUID
    name: str
    alias: str | None
    copies: int
    gpus_per_copy: float
    engine_config: dict[str, Any]
    revision: str | None = None
    #: Whether the model sees pictures (from its facts); the deployment says so to the gateway.
    vision: bool | None = None
    #: A model that makes pictures (a diffusers pipeline): it runs in the image app, not vLLM.
    images: bool = False
    #: The cluster machine every copy runs on; None lets Ray place them.
    machine: str | None = None


def deployment_name(repo_id: str) -> str:
    """A name the backend accepts, from the repository's own."""
    base = repo_id.split("/")[-1].lower()
    return re.sub(r"[^a-z0-9-]+", "-", base).strip("-")[:120] or "model"


def build_spec(request: HostRequest) -> dict[str, Any]:
    """The deployment spec for *request*: shape from the form, engine settings as given."""
    engine = {k: v for k, v in (request.engine_config or {}).items() if k not in SHAPE_KEYS and v is not None}
    gpus = float(request.gpus_per_copy)
    if gpus <= 0:
        raise HostError("A copy needs at least part of an accelerator.")
    if request.images:
        return _image_spec(request, engine, gpus)
    if gpus >= 1 and not float(gpus).is_integer():
        raise HostError("More than one accelerator per copy must be a whole number.")
    tp = int(gpus) if gpus >= 1 else 1
    if tp > 1 and request.vision is not False and "mm_encoder_tp_mode" not in engine:
        # A split copy splits a vision encoder too, and not every encoder can be:
        # Qwen3.8-Flash-Next's NVFP4 encoder stopped vLLM with "in features size
        # is not multiple of 16" (.22, 13 Nov 2026). Data mode keeps the whole
        # encoder on each accelerator. vLLM 0.31 falls back by itself for a model
        # without it, and a model that sees no pictures ignores it.
        engine["mm_encoder_tp_mode"] = "data"
    if gpus < 1 and float(engine.get("gpu_memory_utilization") or 1.0) > gpus + 1e-9:
        # A copy told it may use more of the card than it reserved -- vLLM's
        # own default is 0.9 -- would crowd the others it shares the card with.
        engine["gpu_memory_utilization"] = round(gpus, 2)
    spec: dict[str, Any] = {
        "api_version": "inference.fadenstack.com/v1alpha1",
        "engine": {"name": "vllm", "config": engine},
        "scale": {"replicas": max(1, int(request.copies))},
        "resources": {"replica": {"gpus": int(gpus) if gpus >= 1 else round(gpus, 2)}},
        "service": {
            "path": "/v1", "openai": True,
            **({"alias": request.alias} if request.alias else {}),
            **({"vision": request.vision} if request.vision is not None else {}),
        },
    }
    if tp > 1:
        spec["topology"] = {"tensor_parallel_size": tp}
    if request.machine:
        spec["resources"]["replica"]["machine"] = request.machine
    if request.revision:
        spec["artifacts"] = {"source": "sync", "revision": request.revision}
    return spec


def _image_spec(request: HostRequest, engine: dict[str, Any], gpus: float) -> dict[str, Any]:
    """A picture model's spec: the image app on one device (or a share of one), its picture settings."""
    from faden_backend.services.inference.drivers.ray.compiler import (  # noqa: PLC0415
        IMAGE_ENGINE,
        IMAGE_SETTINGS,
    )

    if gpus > 1:
        raise HostError("A picture model runs on one accelerator, or a share of one.")
    settings = {k: v for k, v in engine.items() if k in IMAGE_SETTINGS}
    replica: dict[str, Any] = {"gpus": 1 if gpus >= 1 else round(gpus, 2)}
    if request.machine:
        replica["machine"] = request.machine
    spec: dict[str, Any] = {
        "api_version": "inference.fadenstack.com/v1alpha1",
        "engine": {"name": IMAGE_ENGINE, "config": settings},
        "scale": {"replicas": max(1, int(request.copies))},
        "resources": {"replica": replica},
        "service": {"path": "/v1", "openai": True, **({"alias": request.alias} if request.alias else {})},
    }
    if request.revision:
        spec["artifacts"] = {"source": "sync", "revision": request.revision}
    return spec


async def host(
    session: Any,
    llm_service: Any,
    request: HostRequest,
    *,
    allow_guarded: bool = False,
    approved_by: str = "",
) -> dict[str, Any]:
    """Keep (or reuse) the model, create the deployment; return both ids and what happened.

    *llm_service* starts the download (the application's shared ``LLMService``).
    *allow_guarded*: the caller is a superuser (see ``DeploymentService.create``).
    The check runs before the download starts, so a refused request fetches nothing.
    """
    from faden_backend.db.dao.llm_dao import DownloadJobDAO, ModelDAO  # noqa: PLC0415
    from faden_backend.services.inference.service import DeploymentService, refuse_new_pictures  # noqa: PLC0415

    if not is_hub_repo_id(request.repo_id):
        raise HostError(HUB_REPO_REFUSED)
    spec = build_spec(request)
    # A picture model while image generation is off: refused before anything is downloaded.
    refuse_new_pictures(spec)
    DeploymentService._guard_spec(spec, previous=None, allow_guarded=allow_guarded, approved_by=approved_by)

    model_dao = ModelDAO(session)
    kept = await model_dao.find_by_repo(request.repo_id, request.revision)
    model, job = await llm_service.start_download(
        model_dao,
        DownloadJobDAO(session),
        hf_repo_id=request.repo_id,
        hf_revision=request.revision,
        display_name=request.repo_id.split("/")[-1],
        tags=["marketplace"],
    )
    deployment = await DeploymentService(session).create(
        environment_id=request.environment_id,
        model_id=model.id,
        name=request.name.strip() or deployment_name(request.repo_id),
        spec=spec,
        allow_guarded=allow_guarded,
        approved_by=approved_by,
    )
    return {
        "deployment_id": str(deployment.id),
        "model_id": str(model.id),
        "download": "kept" if kept is not None and job is None else ("started" if job is not None else "none"),
        "download_error": getattr(job, "error_message", None) if job is not None else None,
        "spec": spec,
    }
