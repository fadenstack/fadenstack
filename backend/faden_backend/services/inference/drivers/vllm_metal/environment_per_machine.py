"""Set up an environment for one vLLM Metal machine."""

from __future__ import annotations

import re
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.inference import InferenceEnvironment
from faden_backend.services.inference.drivers.vllm_metal.admission import KEY, node_refusal

#: The name agent 0.3.x and later gives a Mac by default: from its machine id, no host name in it.
_NEUTRAL_MAC_NAME = re.compile(r"mac-[0-9a-f]{12}")


def default_name(node: object, node_id: uuid.UUID) -> str:
    """The environment's name when the administrator gives none: never the Mac's host name.

    A Mac that joined under its host name carries it as its agent id, and a host
    name often holds a person's name. Such a Mac's environment takes its name
    from the machine's id in Fadenstack instead.
    """
    agent_id = str(getattr(node, "agent_id", None) or "")
    return agent_id if _NEUTRAL_MAC_NAME.fullmatch(agent_id) else f"mac-{str(node_id)[:8]}"


async def create_environment_per_machine(
    session: AsyncSession, node_id: uuid.UUID, name: str | None = None,
) -> tuple[InferenceEnvironment, bool]:
    """The standalone environment for one Mac: made if it is not there, ``(environment, created)``.

    One environment per Mac, idempotent and safe under concurrent
    requests: they queue on a transaction-scoped advisory lock per node
    (and one for the shared control plane), so the second finds what the
    first made and gets the same environment whatever *name* it gave. The
    existing environment is returned before the agent is judged, so a Mac
    whose agent was later downgraded still opens its environment.
    """
    from faden_backend.services.inference.service import (  # noqa: PLC0415
        ConflictError,
        ControlPlaneService,
        EnvironmentService,
        NotFoundError,
    )

    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"standalone-env:{node_id}"},
    )
    node = await NodeControlDAO(session).get_node_by_id(node_id)
    if node is None:
        raise NotFoundError("node", node_id)
    service = EnvironmentService(session)
    planes = {cp.id: cp for cp in await service.control_plane_dao.list_all()}
    for membership in await service.node_dao.list_for_node(node_id):
        env = await service.dao.get(membership.environment_id)
        plane = planes.get(env.control_plane_id) if env else None
        if env is not None and plane is not None and plane.driver == KEY:
            return env, False
        if env is not None:
            raise ConflictError(
                f"This machine is already a member of {env.name}. Remove it from there first: "
                "a Mac serves either on its own or in a cluster, not both."
            )
    problem = node_refusal(node)
    if problem:
        raise ConflictError(problem)
    # The control plane is shared: its name is unique, so first-time creators take turns.
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('standalone-plane'))"))
    plane = next(
        (cp for cp in await service.control_plane_dao.list_all() if cp.driver == KEY and cp.enabled), None,
    )
    if plane is None:
        plane = await ControlPlaneService(session).create(
            name="standalone", driver=KEY,
            description="Each machine serves on its own: no cluster, no Ray.",
        )
    environment = await service.create(
        control_plane_id=plane.id, name=(name or default_name(node, node_id))[:128],
        description="One Mac, serving on its own.",
    )
    await service.add_node(environment.id, node_id, "head")
    return environment, True
