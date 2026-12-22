"""Closed days of the usage figures: frozen once the gateway's rollups for them are final.

``GET /api/admin/usage`` answers from these tables alone (``services/usage/closed_figures.py``), never from
the live rollups, so that a figure, once shown, never changes and no two answers differ by part of a day.
They hold no person, and no figures about fewer than ``K_FLOOR`` (5) people (``services/usage/closed.py``).
Kept as long as the daily figures (``usage.daily_retention_months``); hours as long as the hourly ones
(``usage.hourly_retention_days``).
"""

from datetime import date, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from faden_backend.db.base import Base


class UsageClosedDay(Base):
    """One closed day in the usage time zone: its figures, its people, and what was folded."""

    __tablename__ = "usage_closed_day"

    day: Mapped[date] = mapped_column(sa.Date, primary_key=True)
    #: The time zone the day was cut in.
    time_zone: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: ``False``: a day of a time-zone change, counted nowhere (cut in two zones).
    counted: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    #: Distinct people that day: exact where the per-person figures still held the day, else at least.
    people: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0, server_default="0")
    requests: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    failed: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    refused: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    input_tokens: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    cached_input_tokens: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, default=0, server_default="0",
    )
    output_tokens: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    reasoning_tokens: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, default=0, server_default="0",
    )
    #: The estimated cost per currency, as decimal strings.
    cost: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    #: What was folded: per kind the people of its cells under ``K_FLOOR`` together, and the hours under it.
    small: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    #: ``False`` once the day's hours are past ``usage.hourly_retention_days``.
    hours_kept: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, default=True, server_default="true")
    #: Whether the apps' events of the day were counted when it closed (``agent_closed_event``); ``False``
    #: on days closed before they were.
    events_kept: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default="false",
    )
    frozen_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class UsageClosedUnit(Base):
    """One figure of a closed day: an agent, a model, a provider, a team or an hour, of at least 5 people.

    ``kind``: ``agent``, ``model``, ``provider`` (``key``: its id), ``home`` (the people whose usage group
    is the team at the end of ``path``, as recorded; ``path`` null: no usage group), ``team`` (the team at
    the end of ``path`` with its sub-teams), ``hour`` (``key``: the UTC hour).
    """

    __tablename__ = "usage_closed_unit"
    __table_args__ = (sa.Index("ix_usage_closed_unit_day_kind", "day", "kind"),)

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=True)
    day: Mapped[date] = mapped_column(
        sa.Date, sa.ForeignKey("usage_closed_day.day", ondelete="CASCADE"), nullable=False,
    )
    kind: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    key: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    path: Mapped[list[str] | None] = mapped_column(ARRAY(sa.String(128)), nullable=True)
    #: Agents, models, providers: the place in the order the smallest are hidden in (fewest people first).
    rank: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    #: Distinct people: at least ``people``, at most ``most``.
    people: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    most: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    #: Agents, models, providers: the people of every cell up to this one in ``rank``, the folded ones too.
    people_upto: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    #: Agents: the conversations of the day, from the request log (null: it no longer held the day).
    conversations: Mapped[int | None] = mapped_column(sa.Integer, nullable=True)
    requests: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    failed: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    refused: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    input_tokens: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    cached_input_tokens: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, default=0, server_default="0",
    )
    output_tokens: Mapped[int] = mapped_column(sa.BigInteger, nullable=False, default=0, server_default="0")
    reasoning_tokens: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, default=0, server_default="0",
    )
    cost: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")


class AgentClosedEvent(Base):
    """Per closed day, agent and kind, the events the agent's apps reported and the people who sent them.

    An agent's Activity tab shows other people's events only as these counts (``agents/views.py``
    ``agent_event_counts``). A row is kept only where at least ``K_FLOOR`` (5) people sent that kind that
    day; k is applied when it is read. Kept with its day (``usage.daily_retention_months``).
    """

    __tablename__ = "agent_closed_event"

    day: Mapped[date] = mapped_column(
        sa.Date, sa.ForeignKey("usage_closed_day.day", ondelete="CASCADE"), primary_key=True,
    )
    agent_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    #: The event's type (``tool.executed``, ``approval.decided``, ...).
    kind: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    people: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    events: Mapped[int] = mapped_column(sa.Integer, nullable=False)
