"""Follow-up work after reconciling a Ray environment."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.inference import InferenceEnvironment, InferenceEnvironmentNode
from faden_backend.db.models.node_control import InfraNode
from faden_backend.services.inference.drivers.ray.admission import RayEnvironmentManager
from faden_backend.services.inference.drivers.ray.schemas import RayClusterStatus

if TYPE_CHECKING:
    from faden_backend.services.inference.drivers.ray.driver import RayDriver
    from faden_backend.services.nodes.service import NodeControlService

log = logging.getLogger(__name__)


class RayReconcileEnvironmentManager(RayEnvironmentManager):
    """Update members and monitoring after the Ray lifecycle pass."""

    def __init__(self, driver: RayDriver) -> None:
        super().__init__()
        self._driver = driver

    async def reconcile_environment(
        self,
        session: AsyncSession,
        environment: InferenceEnvironment,
        *,
        node_control: NodeControlService | None = None,
    ) -> None:
        await super().reconcile_environment(session, environment, node_control=node_control)
        await sync_member_status(session, environment)
        await sync_prometheus_targets(session, environment, self._driver)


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


async def sync_prometheus_targets(
    session: AsyncSession, environment: InferenceEnvironment, driver: Any = None
) -> None:
    """Register the environment's Ray metrics endpoints for file_sd discovery.

    Best-effort: a monitoring problem must never fail a reconcile, because the
    cluster is fine either way and a failed reconcile would stop real work.
    """
    try:
        from faden_backend.services.llm.monitoring import (  # noqa: PLC0415
            cluster_models,
            get_monitoring_provisioner,
        )

        # The shared accessor, not a fresh instance: it returns None when
        # monitoring is disabled, and it owns the debounced reload state.
        provisioner = get_monitoring_provisioner()
        if provisioner is None:
            return

        # Stopped, failed, or on its way down: nothing is serving metrics, and
        # the ports it had will not be reused. Keeping them left Prometheus
        # dialling dead addresses for as long as the file lived.
        if environment.desired_state != "running" or str(environment.status) in (
            "stopped",
            "failed",
        ):
            await provisioner.remove_ray_targets(environment.id)
            return

        stored = (environment.observed_status_json or {}).get("cluster") or {}
        raw_targets = ((stored.get("metrics") or {}).get("targets")) or []
        if not raw_targets:
            return

        # The environment's own driver (resolved from its control plane by
        # the caller), not a hardcoded one.
        if driver is None or not hasattr(driver, "_scrape_targets"):
            return

        # Reuse the driver's translation: Ray advertises fabric addresses, and
        # a scrape target has to be one Prometheus can actually dial.
        resolved = await driver._scrape_targets(
            session, stored.get("metrics"), environment
        )
        await provisioner.sync_ray_targets(
            environment_id=environment.id,
            environment_name=environment.name,
            targets=[{"address": t.address, "port": t.port} for t in resolved],
        )
        # A cluster with scrape targets and no dashboard is a cluster whose
        # metrics exist and cannot be looked at.  Rendered here, from the
        # same name the targets are labelled with, so the two cannot drift.
        # Its model list follows the cluster's deployments on every reconcile.
        await provisioner.provision_environment(
            environment_id=environment.id,
            environment_name=environment.name,
            models=await cluster_models(session, environment.id),
        )
    except Exception:  # noqa: BLE001 - monitoring never fails a reconcile
        log.exception(
            "Could not register Prometheus targets for environment %s", environment.id
        )
