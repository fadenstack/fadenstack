"""The name a deployment's model answers to, as its engine reports it.

Ray Serve labels every vLLM metric with ``model_name``: the model id the
deployment was compiled with. The driver publishes that id on the deployment's
endpoint as ``published_json["model"]``. Monitoring asks for the same value, so
that a card or a dashboard line belongs to one deployment and not to the
whole cluster.

The ``openai`` endpoint is read first because it is the one the gateway is
given (``publication.py``); any other endpoint of the deployment is a fallback.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import (
    DeploymentDesiredState,
    InferenceDeployment,
    InferenceEndpoint,
)


def _served(published: Iterable[Any]) -> str | None:
    """The first published document that names a model."""
    return next(
        (str(doc["model"]) for doc in published if isinstance(doc, dict) and doc.get("model")),
        None,
    )


async def served_model_name(session: AsyncSession, deployment_id: uuid.UUID) -> str | None:
    """The served name of one deployment's model, or ``None`` before it is published."""
    rows = await session.execute(
        select(InferenceEndpoint.published_json)
        .where(InferenceEndpoint.deployment_id == deployment_id)
        .order_by(InferenceEndpoint.name != "openai"),
    )
    return _served(rows.scalars())


async def cluster_served_models(session: AsyncSession, environment_id: uuid.UUID) -> list[str]:
    """The served names of the models a cluster should run, sorted, each once.

    A model is listed from the first reconcile after its endpoint is published,
    whether it has served a request or not. Its engine's metrics cannot list it:
    Ray creates a counter only when it first goes up, so a model that has not
    served yet publishes almost nothing. A stopped or deleted deployment is
    left out.
    """
    rows = await session.execute(
        select(InferenceEndpoint.deployment_id, InferenceEndpoint.published_json)
        .join(InferenceDeployment, InferenceDeployment.id == InferenceEndpoint.deployment_id)
        .where(
            InferenceDeployment.environment_id == environment_id,
            InferenceDeployment.desired_state == DeploymentDesiredState.ACTIVE.value,
        )
        .order_by(InferenceEndpoint.deployment_id, InferenceEndpoint.name != "openai"),
    )
    by_deployment: dict[uuid.UUID, list[Any]] = {}
    for deployment_id, published in rows.all():
        by_deployment.setdefault(deployment_id, []).append(published)
    names = {_served(docs) for docs in by_deployment.values()}
    return sorted(name for name in names if name)
