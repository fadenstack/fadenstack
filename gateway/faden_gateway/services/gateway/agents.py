"""Agents, as the gateway sees them: who may use one, and what it applies.

The backend owns agents -- versions, grants, maintainers -- and issues the
tokens. The gateway reads them from the backend database, as it reads a
user's groups (``usage_group.py``): one query per agent, cached in-process for
a minute, concurrent misses for one agent sharing the query. A request pays
for the lookup only when the cache is cold.

Unlike the usage-group lookup, a failed read fails the request (503): an
agent that cannot be looked up cannot be allowed.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

import asyncpg

from faden_gateway.services.extensions import ExtensionRegistry
from faden_gateway.services.extensions import registry as default_registry
from faden_gateway.services.gateway import access_epoch, tool_classes

logger = logging.getLogger(__name__)

K = TypeVar("K")
V = TypeVar("V")

#: The agent with the version it serves: the published one, or -- while it
#: has none -- the newest draft, which only its maintainers may use.
_AGENT_SQL = """
SELECT a.id::text AS id, a.tenant_id, a.slug, a.name, a.status::text AS status,
       (a.published_version_id IS NOT NULL) AS published, a.restricted_by,
       (a.turned_off_at IS NULL) AS enabled,
       v.version, v.instructions, v.model_alias, v.knowledge, v.server_tools,
       v.host_tool_contract, v.local_mcp_mode::text AS local_mcp_mode,
       v.local_mcp_plain_http::text AS local_mcp_plain_http,
       v.local_skills_mode::text AS local_skills_mode, v.ui, v.pii, v.approvals, v.extensions,
       ARRAY(SELECT m.user_id::text FROM agent_members m
             WHERE m.agent_id = a.id AND m.role = 'maintainer') AS maintainers,
       ARRAY(SELECT g.principal_id::text FROM agent_grants g
             WHERE g.agent_id = a.id AND g.principal_type = 'user') AS grant_users,
       ARRAY(SELECT g.principal_id::text FROM agent_grants g
             WHERE g.agent_id = a.id AND g.principal_type = 'group') AS grant_groups
FROM agents a
LEFT JOIN LATERAL (
    SELECT * FROM agent_versions v
    WHERE v.id = a.published_version_id
       OR (a.published_version_id IS NULL AND v.agent_id = a.id)
    ORDER BY v.version DESC
    LIMIT 1
) v ON true
WHERE a.tenant_id = $1 AND (a.slug = $2 OR a.id::text = $2)
"""

#: The user's flags, and the ``chat.*`` permissions their roles give, their groups' roles included.
_USER_SQL = """
SELECT u.is_active, u.is_superuser,
       extract(epoch FROM u.sessions_valid_after)::float8 AS sessions_valid_after,
       ARRAY(SELECT DISTINCT p.resource || ':' || p.action
             FROM permissions p
             JOIN role_permissions rp ON rp.permission_id = p.id
             WHERE p.resource LIKE 'chat.%'
               AND rp.role_id IN (SELECT ur.role_id FROM user_roles ur WHERE ur.user_id = u.id
                                  UNION
                                  SELECT gr.role_id FROM group_roles gr
                                  JOIN user_groups ug ON ug.group_id = gr.group_id
                                  WHERE ug.user_id = u.id)) AS chat_permissions,
       (SELECT up.preferences->>'language' FROM user_preference up WHERE up.user_id = u.id) AS language
FROM "user" u
WHERE u.id = $1::uuid
"""

#: The user's language as it is now (the user cache may hold another worker's older read).
_LANGUAGE_SQL = "SELECT preferences->>'language' AS language FROM user_preference WHERE user_id = $1::uuid"

#: The user's language in their preferences (the console's too): set, or removed for ``None``. Only this key
#: is touched; the row is made when the user has none yet.
_SAVE_LANGUAGE_SQL = """
INSERT INTO user_preference (id, user_id, preferences, created_at, updated_at)
VALUES (gen_random_uuid(), $1::uuid,
        CASE WHEN $2::text IS NULL THEN '{}'::jsonb ELSE jsonb_build_object('language', $2::text) END,
        now(), now())
ON CONFLICT (user_id) DO UPDATE
SET preferences = CASE WHEN $2::text IS NULL THEN user_preference.preferences - 'language'
                       ELSE user_preference.preferences || jsonb_build_object('language', $2::text) END,
    updated_at = now()
"""

#: A query, not a secret; S105 only sees "TOKEN" in the name.
_API_TOKEN_SQL = (
    "SELECT user_id::text AS user_id, revoked_at IS NOT NULL AS revoked, "  # noqa: S105
    "coalesce(expires_at <= now(), false) AS expired, tenant_id "
    "FROM api_tokens WHERE id = $1::uuid"
)


#: A console sign-in a logout ended (the backend's ``revoked_sign_ins``).
_SIGN_IN_REVOKED_SQL = "SELECT 1 FROM revoked_sign_ins WHERE jti = $1"

#: An app's sign-in on one device, by its id (``did`` in its access tokens): the first row of its family,
#: whose ``revoked_at`` every ending of the sign-in sets (the backend's ``AgentsDAO.revoke_family``).
_DEVICE_SIGN_IN_SQL = (
    "SELECT user_id::text AS user_id, agent_id::text AS agent_id, revoked_at IS NOT NULL AS revoked "
    "FROM agent_refresh_tokens WHERE id = $1::uuid"
)

#: Keeps one use of an API token: ``(token_id, user_id, address, client, route)``.
RecordTokenUse = Callable[[str, str, str | None, str | None, str | None], Awaitable[None]]

#: One use of an API token (the backend's ``api_token_uses``).
_TOKEN_USE_SQL = (
    "INSERT INTO api_token_uses (token_id, user_id, at, address, client, route) "  # noqa: S105
    "VALUES ($1::uuid, $2::uuid, now(), $3, $4, $5)"
)


def _json(value: Any, default: Any) -> Any:
    """A JSONB value as asyncpg returns it (text), decoded."""
    if value is None:
        return default
    if isinstance(value, str):
        return json.loads(value)
    return value


def _tri_state(settings: Any, key: str) -> bool | None:
    """``settings[key]`` when it is a boolean; anything else is unset (``None``)."""
    value = settings.get(key) if isinstance(settings, dict) else None
    return value if isinstance(value, bool) else None


def _strings(value: Any) -> tuple[str, ...] | None:
    """A stored list of names; anything but a list is unset (``None``)."""
    return tuple(str(v) for v in value) if isinstance(value, list) else None


def _minutes(value: Any) -> int | None:
    """A stored number of minutes when it is a positive whole number; else unset."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


@dataclass(frozen=True)
class AgentProfile:
    """An agent and the version it serves."""

    id: str
    tenant_id: str
    slug: str
    name: str
    status: str
    published: bool
    version: int | None
    instructions: str
    model_alias: str | None
    knowledge: tuple[str, ...]
    server_tools: tuple[str, ...] | None
    host_tool_contract: tuple[dict[str, Any], ...]
    local_mcp_mode: str
    ui: dict[str, Any]
    extensions: dict[str, Any]
    maintainers: frozenset[str]
    grant_users: frozenset[str]
    grant_groups: frozenset[str]
    instructions_sha256: str = ""
    #: Whether the agent's conversations may switch the PII mode (``pii.allow_mode_override``
    #: of the version); ``None`` follows the tenant's setting.
    pii_allow_mode_override: bool | None = None
    #: Restrictions an extension keeps on the agent beyond its grants (``agents.restricted_by``).
    restricted_by: tuple[str, ...] = ()
    #: The version's approval levels (``approvals``, sdk/38 §5): where its conversations start, and the most
    #: they may use. As stored; :meth:`levels` reads them.
    default_level: str = "ask"
    max_level: str = "auto"
    #: The standing approvals its card may offer (``chat``, ``time``, ``grant``, ``always``); ``None``: any.
    standing: tuple[str, ...] | None = None
    #: The longest grant in minutes; ``None``: the tenant's (``grants.DEFAULT_LONGEST_MINUTES`` until it has
    #: one).
    max_grant_minutes: int | None = None
    #: The classes a grant may cover, within ``read`` and ``write``; ``None``: both.
    grant_classes: tuple[str, ...] | None = None
    #: Whether the person's own skills may run in the client (``allow`` | ``disable``; sdk/50 R3-7). Only
    #: ``allow`` allows: a missing or unknown value reads as ``disable``. The gateway only reports it.
    local_skills_mode: str = "disable"
    #: Whether a local MCP server may be reached over plain http on the local network (``allow`` | ``deny``;
    #: sdk/51 F05). Only ``allow`` allows: a missing or unknown value reads as ``deny``, and the user's
    #: developer mode does not override it. The gateway only reports it; the SDK keeps to it.
    local_mcp_plain_http: str = "deny"
    #: Whether the agent is on: turned off (``agents.turned_off_at``, sdk/51 8.3), its apps are refused with
    #: ``agent_disabled`` (:func:`decide`), and its profile says ``enabled: false``.
    enabled: bool = True

    def levels(self) -> tuple[tool_classes.ToolMode, tool_classes.ToolMode]:
        """The level conversations start in, and the highest.

        A highest level this gateway does not know counts as read-only: it narrows, never widens. A highest
        level of Bypass holds only where the installation allows it (``tool_classes.effective``); no
        conversation starts in Bypass (sdk/38 D2), so a start stored as Bypass is Ask.
        """
        modes = tool_classes
        top = modes.parse_mode(self.max_level) or modes.ToolMode.READ_ONLY
        start = modes.parse_mode(self.default_level) or modes.ToolMode(modes.DEFAULT_MODE)
        if start is modes.ToolMode.BYPASS:
            start = modes.ToolMode(modes.DEFAULT_MODE)
        return modes.narrowest(start, top), top

    @property
    def host_tools(self) -> frozenset[str]:
        """The names of the tools the host application may declare."""
        return frozenset(str(t.get("name", "")) for t in self.host_tool_contract)

    @property
    def always_asked(self) -> frozenset[str]:
        """The tools the agent's author marked ``approval: always``: asked about every time, a floor item."""
        return frozenset(
            str(t.get("name", "")) for t in self.host_tool_contract if t.get("approval") == "always"
        )

    @classmethod
    def from_row(cls, row: Any) -> AgentProfile:
        instructions = row["instructions"] or ""
        server_tools = _json(row["server_tools"], None)
        approvals = _json(row.get("approvals"), {}) or {}
        return cls(
            id=row["id"],
            tenant_id=row["tenant_id"],
            slug=row["slug"],
            name=row["name"],
            status=row["status"],
            published=bool(row["published"]),
            version=row["version"],
            instructions=instructions,
            model_alias=row["model_alias"],
            knowledge=tuple(_json(row["knowledge"], [])),
            server_tools=tuple(server_tools) if server_tools is not None else None,
            host_tool_contract=tuple(_json(row["host_tool_contract"], [])),
            local_mcp_mode=row["local_mcp_mode"] or "disable",
            ui=_json(row["ui"], {}),
            extensions=_json(row["extensions"], {}),
            maintainers=frozenset(row["maintainers"] or ()),
            grant_users=frozenset(row["grant_users"] or ()),
            grant_groups=frozenset(row["grant_groups"] or ()),
            instructions_sha256=hashlib.sha256(instructions.encode()).hexdigest(),
            pii_allow_mode_override=_tri_state(_json(row["pii"], {}), "allow_mode_override"),
            restricted_by=tuple(row.get("restricted_by") or ()),
            default_level=str(approvals.get("default_level") or "ask"),
            max_level=str(approvals.get("max_level") or "auto"),
            standing=_strings(approvals.get("standing")),
            max_grant_minutes=_minutes(approvals.get("max_grant_minutes")),
            grant_classes=_strings(approvals.get("grant_classes")),
            # Fail closed (ASVS 5.0 V8): only ``allow`` allows.
            local_skills_mode="allow" if row.get("local_skills_mode") == "allow" else "disable",
            # Fail closed too (ASVS 5.0 V8.2.1): plain http needs the explicit ``allow``.
            local_mcp_plain_http="allow" if row.get("local_mcp_plain_http") == "allow" else "deny",
            # Fail closed: on only when the row says so.
            enabled=row.get("enabled") is True,
        )


@dataclass(frozen=True)
class UserFlags:
    """What the gateway needs to know about a user beside their token."""

    is_active: bool
    is_superuser: bool
    #: The ``chat.*`` permissions (``resource:action``) the user's roles and groups give.
    chat_permissions: frozenset[str] = frozenset()
    #: Epoch seconds: console sign-ins made before it are over (password change, suspension, a role taken
    #: away); ``None``: none were ended that way.
    sessions_valid_after: float | None = None
    #: The language the user picked for every client (a BCP 47 tag, from their preferences); ``None``: each
    #: client follows its host's.
    language: str | None = None


@dataclass(frozen=True)
class ApiTokenRecord:
    """An API token's row in the backend: whose it is, whether it was revoked or has expired, its tenant."""

    user_id: str
    revoked: bool
    #: Past the row's ``expires_at``: a token made before every token expired carries no ``exp`` claim.
    expired: bool = False
    #: The tenant the backend made the token for. The token's ``tenant_id`` claim is not taken for it.
    tenant_id: str = "default"


@dataclass(frozen=True)
class DeviceSignIn:
    """An app's sign-in on one device as the backend keeps it: whose, to which agent, whether it ended."""

    user_id: str
    agent_id: str
    #: Signed out (in the console or by the app), or ended for a refresh token used twice or access lost.
    revoked: bool


class AgentLookupError(Exception):
    """The backend database could not be read."""


class TtlCache(Generic[K, V]):
    """``key -> value`` with a TTL in front of ``fetch``; misses coalesce.

    A failed fetch is not cached and propagates, so the request fails rather
    than being answered from a guess. An answer is kept with the count of
    changes to access it was read under, and answers only requests that read
    the same count (``access_epoch``): a change is in force at the next request.
    """

    def __init__(
        self,
        fetch: Callable[[K], Awaitable[V]],
        *,
        ttl_sec: float = 60.0,
        max_entries: int = 10_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch = fetch
        self._ttl = ttl_sec
        self._max = max_entries
        self._clock = clock
        self._cache: dict[K, tuple[V, float, int | None]] = {}
        self._inflight: dict[tuple[K, int | None], asyncio.Future[V]] = {}

    async def get(self, key: K) -> V:
        hit = self._cache.get(key)
        if hit is not None and hit[1] > self._clock() and access_epoch.usable(hit[2]):
            return hit[0]
        epoch = access_epoch.current()
        pending = self._inflight.get((key, epoch))
        if pending is not None:
            return await asyncio.shield(pending)
        fut: asyncio.Future[V] = asyncio.get_running_loop().create_future()
        self._inflight[(key, epoch)] = fut
        try:
            value = await self._fetch(key)
        except BaseException as exc:
            fut.set_exception(exc)
            fut.exception()  # retrieved: no "never retrieved" warning when nobody waited
            raise
        else:
            self._remember(key, value, epoch)
            fut.set_result(value)
            return value
        finally:
            self._inflight.pop((key, epoch), None)

    def invalidate(self) -> None:
        self._cache.clear()

    def forget(self, key: K) -> None:
        """Drops one key: the next ``get`` reads it again."""
        self._cache.pop(key, None)

    def _remember(self, key: K, value: V, epoch: int | None) -> None:
        kept = self._cache.get(key)
        if kept is not None and epoch is not None and kept[2] is not None and kept[2] > epoch:
            return  # a newer read is kept already
        if len(self._cache) >= self._max and key not in self._cache:
            now = self._clock()
            for stale in [k for k, (_, exp, _) in self._cache.items() if exp <= now]:
                del self._cache[stale]
            if len(self._cache) >= self._max:
                del self._cache[min(self._cache, key=lambda k: self._cache[k][1])]
        self._cache[key] = (value, self._clock() + self._ttl, epoch)


class BackendAgents:
    """Reads agents and users from the backend database over a small pool."""

    def __init__(self, dsn: str, *, max_size: int = 4, timeout_sec: float = 2.0) -> None:
        self._dsn = dsn
        self._max_size = max_size
        self._timeout = timeout_sec
        self._pool: asyncpg.Pool | None = None
        self._lock = asyncio.Lock()

    async def agent(self, key: tuple[str, str]) -> AgentProfile | None:
        tenant_id, ref = key
        try:
            pool = await self._get_pool()
            row = await pool.fetchrow(_AGENT_SQL, tenant_id, ref, timeout=self._timeout)
        except Exception as exc:
            raise AgentLookupError(str(exc)) from exc
        return AgentProfile.from_row(row) if row is not None else None

    async def record_token_use(
        self, token_id: str, user_id: str, address: str | None, client: str | None, route: str | None,
    ) -> None:
        """Keep one use of an API token; when it cannot be kept, the request fails."""
        try:
            pool = await self._get_pool()
            await pool.execute(
                _TOKEN_USE_SQL, token_id, user_id, (address or "")[:64] or None, (client or "")[:200] or None,
                (route or "")[:200] or None, timeout=self._timeout,
            )
        except Exception as exc:
            raise AgentLookupError(str(exc)) from exc

    async def epoch(self) -> int:
        """The count of changes to access (``access_epoch``); unreadable, the request fails."""
        try:
            pool = await self._get_pool()
            value = await pool.fetchval(access_epoch.SQL, timeout=self._timeout)
        except Exception as exc:
            raise AgentLookupError(str(exc)) from exc
        if value is None:
            raise AgentLookupError("access_epoch has no row")
        return int(value)

    async def user(self, user_id: str) -> UserFlags | None:
        try:
            pool = await self._get_pool()
            row = await pool.fetchrow(_USER_SQL, user_id, timeout=self._timeout)
        except (ValueError, asyncpg.DataError):
            return None  # not a user id
        except Exception as exc:
            raise AgentLookupError(str(exc)) from exc
        if row is None:
            return None
        valid_after = row["sessions_valid_after"]
        return UserFlags(
            bool(row["is_active"]),
            bool(row["is_superuser"]),
            frozenset(row["chat_permissions"] or ()),
            float(valid_after) if valid_after is not None else None,
            row["language"] or None,
        )

    async def user_language(self, user_id: str) -> str | None:
        """The language in the user's preferences now, read past every cache."""
        try:
            pool = await self._get_pool()
            row = await pool.fetchrow(_LANGUAGE_SQL, user_id, timeout=self._timeout)
        except (ValueError, asyncpg.DataError):
            return None  # not a user id
        except Exception as exc:
            raise AgentLookupError(str(exc)) from exc
        return (row["language"] or None) if row is not None else None

    async def save_language(self, user_id: str, language: str | None) -> None:
        """Keeps the language the user picked in a client in their preferences, for all clients."""
        try:
            pool = await self._get_pool()
            await pool.execute(_SAVE_LANGUAGE_SQL, user_id, language, timeout=self._timeout)
        except Exception as exc:
            raise AgentLookupError(str(exc)) from exc

    async def sign_in_revoked(self, jti: str) -> bool:
        """Whether a logout ended the console sign-in with this ``jti``."""
        try:
            pool = await self._get_pool()
            row = await pool.fetchrow(_SIGN_IN_REVOKED_SQL, jti, timeout=self._timeout)
        except Exception as exc:
            raise AgentLookupError(str(exc)) from exc
        return row is not None

    async def device_sign_in(self, device_id: str) -> DeviceSignIn | None:
        """The app's sign-in on the device *device_id*; ``None`` when there is none."""
        try:
            pool = await self._get_pool()
            row = await pool.fetchrow(_DEVICE_SIGN_IN_SQL, device_id, timeout=self._timeout)
        except (ValueError, asyncpg.DataError):
            return None  # not a device id
        except Exception as exc:
            raise AgentLookupError(str(exc)) from exc
        if row is None:
            return None
        return DeviceSignIn(str(row["user_id"]), str(row["agent_id"]), bool(row["revoked"]))

    async def api_token(self, token_id: str) -> ApiTokenRecord | None:
        try:
            pool = await self._get_pool()
            row = await pool.fetchrow(_API_TOKEN_SQL, token_id, timeout=self._timeout)
        except (ValueError, asyncpg.DataError):
            return None  # not a token id
        except Exception as exc:
            raise AgentLookupError(str(exc)) from exc
        if row is None:
            return None
        return ApiTokenRecord(
            str(row["user_id"]), bool(row["revoked"]), bool(row["expired"]), str(row["tenant_id"]),
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def _get_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            async with self._lock:
                if self._pool is None:
                    self._pool = await asyncpg.create_pool(
                        self._dsn, min_size=0, max_size=self._max_size, timeout=self._timeout,
                    )
        return self._pool


class AgentDirectory:
    """Cached agents, users and API tokens, from the backend database.

    With the count of changes to access (``fetch_epoch``), read once per request by :meth:`note_epoch`,
    a revoked API token, a logout, a suspension or a change of rights is in force at the next request;
    without it (development, tests), once its cache entry expires.
    """

    def __init__(
        self,
        *,
        fetch_agent: Callable[[tuple[str, str]], Awaitable[AgentProfile | None]],
        fetch_user: Callable[[str], Awaitable[UserFlags | None]],
        fetch_api_token: Callable[[str], Awaitable[ApiTokenRecord | None]] | None = None,
        fetch_sign_in_revoked: Callable[[str], Awaitable[bool]] | None = None,
        fetch_device_sign_in: Callable[[str], Awaitable[DeviceSignIn | None]] | None = None,
        save_language: Callable[[str, str | None], Awaitable[None]] | None = None,
        fetch_language: Callable[[str], Awaitable[str | None]] | None = None,
        fetch_epoch: Callable[[], Awaitable[int]] | None = None,
        record_token_use: RecordTokenUse | None = None,
        ttl_sec: float = 60.0,
        api_token_ttl_sec: float = 30.0,
        close: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._agents: TtlCache[tuple[str, str], AgentProfile | None] = TtlCache(fetch_agent, ttl_sec=ttl_sec)
        self._users: TtlCache[str, UserFlags | None] = TtlCache(fetch_user, ttl_sec=ttl_sec)
        self._api_tokens: TtlCache[str, ApiTokenRecord | None] | None = (
            TtlCache(fetch_api_token, ttl_sec=api_token_ttl_sec) if fetch_api_token is not None else None
        )
        # Cached like API tokens, so most requests make no read for it; a logout moves the count of changes,
        # which makes the next request read it again.
        self._sign_ins: TtlCache[str, bool] | None = (
            TtlCache(fetch_sign_in_revoked, ttl_sec=api_token_ttl_sec) if fetch_sign_in_revoked is not None else None
        )
        # Not cached: a sign-out moves no count of changes (``access_epoch``), so only a read sees it.
        self._fetch_device_sign_in = fetch_device_sign_in
        self._fetch_epoch = fetch_epoch
        self._record_token_use = record_token_use
        self._close = close
        self._save_language = save_language
        self._fetch_language = fetch_language

    async def user_language(self, user_id: str) -> str | None:
        """The language the user picked, as it is now. Read past the user cache: each gateway worker has its own,
        and a change made through another worker, or in the console, would read stale there for up to its TTL."""
        if self._fetch_language is not None:
            return await self._fetch_language(user_id)
        user = await self._users.get(user_id)
        return user.language if user is not None else None

    async def set_language(self, user_id: str, language: str | None) -> bool:
        """Keeps the user's language (``False`` when it cannot be kept here); their next read sees it."""
        if self._save_language is None:
            return False
        await self._save_language(user_id, language)
        self._users.forget(user_id)
        return True

    async def note_epoch(self) -> None:
        """Read the count of changes to access for this request (``access_epoch``), before any answer."""
        if self._fetch_epoch is not None:
            access_epoch.note(await self._fetch_epoch())

    async def token_used(
        self, token_id: str, user_id: str, *, address: str | None, client: str | None, route: str | None,
    ) -> None:
        """Keep one use of an API token (nothing without the backend database)."""
        if self._record_token_use is not None:
            await self._record_token_use(token_id, user_id, address, client, route)

    async def sign_in_revoked(self, jti: str) -> bool:
        """Whether a logout ended the console sign-in with this ``jti`` (``False`` when it cannot be asked)."""
        if self._sign_ins is None:
            return False
        return await self._sign_ins.get(jti)

    async def device_signed_out(self, device_id: str, *, user_id: str, agent_id: str) -> bool:
        """Whether an agent token's sign-in on its device has ended (``False`` when it cannot be asked).

        Ended: signed out in the console (*My sign-ins*, an agent's sign-ins) or by the app, or ended for a
        refresh token used twice, lost access or the person's sign-ins ended. A device id that is no sign-in
        of *user_id* to *agent_id* counts as ended. An access token cannot be taken back and lives up to five
        minutes (the backend's ``ACCESS_TOKEN_MAX_S``): this ends it at once (ASVS 5.0 V7.4.1), as the
        backend's step-up checks it. Read on every call, past every cache; raises ``AgentLookupError`` when it
        cannot be read.
        """
        if self._fetch_device_sign_in is None:
            return False
        sign_in = await self._fetch_device_sign_in(device_id) if device_id else None
        if sign_in is None or sign_in.revoked:
            return True
        return sign_in.user_id != user_id or sign_in.agent_id != agent_id

    @property
    def checks_api_tokens(self) -> bool:
        """Whether API tokens can be looked up here (always, over the backend database)."""
        return self._api_tokens is not None

    async def api_token(self, token_id: str) -> ApiTokenRecord | None:
        """The API token's row; ``None`` when there is none."""
        if self._api_tokens is None:
            return None
        return await self._api_tokens.get(token_id)

    async def agent(self, tenant_id: str, ref: str, *, fresh: bool = False) -> AgentProfile | None:
        """The agent, from the cache unless *fresh* (it may have changed: deleted and made again)."""
        if fresh:
            self._agents.forget((tenant_id, ref))
        return await self._agents.get((tenant_id, ref))

    async def user(self, user_id: str) -> UserFlags | None:
        return await self._users.get(user_id)

    def invalidate(self) -> None:
        self._agents.invalidate()
        self._users.invalidate()
        if self._api_tokens is not None:
            self._api_tokens.invalidate()
        if self._sign_ins is not None:
            self._sign_ins.invalidate()

    async def close(self) -> None:
        if self._close is not None:
            await self._close()


def build_agent_directory(settings: object) -> AgentDirectory | None:
    """The directory over the backend database; ``None`` when none is configured."""
    backend_db = getattr(settings, "backend_db_base", "")
    if not backend_db:
        return None
    dsn = (
        f"postgresql://{settings.db_user}:{settings.db_pass}"  # type: ignore[attr-defined]
        f"@{settings.db_host}:{settings.db_port}/{backend_db}"  # type: ignore[attr-defined]
    )
    backend = BackendAgents(dsn)
    return AgentDirectory(
        fetch_agent=backend.agent,
        fetch_user=backend.user,
        fetch_api_token=backend.api_token,
        fetch_sign_in_revoked=backend.sign_in_revoked,
        fetch_device_sign_in=backend.device_sign_in,
        save_language=backend.save_language,
        fetch_language=backend.user_language,
        fetch_epoch=backend.epoch,
        record_token_use=backend.record_token_use,
        close=backend.close,
    )


# -- the decision -------------------------------------------------------------------


@dataclass(frozen=True)
class AgentDecision:
    """Whether a caller may use an agent; the HTTP status and code when not."""

    allowed: bool
    status_code: int = 200
    code: str = ""
    message: str = ""
    maintainer: bool = False


def _deny(status_code: int, code: str, message: str) -> AgentDecision:
    return AgentDecision(False, status_code, code, message)


#: The answer to an app of an agent that is turned off (sdk/51 8.3); the SDKs show their own words for it.
AGENT_DISABLED = "agent_disabled"
AGENT_DISABLED_MESSAGE = "Your organisation turned this agent off."


async def decide(
    agent: AgentProfile,
    *,
    user_id: str,
    user: UserFlags | None,
    groups: tuple[str, ...],
    registry: ExtensionRegistry = default_registry,
    while_off: bool = False,
) -> AgentDecision:
    """The backend's access rule (``services/agents/access.py``), on cached data.

    An agent turned off is refused to everyone, its maintainers and administrators too (``agent_disabled``),
    after the checks that would refuse the caller anyway. *while_off*: the caller only reads the profile or
    reports (events, the manifest), which an agent that is off still takes; the rest of the rule applies.
    """
    if user is None or not user.is_active:
        return _deny(403, "user_inactive", "The user is deactivated or unknown.")
    if agent.status == "retired":
        return _deny(403, "agent_retired", "The agent is retired.")
    decision = await _decide_access(agent, user_id=user_id, user=user, groups=groups, registry=registry)
    if decision.allowed and not agent.enabled and not while_off:
        return _deny(403, AGENT_DISABLED, AGENT_DISABLED_MESSAGE)
    return decision


async def _decide_access(
    agent: AgentProfile,
    *,
    user_id: str,
    user: UserFlags,
    groups: tuple[str, ...],
    registry: ExtensionRegistry,
) -> AgentDecision:
    """Whether the caller may use the agent, its switch aside."""
    if user.is_superuser or user_id in agent.maintainers:
        return AgentDecision(True, maintainer=True)
    closed = _closed(agent, registry)
    if closed is not None:
        return closed
    if user_id not in agent.grant_users and not agent.grant_groups.intersection(groups):
        return _deny(403, "agent_not_granted", "You are not granted this agent.")
    return await _ruled(agent, user_id, registry)


async def _ruled(agent: AgentProfile, user_id: str, registry: ExtensionRegistry) -> AgentDecision:
    """The Enterprise access rules, each of which can still deny."""
    for rule in registry.agent_access_rules:
        reason = await rule(user_id, agent.id)
        if reason:
            return _deny(403, "agent_access_denied", reason)
    return AgentDecision(True)


def _closed(agent: AgentProfile, registry: ExtensionRegistry) -> AgentDecision | None:
    """Why *agent* is closed to all but its maintainers, if it is."""
    if not agent.published:
        return _deny(403, "agent_not_published", "The agent has no published version yet.")
    missing = registry.unenforced(agent.extensions, agent.restricted_by)
    if missing:
        return _deny(
            403,
            "agent_needs_enterprise",
            "The agent uses settings that need Fadenstack Enterprise (" + ", ".join(missing) + ").",
        )
    return None


# -- what a request of an agent carries through the pipeline --------------------------------


@dataclass(frozen=True)
class AgentRequest:
    """The agent a request runs under, and the ids the request log keeps."""

    agent: AgentProfile
    device_id: str | None = None
    conversation_id: str | None = None
    turn_id: str | None = None
    developer_mode: bool = False
    maintainer: bool = False
    #: The PII egress mode the conversation asks for (``X-Faden-PII-Mode``); applied only when the
    #: agent's setting, or the tenant's, lets conversations switch it.
    pii_mode: str | None = None

    @property
    def id(self) -> str:
        return self.agent.id

    @property
    def local_mcp_allowed(self) -> bool:
        """Whether the device may offer its local MCP servers' tools.

        The agent allows local MCP, or the user has developer mode.
        """
        return self.agent.local_mcp_mode == "allow" or self.developer_mode

    @property
    def local_skills_allowed(self) -> bool:
        """Whether the person's own skills may run on the device, by the rule of :attr:`local_mcp_allowed`.

        The agent allows local skills, or the user has developer mode. The client runs them; the gateway
        only reports this in the agent's profile.
        """
        return self.agent.local_skills_mode == "allow" or self.developer_mode

    def allows_server_tool(self, name: str) -> bool:
        """Whether the agent lets the model be offered the gateway tool *name*."""
        allowed = self.agent.server_tools
        if allowed is None:
            return True
        return any(fnmatch.fnmatchcase(name, pattern) for pattern in allowed)
