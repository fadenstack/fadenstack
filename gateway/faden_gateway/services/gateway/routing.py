from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from faden_gateway.db.dao.gateway_dao import GatewayDAO, RoutedInstance
from faden_gateway.db.models.gateway import LLMModelAlias
from faden_gateway.db.storable import storable
from faden_gateway.services.gateway.errors import GatewayError
from faden_gateway.services.gateway.lease import ClientWait, LeaseManager, WaitingPeople

if TYPE_CHECKING:
    from faden_gateway.services.cache.protocol import CacheBackend


#: How often a waiting request asks again, at the most: well within ``lease.STALE_SEC``.
_ASK_EVERY_SEC = 0.25
#: A person's waiting request is forgotten this long after its wait would have ended, if its worker went away.
_WAIT_MARGIN_SEC = 15.0
#: When a refused request may try again.
RETRY_AFTER_SEC = 5


def _too_many_waiting() -> GatewayError:
    return GatewayError(
        status_code=429,
        message="Too many of your requests are waiting for a busy model. Try again in a few seconds.",
        error_type="rate_limit_error",
        code="too_many_waiting",
        headers={"Retry-After": str(RETRY_AFTER_SEC)},
    )


def _no_capacity() -> GatewayError:
    return GatewayError(
        status_code=503,
        message="No provider instance has free capacity for the requested model.",
        error_type="server_error",
        code="no_capacity",
        headers={"Retry-After": str(RETRY_AFTER_SEC)},
    )


@dataclass(slots=True, frozen=True, weakref_slot=True)
class RoutingDecision:
    """Chosen route target with acquired lease.

    It holds the lease: while anything refers to it, its slot is renewed (``lease.py``).
    """

    candidate: RoutedInstance
    request_id: str
    #: The slot's member in the cache: made per request by the gateway, so that a client's own request id
    #: (``x-request-id``) cannot stand for several requests or for someone else's.
    lease_id: str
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
        waiting_per_person: int = 0,
    ) -> None:
        self.dao = dao
        self.cache = cache
        self.lease_manager = lease_manager
        #: How long a request waits for a free slot before it is refused.
        self.capacity_wait_sec = capacity_wait_sec
        #: Each person's waiting requests: their round, and at most *waiting_per_person* (0: any number).
        self.waiting = WaitingPeople(
            cache, ttl_sec=max(capacity_wait_sec, 0.0) + _WAIT_MARGIN_SEC, limit=waiting_per_person,
        )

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
        person: str | None = None,
    ) -> RoutingDecision:
        """
        Take a slot on the least-loaded candidate, in turn.

        A slot nobody waits for is taken at once. When there is none, the request waits in turn -- up to
        ``capacity_wait_sec`` -- rather than being refused at once: a burst of requests is the normal case
        for a model behind a gateway, and each one finishes in moments. Each person's oldest waiting request
        goes before anyone's next one (*person*, ``lease.person_of``), so the steps of an agent, sent one
        after another, and someone's burst take turns (``lease._TURN_LUA``). The request is refused only
        after the wait, or at once when as many of the person's requests wait already as allowed: 429.

        The slot, the queues and the person's set know the request by a lease id made here, not by
        *request_id*, which a client may choose (``x-request-id``).
        """
        return await self._wait_in_turn(candidates, request_id, uuid.uuid4().hex, person)

    async def _wait_in_turn(
        self,
        candidates: list[RoutedInstance],
        request_id: str,
        lease_id: str,
        person: str | None,
        *,
        again: RoutingDecision | None = None,
    ) -> RoutingDecision:
        """Take a slot for *lease_id* as ``pick_and_lease`` says; *again*: the decision whose slot it was.

        A request taking its own slot back (*again*) is not refused when as many of the person's requests
        wait as allowed: it waits behind them, as it already holds its place in the model's work.
        """
        deadline = time.monotonic() + max(self.capacity_wait_sec, 0.0)
        taken = asked_to_wait = False
        try:
            decision = await self._take(candidates, request_id, lease_id, round_=None, again=again)
            if decision is not None:
                taken = True
                return decision
            if self.capacity_wait_sec <= 0:
                raise _no_capacity()
            round_: int | None = 0
            person_key: str | None = None
            if person:
                asked_to_wait = True
                round_ = await self.waiting.join(person, lease_id)
                if round_ is not None:
                    person_key = WaitingPeople.key(person)
                elif again is None:
                    raise _too_many_waiting()
                else:
                    round_ = max(self.waiting.limit, 1)
            delay = 0.05
            while True:
                decision = await self._take(
                    candidates, request_id, lease_id, round_=round_, person_key=person_key, again=again,
                )
                if decision is not None:
                    taken = True
                    return decision
                if time.monotonic() >= deadline:
                    raise _no_capacity()
                await asyncio.sleep(delay)
                delay = min(delay * 2, _ASK_EVERY_SEC)
        finally:
            if not taken or asked_to_wait:
                await self._after_wait(
                    candidates, lease_id, person if asked_to_wait else None,
                    taken=decision if taken else None,
                )

    async def _after_wait(
        self, candidates: list[RoutedInstance], lease_id: str, person: str | None, *,
        taken: RoutingDecision | None,
    ) -> None:
        """Leave the queues, the slots not *taken* and the person's set after a wait."""
        try:
            # Shielded: a second cancel while it runs does not leave a slot or a place behind.
            await asyncio.shield(self._stop_waiting(candidates, lease_id, person, taken=taken is not None))
        except BaseException:
            if taken is not None:
                # Stopped, or Redis failed, while leaving the person's set after taking a slot: the caller
                # never gets the decision, so the slot goes back now, not at the lease's end.
                with contextlib.suppress(Exception):
                    await asyncio.shield(self.release(taken))
            raise

    async def lease_again(self, decision: RoutingDecision, *, person: str | None = None) -> bool:
        """Take *decision*'s slot back on its instance after it was set aside, waiting in turn.

        The same lease id and the same wait as a new request (``_wait_in_turn``), so taking it back never
        goes before requests that wait for the model. False when none came free within ``capacity_wait_sec``.
        """
        try:
            await self._wait_in_turn(
                [decision.candidate], decision.request_id, decision.lease_id, person, again=decision,
            )
        except GatewayError as exc:
            if exc.code == "no_capacity":
                return False
            raise
        return True

    async def _stop_waiting(
        self, candidates: list[RoutedInstance], lease_id: str, person: str | None, *, taken: bool,
    ) -> None:
        """Leave the queues and the slots not taken, then the person's set (also when the first fails)."""
        try:
            if not taken:
                await self.lease_manager.leave_turn([c.instance_id for c in candidates], lease_id)
        finally:
            if person:
                await self.waiting.leave(person, lease_id)

    async def _take(
        self,
        candidates: list[RoutedInstance],
        request_id: str,
        lease_id: str,
        *,
        round_: int | None,
        person_key: str | None = None,
        again: RoutingDecision | None = None,
    ) -> RoutingDecision | None:
        """A slot on the least-loaded candidate that has one for this request (``LeaseManager.take_turn``)."""
        active_counts = await self._active_counts(candidates)
        ordered = sorted(
            candidates,
            key=lambda c: (
                active_counts.get(str(c.instance_id), 0) / max(c.max_concurrency, 1),
                -c.weight,
                str(c.instance_id),
            ),
        )
        taken = await self.lease_manager.take_turn(
            candidates=[(c.instance_id, c.max_concurrency) for c in ordered],
            request_id=lease_id,
            round_=round_,
            person_key=person_key,
        )
        if taken is None:
            return None
        decision = again or RoutingDecision(
            candidate=ordered[taken], request_id=request_id, lease_id=lease_id,
        )
        # Before any await: the slot is renewed from here until it is released (``LeaseManager.renew``).
        self.lease_manager.hold(decision.candidate.instance_id, lease_id, decision)
        return decision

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
