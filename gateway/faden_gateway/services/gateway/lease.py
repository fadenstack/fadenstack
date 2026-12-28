from __future__ import annotations

import asyncio
import hashlib
import itertools
import logging
import time
import uuid
import weakref
from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from faden_gateway.services.cache.protocol import CacheBackend

log = logging.getLogger(__name__)

# Each instance's requests in flight are a sorted set of slot ids, scored
# by when their slot was last renewed. A slot is free again when its request
# releases it, or when nobody renewed it for the lease's time -- whichever
# comes first.
#
# It used to be a plain counter, decremented on release only while the
# request's lease key still existed. A request that outlived its lease (any
# chat that hung past 90 s, as they did while a cluster's head was down)
# therefore never gave its slot back: on the dev gateway the chat model had
# leaked 8 of its 16 slots, and 22 of 30 simultaneous requests were refused
# with "no free capacity" while nothing at all was running.
#
# The score was then the request's start, so a request that ran longer than
# the lease stopped counting while it still ran: a whole answer of 30 minutes
# held its slot for 90 s, and the model took more requests than its
# max_concurrency. Every worker now renews the slots it holds (renew_loop).
# A slot runs out only when its worker stopped renewing it: the worker died,
# or nothing that could release the slot is left (see _HELD).
_ACQUIRE_LUA = """
local key = KEYS[1]
local request_id = ARGV[1]
local max_concurrency = tonumber(ARGV[2])
local ttl_sec = tonumber(ARGV[3])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - ttl_sec)
if redis.call('ZCARD', key) >= max_concurrency then
  return 0
end
redis.call('ZADD', key, now, request_id)
redis.call('EXPIRE', key, math.ceil(ttl_sec) * 2)
return 1
"""

_RELEASE_LUA = """
return redis.call('ZREM', KEYS[1], ARGV[1])
"""

# Renews the slots one worker holds on one instance, dropping the expired ones
# first as the other scripts do. A slot that is gone (released, expired, or
# Redis lost it) is not added back; its request id is answered, one a line.
_RENEW_LUA = """
local key = KEYS[1]
local ttl_sec = tonumber(ARGV[1])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - ttl_sec)
local lost = {}
for i = 2, #ARGV do
  if redis.call('ZADD', key, 'XX', 'CH', now, ARGV[i]) == 0 and not redis.call('ZSCORE', key, ARGV[i]) then
    table.insert(lost, ARGV[i])
  end
end
if redis.call('EXISTS', key) == 1 then
  redis.call('EXPIRE', key, math.ceil(ttl_sec) * 2)
end
return table.concat(lost, '\\n')
"""

class ClientWait:
    """Since when a slot's request has waited on its client to take what it sent (``time.monotonic()``).

    ``None`` while it is not waiting. A stream whose client takes nothing, or a byte now and then, held its
    slot long after the model was done; once it has waited longer than a renewal period, its slot is not
    renewed and runs out within the lease (ASVS 5.0 V2.4.1). A client that takes the answer again before
    then keeps the slot.
    """

    __slots__ = ("since",)

    def __init__(self) -> None:
        self.since: float | None = None


def _waiting_on_client(holder: object, now: float, longer_than: float) -> bool:
    """Whether *holder*'s request has waited on its client for longer than *longer_than* seconds."""
    since = getattr(getattr(holder, "client_wait", None), "since", None)
    return since is not None and now - since > longer_than


#: The slots this process holds: (instance key, request id) -> what holds it, weakly. A holder that nothing
#: refers to any more can never release its slot -- a stream that never started, say -- so its slot is no
#: longer renewed and runs out by itself, as every slot did before slots were renewed.
_HELD: dict[tuple[str, str], weakref.ref[object]] = {}
#: Each hold's number. A renewal answers for the holds it saw: a slot released and taken again under the same
#: id while the renewal ran (a slot taken back after an approval) is a new hold, not a lost one.
_HOLDS: dict[tuple[str, str], int] = {}
_NEXT_HOLD = itertools.count(1)


def _hold(key: str, request_id: str, holder: object) -> None:
    _HELD[(key, request_id)] = weakref.ref(holder)
    _HOLDS[(key, request_id)] = next(_NEXT_HOLD)


def _forget(key: str, request_id: str) -> None:
    _HELD.pop((key, request_id), None)
    _HOLDS.pop((key, request_id), None)

_COUNT_LUA = """
local ttl_sec = tonumber(ARGV[1])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - ttl_sec)
return redis.call('ZCARD', KEYS[1])
"""

# A model's waiting requests take its free slots in turn, per copy: ``llm:slotq:<instance>`` holds them in
# turn order, ``llm:slotq:<instance>:seen`` when each last asked. A request takes a free slot only when fewer
# requests wait ahead of it than slots are free, so a newcomer does not overtake those waiting. A request's
# round is how many of the same person's requests are waiting ahead of it, on any model (its rank in the
# person's set, ``WaitingPeople``), asked again on every turn: each person's oldest waiting request is in
# round 0, their next in round 1, and so on. Every round 0 comes before any round 1, and within a round the
# earlier comes first. When a request's round drops, it goes to the end of its new round. So people take
# turns: a person who sends many requests at once gets one slot per turn, as does one who sends them one
# after another, as an agent does. A waiter that stopped asking (its worker went away) leaves the queue
# after ``stale_sec``.
#
# KEYS: per candidate, in the order to try them, its slots, its queue and its seen set; then, optionally,
# the person's waiting set. ARGV: the lease member (one per request, made by the gateway), the lease TTL,
# stale_sec, the request's round (empty: it only tries, without queueing; used without a person's set), the
# number of candidates, then each one's slots. Returns the candidate taken (1-based), or 0.
_TURN_LUA = """
local rid = ARGV[1]
local ttl = tonumber(ARGV[2])
local stale = tonumber(ARGV[3])
local round = ARGV[4]
local n = tonumber(ARGV[5])
local person = KEYS[3 * n + 1]
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local ROUND = 10000000000
local r = nil
if round ~= '' then
  r = tonumber(round)
  if person then
    r = redis.call('ZRANK', person, rid) or r
  end
end
local best = nil
for c = 0, n - 1 do
  local slots, queue, seen = KEYS[3 * c + 1], KEYS[3 * c + 2], KEYS[3 * c + 3]
  for _, gone in ipairs(redis.call('ZRANGEBYSCORE', seen, '-inf', now - stale)) do
    redis.call('ZREM', queue, gone)
    redis.call('ZREM', seen, gone)
  end
  if r then
    local had = redis.call('ZSCORE', queue, rid)
    if not had or math.floor(tonumber(had) / ROUND) > r then
      redis.call('ZADD', queue, r * ROUND + now, rid)
    end
    redis.call('ZADD', seen, now, rid)
    redis.call('EXPIRE', queue, math.ceil(stale) * 4)
    redis.call('EXPIRE', seen, math.ceil(stale) * 4)
  end
  redis.call('ZREMRANGEBYSCORE', slots, '-inf', now - ttl)
  local ahead = redis.call('ZRANK', queue, rid)
  if not ahead then
    ahead = redis.call('ZCARD', queue)
  end
  if best == nil and redis.call('ZCARD', slots) + ahead < tonumber(ARGV[6 + c]) then
    best = c
  end
end
if best == nil then
  return '0'
end
redis.call('ZADD', KEYS[3 * best + 1], now, rid)
redis.call('EXPIRE', KEYS[3 * best + 1], math.ceil(ttl) * 2)
for c = 0, n - 1 do
  redis.call('ZREM', KEYS[3 * c + 2], rid)
  redis.call('ZREM', KEYS[3 * c + 3], rid)
end
return tostring(best + 1)
"""

#: ARGV[1] leaves every set in KEYS.
_LEAVE_LUA = """
for i = 1, #KEYS do
  redis.call('ZREM', KEYS[i], ARGV[1])
end
return 1
"""

#: KEYS[1]: a person's waiting requests. ARGV: the request id, the TTL, the most that may wait (0: no limit).
#: Returns how many waited before it, or -1 when as many as allowed wait already: it does not join then.
_JOIN_LUA = """
local ttl = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - ttl)
local before = redis.call('ZCARD', KEYS[1])
if limit > 0 and before >= limit then
  return '-1'
end
redis.call('ZADD', KEYS[1], now, ARGV[1])
redis.call('EXPIRE', KEYS[1], math.ceil(ttl) * 2)
return tostring(before)
"""

#: A waiter asks again at least this often (``RouterService.pick_and_lease``); one silent for longer than
#: ``STALE_SEC`` has gone and leaves the queue.
STALE_SEC = 5.0


class LeaseManager:
    """Distributed lease manager for per-instance concurrency caps."""

    def __init__(self, cache: CacheBackend, ttl_sec: int) -> None:
        self.cache = cache
        self.ttl_sec = ttl_sec

    @staticmethod
    def active_key(instance_id: uuid.UUID | str) -> str:
        # A new name: the old counters (``llm:active:*``) are plain strings,
        # and reusing their keys as sets would fail with WRONGTYPE.
        return f"llm:inflight:{instance_id}"

    async def try_acquire(
        self,
        *,
        instance_id: uuid.UUID | str,
        request_id: str,
        max_concurrency: int,
        holder: object | None = None,
    ) -> bool:
        """Attempt to acquire a lease for an instance.

        Uses an atomic Lua script via ``CacheBackend.eval_lua``.
        With ``NoOpCache`` the lease always succeeds (fail-open).
        A lease with a *holder* is renewed (:meth:`renew`) until it is released, or until nothing refers
        to the holder any more; one without runs out after the lease's time.
        """
        key = self.active_key(instance_id)
        result = await self.cache.eval_lua(
            _ACQUIRE_LUA,
            1,
            key,
            request_id,
            str(max(max_concurrency, 1)),
            str(self.ttl_sec),
        )
        acquired = result == "1"
        if acquired and holder is not None:
            _hold(key, request_id, holder)
        return acquired

    def hold(self, instance_id: uuid.UUID | str, request_id: str, holder: object) -> None:
        """Renew *request_id*'s slot on *instance_id* (:meth:`renew`) until released or *holder* is gone."""
        _hold(self.active_key(instance_id), request_id, holder)

    async def release(self, *, instance_id: uuid.UUID | str, request_id: str) -> None:
        """Release a previously-acquired lease."""
        key = self.active_key(instance_id)
        # Before the script: a renewal running meanwhile must not take the released slot for a lost one.
        _forget(key, request_id)
        await self.cache.eval_lua(_RELEASE_LUA, 1, key, request_id)

    async def renew(self, *, stalled_after_sec: float = 15.0) -> int:
        """Renew the slots this process holds, one script per instance; how many were lost.

        A slot whose holder is gone is left to run out, and so is one whose request has waited on its
        client for longer than *stalled_after_sec* (:class:`ClientWait`). A slot that was lost (it ran out
        before this renewal, or Redis lost it) is not taken back: its request goes on uncounted, and the log
        says so.
        """
        ids_of: dict[str, list[str]] = {}
        seen: dict[tuple[str, str], int | None] = {}
        now = time.monotonic()
        for (key, request_id), ref in list(_HELD.items()):
            holder = ref()
            if holder is None:
                _forget(key, request_id)
                continue
            if not _waiting_on_client(holder, now, stalled_after_sec):
                ids_of.setdefault(key, []).append(request_id)
                seen[(key, request_id)] = _HOLDS.get((key, request_id))
        lost = 0
        for key, request_ids in ids_of.items():
            try:
                answer = await self.cache.eval_lua(_RENEW_LUA, 1, key, str(self.ttl_sec), *request_ids)
            except Exception:
                # One instance's set failing does not keep the others' slots from being renewed.
                log.warning("Renewing the model slots on %s failed; the next round tries again", key,
                            exc_info=True)
                continue
            # Released while the script ran (release forgets a slot before it frees it), or released and
            # taken again under the same id (a new hold): not lost.
            gone = [
                rid for rid in str(answer or "").split("\n")
                if rid and (key, rid) in _HELD and _HOLDS.get((key, rid)) == seen.get((key, rid))
            ]
            for request_id in gone:
                _forget(key, request_id)
            if gone:
                lost += len(gone)
                log.warning(
                    "%d requests on %s lost their model slot: it was not renewed within %d s; they go on "
                    "uncounted",
                    len(gone), key, self.ttl_sec,
                )
        return lost

    @staticmethod
    def queue_keys(instance_id: uuid.UUID | str) -> tuple[str, str]:
        """The requests waiting for *instance_id*, in turn, and when each last asked."""
        return f"llm:slotq:{instance_id}", f"llm:slotq:{instance_id}:seen"

    async def take_turn(
        self,
        *,
        candidates: Sequence[tuple[uuid.UUID | str, int]],
        request_id: str,
        round_: int | None,
        stale_sec: float = STALE_SEC,
        person_key: str | None = None,
    ) -> int | None:
        """The index of the candidate (instance id, slots) whose slot *request_id* took, if any.

        *request_id* is the lease member: unique per request, made by the gateway, never a client's id.
        With a round, the request waits in turn (``_TURN_LUA``), its round read from *person_key* (the
        person's ``WaitingPeople`` set) when given; without one it only takes a slot that nobody waits for.
        With ``NoOpCache`` the first candidate is taken (fail-open, as ``try_acquire``).
        """
        keys: list[str] = []
        args = [request_id, str(self.ttl_sec), str(stale_sec), "" if round_ is None else str(round_)]
        args.append(str(len(candidates)))
        for instance_id, slots in candidates:
            keys += [self.active_key(instance_id), *self.queue_keys(instance_id)]
            args.append(str(max(slots, 1)))
        if person_key and round_ is not None:
            keys.append(person_key)
        result = await self.cache.eval_lua(_TURN_LUA, len(keys), *keys, *args)
        try:
            taken = int(result)
        except (TypeError, ValueError):
            return None
        return taken - 1 if 0 < taken <= len(candidates) else None

    async def leave_turn(self, instance_ids: Sequence[uuid.UUID | str], request_id: str) -> None:
        """*request_id* waits no longer for any of *instance_ids*, and holds none of their slots.

        A request that stops before it learns that it took a slot (cancelled while the script's answer
        was on its way) gives the slot back here rather than at the lease's expiry.
        """
        keys = [
            key for instance_id in instance_ids
            for key in (self.active_key(instance_id), *self.queue_keys(instance_id))
        ]
        await self.cache.eval_lua(_LEAVE_LUA, len(keys), *keys, request_id)

    async def in_flight(self, instance_id: uuid.UUID | str) -> int:
        """Requests holding a slot on *instance_id* now, expired ones dropped."""
        result = await self.cache.eval_lua(_COUNT_LUA, 1, self.active_key(instance_id), str(self.ttl_sec))
        try:
            return int(result)
        except (TypeError, ValueError):
            return 0


async def renew_loop(cache: CacheBackend, *, ttl_sec: int, every_sec: float) -> None:
    """Renew this process's model slots every *every_sec* seconds, until cancelled."""
    manager = LeaseManager(cache, ttl_sec)
    while True:
        await asyncio.sleep(every_sec)
        try:
            # A round that hangs (Redis not answering) does not hold up the rounds after it.
            await asyncio.wait_for(manager.renew(stalled_after_sec=every_sec), timeout=max(every_sec, 1.0))
        except Exception:
            log.warning("Renewing the model slots in flight failed; the next round tries again",
                        exc_info=True)


def person_of(tenant_id: str, user_id: str) -> str:
    """The name a person's waiting requests go under in the cache: a digest, not their id."""
    return hashlib.sha256(f"{tenant_id}:{user_id}".encode()).hexdigest()[:32]


class WaitingPeople:
    """Each person's requests waiting for a model slot, on every model and gateway worker.

    A sorted set per person (``llm:slotwait:<person_of>``). An entry goes when its request stops waiting,
    or after ``ttl_sec`` when its worker went away first. At most ``limit`` of a person's requests wait at
    the same time (0: no limit), so that one person cannot fill a model's queue (ASVS 5.0 V2.4.1).
    """

    def __init__(self, cache: CacheBackend, *, ttl_sec: float, limit: int = 0) -> None:
        self.cache = cache
        self.ttl_sec = ttl_sec
        self.limit = limit

    @staticmethod
    def key(person: str) -> str:
        return f"llm:slotwait:{person}"

    async def join(self, person: str, request_id: str) -> int | None:
        """How many of *person*'s requests were waiting before *request_id*; ``None``: it may not wait."""
        result = await self.cache.eval_lua(
            _JOIN_LUA, 1, self.key(person), request_id, str(self.ttl_sec), str(max(self.limit, 0)),
        )
        try:
            before = int(result)
        except (TypeError, ValueError):
            return 0
        return None if before < 0 else before

    async def leave(self, person: str, request_id: str) -> None:
        """*request_id* waits no longer."""
        await self.cache.eval_lua(_LEAVE_LUA, 1, self.key(person), request_id)
