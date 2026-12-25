"""The group a user's LLM usage is attributed to.

The backend stores it on the user (``user.usage_group_id``); the gateway stamps
it on every request-log row so usage can be reported per team without joining
across databases. Resolving it must cost the request nothing: answers are
cached in-process for a few minutes, a miss is one indexed query on the
backend database over a small connection pool, concurrent misses for one user
share a single query, and any failure resolves to ``None`` (unattributed)
rather than failing the request.

The same cache answers which groups a user is in, for the skills a chat may
use: a skill shared with a group reaches its members (``memberships``).

With the team comes its path, as it is at the time of use: its ancestors from
the root down to the team itself. Usage is booked on it (the request log, the
rollups), so a report shows usage as it was booked after a reorganisation, as
Google Cloud's billing export records project ancestry at the time of usage.
Teams form a tree once the backend has ``groups.parent_id``; until then a
team's path is the team alone. Whether it has is asked again every few
minutes until it has: the backend may be upgraded while the gateway runs.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

import asyncpg

from faden_gateway.services.gateway import access_epoch

logger = logging.getLogger(__name__)

V = TypeVar("V")

Fetch = Callable[[str], Awaitable[Any]]
Close = Callable[[], Awaitable[None]]

_SQL = 'SELECT usage_group_id::text FROM "user" WHERE id = $1::uuid'
_MEMBERSHIPS_SQL = "SELECT group_id::text FROM user_groups WHERE user_id = $1::uuid ORDER BY 1"
#: Whether teams form a tree yet (the backend adds ``groups.parent_id``).
_TREE_SQL = (
    "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'groups' AND column_name = 'parent_id')"
)
#: How long "teams form no tree yet" is believed before it is asked again; "they do" is kept for good.
TREE_RECHECK_SEC = 300.0
#: The most levels a team's path holds, the team itself included.
PATH_LEVELS = 6
#: A team's path, root first: up its parents, at most ``PATH_LEVELS`` levels, stopping at a cycle (a team
#: met twice). A team that is gone has no row: its path is the team alone. $2: ``PATH_LEVELS``.
_PATH_SQL = """
WITH RECURSIVE up(id, parent_id, depth, path) AS (
    SELECT g.id, g.parent_id, 1, ARRAY[g.id] FROM groups g WHERE g.id = $1::uuid
    UNION ALL
    SELECT p.id, p.parent_id, up.depth + 1, ARRAY[p.id] || up.path
    FROM up JOIN groups p ON p.id = up.parent_id
    WHERE up.depth < $2::int AND p.id <> ALL(up.path)
)
SELECT path::text[] FROM up ORDER BY depth DESC LIMIT 1
"""


@dataclass(frozen=True, slots=True)
class UsageTeam:
    """The team a person's usage is booked on, and its path from the root down to it."""

    group_id: str
    path: tuple[str, ...]


def usage_team(value: Any) -> UsageTeam | None:
    """*value* as a ``UsageTeam``: a resolver may also answer with the team's id alone."""
    if isinstance(value, UsageTeam):
        return value
    if isinstance(value, str) and value:
        return UsageTeam(group_id=value, path=(value,))
    return None


class GroupsUnavailableError(RuntimeError):
    """The lookup failed: nothing is known about the user's groups, which is not the same as "none"."""


async def policy_groups(resolver: Any, user_id: str) -> tuple[tuple[str, ...], bool]:
    """The person's groups for a rule that follows them, and whether they could not be read.

    ``((), True)`` when the lookup failed, which is not "in no group": the caller narrows, never widens
    (ASVS 5.0 V16.5.3). ``((), False)`` without a resolver, as before.
    """
    if resolver is None:
        return (), False
    try:
        return tuple(await resolver.resolve_for_policy(user_id) or ()), False
    except GroupsUnavailableError:
        logger.warning("Groups unreadable for a policy read; it narrows")
        return (), True


class UsageGroupResolver(Generic[V]):
    """``user_id -> value`` with a TTL cache in front of ``fetch``.

    The value is the usage group id, or (``memberships``) the user's groups.

    A failed lookup is kept apart from an empty answer. :meth:`resolve` turns it into ``None``, which is
    right for attributing usage (unattributed rather than a failed request). :meth:`resolve_for_policy`
    raises :class:`GroupsUnavailableError` instead: a rule that follows a group must not read a failure as
    "in no group", or a failed read would lift the rule (ASVS 5.0 V16.5.3: no fail-open).

    With *keep_last_known* (the usage team), a failed lookup answers with the person's last answer
    instead, if this worker has one: the team's budgets keep applying while the backend database is away.
    :meth:`resolve_known` also says when there is none. Never for group memberships: a person taken out
    of a group would keep what was shared with it.
    """

    def __init__(
        self,
        fetch: Fetch,
        *,
        ttl_sec: float = 300.0,
        error_ttl_sec: float = 15.0,
        max_entries: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
        close: Close | None = None,
        keep_last_known: bool = False,
    ) -> None:
        self._fetch = fetch
        self._keep_last = keep_last_known
        #: ``user_id -> value`` of the last lookup that worked, oldest first, at most ``max_entries``.
        self._last: dict[str, V | None] = {}
        self._ttl = ttl_sec
        self._error_ttl = error_ttl_sec
        self._max = max_entries
        self._clock = clock
        self._close = close
        #: ``user_id -> (value, expires_at, epoch, failed)``; *failed*: the lookup failed (*value* ``None``).
        self._cache: dict[str, tuple[V | None, float, int | None, bool]] = {}
        self._inflight: dict[tuple[str, int | None], asyncio.Future[tuple[V | None, bool]]] = {}

    async def resolve(self, user_id: str) -> V | None:
        """The user's value, or ``None`` when unattributed, unknown or failed.

        A team joined or left is seen at the next request: an answer read before the count of changes to
        access last moved is read again (``access_epoch``).
        """
        value, _ = await self.resolve_known(user_id)
        return value

    async def resolve_known(self, user_id: str) -> tuple[V | None, bool]:
        """As :meth:`resolve`, and whether the value is unknown: the lookup failed and none was kept.

        With *keep_last_known*, a failed lookup answers with the last answer that worked, which is then
        known. The last answer is kept across ``access_epoch``: a team changed while the lookup fails is seen
        once it works again.
        """
        value, failed = await self._lookup(user_id)
        if not failed:
            return value, False
        if self._keep_last and user_id in self._last:
            return self._last[user_id], False
        return None, True

    async def resolve_for_policy(self, user_id: str) -> V | None:
        """As :meth:`resolve`, but a failed lookup raises :class:`GroupsUnavailableError`.

        A failure is remembered for ``error_ttl_sec`` as a failure, never as an empty answer, so every
        policy read in that time is told "unknown" too, without a query each.
        """
        value, failed = await self._lookup(user_id)
        if failed:
            raise GroupsUnavailableError("the user's groups could not be read")
        return value

    async def _lookup(self, user_id: str) -> tuple[V | None, bool]:
        """The user's value and whether the lookup failed; cached, one query for concurrent misses."""
        now = self._clock()
        hit = self._cache.get(user_id)
        if hit is not None and hit[1] > now and access_epoch.usable(hit[2]):
            return hit[0], hit[3]

        epoch = access_epoch.current()
        pending = self._inflight.get((user_id, epoch))
        if pending is not None:
            # Shielded: a request cancelled while it waits must not cancel the lookup the others wait on.
            return await asyncio.shield(pending)

        fut: asyncio.Future[tuple[V | None, bool]] = asyncio.get_running_loop().create_future()
        self._inflight[(user_id, epoch)] = fut
        try:
            try:
                value = await self._fetch(user_id)
                ttl, failed = self._ttl, False
            except Exception as exc:  # attribution never fails the request
                logger.warning("Usage group lookup failed for user %s: %s", user_id, exc)
                value, ttl, failed = None, self._error_ttl, True
            self._remember(user_id, value, now + ttl, epoch, failed=failed)
            fut.set_result((value, failed))
            return value, failed
        finally:
            self._inflight.pop((user_id, epoch), None)
            if not fut.done():
                # The request that asked was cancelled during the query: the others waiting on it hear a
                # failure (nothing is remembered), not nothing at all.
                fut.set_result((None, True))

    def invalidate(self, user_id: str | None = None) -> None:
        """Forget one user, or everyone, the last known answer included."""
        if user_id is None:
            self._cache.clear()
            self._last.clear()
        else:
            self._cache.pop(user_id, None)
            self._last.pop(user_id, None)

    async def close(self) -> None:
        if self._close is not None:
            await self._close()

    def _remember(
        self, user_id: str, value: V | None, expires_at: float, epoch: int | None, *, failed: bool = False,
    ) -> None:
        kept = self._cache.get(user_id)
        if kept is not None and epoch is not None and kept[2] is not None and kept[2] > epoch:
            return  # a newer read is kept already
        if len(self._cache) >= self._max and user_id not in self._cache:
            now = self._clock()
            for key in [k for k, (_, exp, _, _) in self._cache.items() if exp <= now]:
                del self._cache[key]
            if len(self._cache) >= self._max:
                # Still full: drop the entry that expires soonest.
                del self._cache[min(self._cache, key=lambda k: self._cache[k][1])]
        self._cache[user_id] = (value, expires_at, epoch, failed)
        if self._keep_last and not failed:
            self._last.pop(user_id, None)
            self._last[user_id] = value
            if len(self._last) > self._max:
                del self._last[next(iter(self._last))]


class BackendUserGroups:
    """``fetch`` over a small asyncpg pool on the backend database."""

    def __init__(
        self,
        dsn: str,
        *,
        max_size: int = 2,
        timeout_sec: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._dsn = dsn
        self._max_size = max_size
        self._timeout = timeout_sec
        self._clock = clock
        self._pool: asyncpg.Pool | None = None
        self._lock = asyncio.Lock()
        #: Whether ``groups.parent_id`` exists: once it does, for good; until then asked again after
        #: ``TREE_RECHECK_SEC`` (``_checked_at``: when it was last asked).
        self._tree = False
        self._checked_at: float | None = None

    async def __call__(self, user_id: str) -> UsageTeam | None:
        """The user's usage team and its path; ``None`` without one."""
        pool = await self._get_pool()
        group_id = await pool.fetchval(_SQL, user_id, timeout=self._timeout)
        if not group_id:
            return None
        path = None
        if await self._has_tree(pool):
            path = await pool.fetchval(_PATH_SQL, group_id, PATH_LEVELS, timeout=self._timeout)
        return UsageTeam(group_id=group_id, path=tuple(path) if path else (group_id,))

    async def _has_tree(self, pool: asyncpg.Pool) -> bool:
        """Whether teams form a tree: a yes is kept, a no believed for ``TREE_RECHECK_SEC``."""
        if self._tree:
            return True
        now = self._clock()
        if self._checked_at is not None and now - self._checked_at < TREE_RECHECK_SEC:
            return False
        self._tree = bool(await pool.fetchval(_TREE_SQL, timeout=self._timeout))
        self._checked_at = now
        return self._tree

    async def memberships(self, user_id: str) -> tuple[str, ...]:
        """The ids of the groups *user_id* is in."""
        pool = await self._get_pool()
        rows = await pool.fetch(_MEMBERSHIPS_SQL, user_id, timeout=self._timeout)
        return tuple(row[0] for row in rows)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def _get_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            async with self._lock:
                if self._pool is None:
                    self._pool = await asyncpg.create_pool(
                        self._dsn,
                        min_size=0,
                        max_size=self._max_size,
                        timeout=self._timeout,
                    )
        return self._pool


def build_user_resolvers(
    settings: object,
) -> tuple[UsageGroupResolver[UsageTeam] | None, UsageGroupResolver[tuple[str, ...]] | None]:
    """``(usage team, group memberships)`` resolvers over the backend database.

    Both ``None`` when no backend database is configured. They share one small
    pool; closing the first closes it.
    """
    backend_db = getattr(settings, "backend_db_base", "")
    if not backend_db:
        return None, None
    dsn = (
        f"postgresql://{settings.db_user}:{settings.db_pass}"  # type: ignore[attr-defined]
        f"@{settings.db_host}:{settings.db_port}/{backend_db}"  # type: ignore[attr-defined]
    )
    fetch = BackendUserGroups(dsn)
    # A team's budgets keep applying while the backend database is away (the person's last known team).
    usage: UsageGroupResolver[UsageTeam] = UsageGroupResolver(fetch, close=fetch.close, keep_last_known=True)
    # A minute, not five: being taken out of a group takes away the skills
    # shared with it, and that should not wait long.
    groups: UsageGroupResolver[tuple[str, ...]] = UsageGroupResolver(
        fetch.memberships,
        ttl_sec=60.0,
    )
    return usage, groups
