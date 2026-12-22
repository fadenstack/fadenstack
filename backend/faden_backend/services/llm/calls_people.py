"""Which agents and teams the LLM Calls explorer names: those that at least k people hold.

An agent granted to one person, or a team of two, would single out their calls. So a call or a request
names its agent only when at least k active people are granted it (directly or through a team), and its
usage team only when at least k active people have their usage booked to it. Otherwise the id is left out
and marked as left out. k is the usage figures' minimum group size (``services/usage/config.py``), never
below 5. Administrators and auditors see the same: the explorer names nobody to anyone (GDPR Art. 5(1)(c),
25(2)).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

from sqlalchemy import and_, case, distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.models.agents import AgentGrant, PrincipalType
from faden_backend.db.models.groups import UserGroup
from faden_backend.db.models.users import User
from faden_backend.services.usage import config as usage_config


@dataclass(frozen=True)
class Shown:
    """The agent and team ids, as the gateway logs them, that may be shown."""

    agents: frozenset[str]
    groups: frozenset[str]


#: Given the agent and team ids on a page, the ones that may be shown.
ShownFor = Callable[[set[str], set[str]], Awaitable[Shown]]

NOTHING = Shown(agents=frozenset(), groups=frozenset())


def _uuids(ids: Iterable[str]) -> dict[uuid.UUID, str]:
    """The ids that are UUIDs, by UUID; any other id is never shown."""
    found: dict[uuid.UUID, str] = {}
    for raw in ids:
        try:
            found[uuid.UUID(raw)] = raw
        except (TypeError, ValueError):
            continue
    return found


async def _agents(session: AsyncSession, ids: dict[uuid.UUID, str], k: int) -> frozenset[str]:
    if not ids:
        return frozenset()
    person = case(
        (AgentGrant.principal_type == PrincipalType.USER, AgentGrant.principal_id),
        else_=UserGroup.user_id,
    )
    rows = await session.execute(
        select(AgentGrant.agent_id)
        .select_from(AgentGrant)
        .outerjoin(
            UserGroup,
            and_(
                AgentGrant.principal_type == PrincipalType.GROUP,
                UserGroup.group_id == AgentGrant.principal_id,
            ),
        )
        .join(User, User.id == person)
        .where(AgentGrant.agent_id.in_(ids), User.is_active.is_(True))
        .group_by(AgentGrant.agent_id)
        .having(func.count(distinct(User.id)) >= k),
    )
    return frozenset(ids[agent_id] for agent_id in rows.scalars())


async def _groups(session: AsyncSession, ids: dict[uuid.UUID, str], k: int) -> frozenset[str]:
    if not ids:
        return frozenset()
    rows = await session.execute(
        select(User.usage_group_id)
        .where(User.usage_group_id.in_(ids), User.is_active.is_(True))
        .group_by(User.usage_group_id)
        .having(func.count() >= k),
    )
    return frozenset(ids[group_id] for group_id in rows.scalars() if group_id is not None)


async def shown(session: AsyncSession, agent_ids: set[str], group_ids: set[str]) -> Shown:
    """Of *agent_ids* and *group_ids*, those at least k active people hold."""
    if not agent_ids and not group_ids:
        return NOTHING
    k = (await usage_config.read(session)).k
    return Shown(
        agents=await _agents(session, _uuids(agent_ids), k),
        groups=await _groups(session, _uuids(group_ids), k),
    )


def shown_for(session: AsyncSession) -> ShownFor:
    """:func:`shown` on *session* (the backend database's, not the gateway's)."""

    async def lookup(agent_ids: set[str], group_ids: set[str]) -> Shown:
        return await shown(session, agent_ids, group_ids)

    return lookup
