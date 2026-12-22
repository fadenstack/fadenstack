from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from faden_gateway.db.dao.gateway_dao import GatewayDAO, RoutedInstance
from faden_gateway.db.models.gateway import LLMModelAlias
from faden_gateway.db.storable import storable
from faden_gateway.services.gateway.errors import GatewayError
from faden_gateway.services.gateway.lease import ClientWait, LeaseManager

if TYPE_CHECKING:
    from faden_gateway.services.cache.protocol import CacheBackend


@dataclass(slots=True, frozen=True, weakref_slot=True)
class RoutingDecision:
    """Chosen route target with acquired lease.

    It holds the lease: while anything refers to it, its slot is renewed (``lease.py``).
    """

    candidate: RoutedInstance
    request_id: str
    #: The slot's id in its instance's set: the gateway's own, never the client's ``x-request-id``. Requests
    #: that share one would count as one slot, and the first to end would free it for all (ASVS 5.0 V2.4.1).
    lease_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    #: Since when the request has waited on its client to take what it streams (``lease.ClientWait``).
    client_wait: ClientWait = field(default_factory=ClientWait, compare=False, repr=False)


class RouterService:
    """Resolve and lease a concrete provider instance."""

    def __init__(
        self,
        *,
        dao: GatewayDAO,
        cache: CacheBackend,
        lease_manager: LeaseManager,
        capacity_wait_sec: float = 0.0,
    ) -> None:
        self.dao = dao
        self.cache = cache
        self.lease_manager = lease_manager
        #: How long a request waits for a free slot before it is refused.
        self.capacity_wait_sec = capacity_wait_sec

    async def resolve_alias(
        self, *, alias: str, tenant_id: str,
    ) -> list[RoutedInstance]:
        """Fetch route candidates; 503 when the alias is there but its servers are down, else 404.

        The 503 was a 404 "not available for this tenant" too, which reads as a question of access when
        the tenant may use the model and its only provider is unreachable (the release VM, 2026-10-31).
        """
        # A name no model can have (too long, U+0000, half a character) is not looked up: the lookup itself
        # can fail on it.
        name = storable(alias, LLMModelAlias.alias.type.length)
        possible, alias = name == alias, name
        candidates = await self.dao.resolve_candidates(alias=alias, tenant_id=tenant_id) if possible else []
        if possible and not candidates and await self.dao.alias_unreachable(alias=alias, tenant_id=tenant_id):
            raise GatewayError(
                status_code=503,
                message=(
                    f"The model '{alias}' is not reachable right now: none of its servers answers. "
                    "Try again in a moment; an administrator sees which under Models."
                ),
                error_type="server_error",
                code="model_unreachable",
                param="model",
                headers={"Retry-After": "30"},
            )
        if not candidates:
            raise GatewayError(
                status_code=404,
                message=f"Model alias '{alias}' is not available for this tenant.",
                code="model_not_found",
                param="model",
            )
        return candidates

    async def pick_and_lease(
        self,
        *,
        candidates: list[RoutedInstance],
        request_id: str,
    ) -> RoutingDecision:
        """
        Pick least-loaded candidate and acquire lease.

        Falls back across candidates until one can acquire capacity. When
        every one is full, waits for a slot -- up to ``capacity_wait_sec`` --
        rather than refusing at once: a burst of requests is the normal case
        for a model behind a gateway, and each one finishes in moments. A
        request is refused only after that wait.
        """
        deadline = time.monotonic() + max(self.capacity_wait_sec, 0.0)
        delay = 0.05
        while True:
            decision = await self._try_candidates(candidates, request_id)
            if decision is not None:
                return decision
            if time.monotonic() >= deadline:
                raise GatewayError(
                    status_code=503,
                    message="No provider instance has free capacity for the requested model.",
                    error_type="server_error",
                    code="no_capacity",
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 0.5)

    async def lease_again(self, decision: RoutingDecision) -> bool:
        """Take *decision*'s slot again after it was released, if its instance has room now."""
        return await self.lease_manager.try_acquire(
            instance_id=decision.candidate.instance_id,
            request_id=decision.lease_id,
            max_concurrency=decision.candidate.max_concurrency,
            holder=decision,
        )

    async def _try_candidates(
        self, candidates: list[RoutedInstance], request_id: str,
    ) -> RoutingDecision | None:
        active_counts = await self._active_counts(candidates)
        ordered = sorted(
            candidates,
            key=lambda c: (
                active_counts.get(str(c.instance_id), 0) / max(c.max_concurrency, 1),
                -c.weight,
                str(c.instance_id),
            ),
        )
        for candidate in ordered:
            decision = RoutingDecision(candidate=candidate, request_id=request_id)
            acquired = await self.lease_manager.try_acquire(
                instance_id=candidate.instance_id,
                request_id=decision.lease_id,
                max_concurrency=candidate.max_concurrency,
                holder=decision,
            )
            if acquired:
                return decision
        return None

    async def release(self, decision: RoutingDecision) -> None:
        """Release lease associated with routing decision."""
        await self.lease_manager.release(
            instance_id=decision.candidate.instance_id,
            request_id=decision.lease_id,
        )

    async def _active_counts(self, candidates: list[RoutedInstance]) -> dict[str, int]:
        return {
            str(c.instance_id): await self.lease_manager.in_flight(c.instance_id)
            for c in candidates
        }
