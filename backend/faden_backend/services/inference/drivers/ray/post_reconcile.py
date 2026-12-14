"""Follow-up work after reconciling a Ray environment."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import InferenceEnvironment, InferenceEnvironmentNode
from faden_backend.db.models.node_control import InfraNode
from faden_backend.services.inference.drivers.ray.admission import RayEnvironmentManager
from faden_backend.services.inference.drivers.ray.schemas import RayClusterStatus

if TYPE_CHECKING:
    from faden_backend.services.nodes.service import NodeControlService

log = logging.getLogger(__name__)


class RayReconcileEnvironmentManager(RayEnvironmentManager):
    """Update member status after the Ray lifecycle pass."""

    async def reconcile_environment(
        self,
        session: AsyncSession,
        environment: InferenceEnvironment,
        *,
        node_control: NodeControlService | None = None,
    ) -> None:
        await super().reconcile_environment(session, environment, node_control=node_control)
        await sync_member_status(session, environment)


async def sync_member_status(
    session: AsyncSession, environment: InferenceEnvironment
) -> None:
    """Write each member's liveness from the cluster observation onto its row.

    ``member_status`` had no writer at all.  It was renamed from ``ray_status``
    when the column was generalised across backends, and the rename moved the
    column without moving anything into it, so every membership row stayed
    ``NULL`` however healthy the cluster was.  The visible symptom was the
    topology diagram: its ring colour is chosen from this field, and a null
    means "not reporting", so a cluster with two live nodes serving traffic
    drew two grey circles and dashed edges.

    Matching Ray's nodes to ours is the same problem the scrape targets have.
    Ray identifies a node by its own 56-hex id and addresses it by whatever
    address it was started on -- the fabric link here, which is not the
    address we know the machine by.  The fabric plan is the bridge; the
    management address is tried too, because which one Ray reports depends on
    how the cluster was brought up.
    """
    try:
        stored = (environment.observed_status_json or {}).get("cluster") or {}
        ray_nodes = stored.get("nodes") or []
        if not ray_nodes:
            # Nothing observed yet.  Leaving the rows alone is right: a probe
            # that has not happened is not evidence that a node is down.
            return

        bindings = (
            ((environment.observed_status_json or {}).get("resolved_fabric") or {}).get(
                "node_bindings"
            )
            or {}
        )

        # Every address a Ray node might be reported under -> alive?  Ray keeps
        # the record of every raylet that ever ran, so a machine whose raylet
        # was restarted appears twice under one address: the live record and a
        # DEAD one, in no fixed order.  Any live record wins -- letting the
        # last one win showed a serving worker as dropped out whenever the
        # stale record happened to come after it.
        # The record is read the way cluster health reads it: the in-container
        # helper says ``alive``, the host-SDK path says ``state: ALIVE``.
        alive_by_address: dict[str, bool] = {}
        for entry in ray_nodes:
            if not isinstance(entry, dict):
                continue
            alive = RayClusterStatus._record_is_alive(entry)  # noqa: SLF001
            for key in ("node_ip", "node_manager_address", "node_name"):
                value = entry.get(key)
                if value:
                    address = str(value).strip()
                    alive_by_address[address] = alive_by_address.get(address, False) or alive

        members = (
            await session.execute(
                select(InferenceEnvironmentNode).where(
                    InferenceEnvironmentNode.environment_id == environment.id
                )
            )
        ).scalars().all()

        now = datetime.now(timezone.utc)
        for member in members:
            addresses: list[str] = []
            binding = bindings.get(str(member.node_id)) or {}
            if isinstance(binding, dict) and binding.get("ip"):
                addresses.append(str(binding["ip"]).strip())
            node = await session.get(InfraNode, member.node_id)
            if node is not None and node.host:
                addresses.append(str(node.host).strip())

            alive = next(
                (alive_by_address[a] for a in addresses if a in alive_by_address),
                None,
            )
            if alive is None:
                # The cluster was observed and does not know this machine.
                # That is a real answer -- it has not joined -- and distinct
                # from never having looked.
                member.member_status = "unknown"
                continue

            member.member_status = "alive" if alive else "dead"
            if alive and member.joined_at is None:
                # First time we have seen it in the cluster.  Approximate, but
                # a date is more use than a blank, and it only ever set once.
                member.joined_at = now
    except Exception:  # noqa: BLE001 - a display field never fails a reconcile
        log.exception(
            "Could not record member status for environment %s", environment.id
        )
