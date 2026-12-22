from __future__ import annotations

import asyncio
import logging
import time
import uuid
import weakref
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

_COUNT_LUA = """
local ttl_sec = tonumber(ARGV[1])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - ttl_sec)
return redis.call('ZCARD', KEYS[1])
"""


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
            _HELD[(key, request_id)] = weakref.ref(holder)
        return acquired

    async def release(self, *, instance_id: uuid.UUID | str, request_id: str) -> None:
        """Release a previously-acquired lease."""
        key = self.active_key(instance_id)
        # Before the script: a renewal running meanwhile must not take the released slot for a lost one.
        _HELD.pop((key, request_id), None)
        await self.cache.eval_lua(_RELEASE_LUA, 1, key, request_id)

    async def renew(self, *, stalled_after_sec: float = 15.0) -> int:
        """Renew the slots this process holds, one script per instance; how many were lost.

        A slot whose holder is gone is left to run out, and so is one whose request has waited on its
        client for longer than *stalled_after_sec* (:class:`ClientWait`). A slot that was lost (it ran out
        before this renewal, or Redis lost it) is not taken back: its request goes on uncounted, and the log
        says so.
        """
        ids_of: dict[str, list[str]] = {}
        now = time.monotonic()
        for (key, request_id), ref in list(_HELD.items()):
            holder = ref()
            if holder is None:
                del _HELD[(key, request_id)]
                continue
            if not _waiting_on_client(holder, now, stalled_after_sec):
                ids_of.setdefault(key, []).append(request_id)
        lost = 0
        for key, request_ids in ids_of.items():
            answer = await self.cache.eval_lua(_RENEW_LUA, 1, key, str(self.ttl_sec), *request_ids)
            # Released while the script ran: not lost (release forgets a slot before it frees it).
            gone = [rid for rid in str(answer or "").split("\n") if rid and (key, rid) in _HELD]
            for request_id in gone:
                del _HELD[(key, request_id)]
            if gone:
                lost += len(gone)
                log.warning(
                    "%d requests on %s lost their model slot: it was not renewed within %d s; they go on "
                    "uncounted",
                    len(gone), key, self.ttl_sec,
                )
        return lost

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
            await manager.renew(stalled_after_sec=every_sec)
        except Exception:
            log.warning("Renewing the model slots in flight failed; the next round tries again",
                        exc_info=True)
