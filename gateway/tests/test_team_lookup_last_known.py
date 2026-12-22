"""A failed team lookup keeps the person's last known team, so the team's budgets keep applying.

The usage team comes from the backend database. When that lookup failed, the admission checks saw a person
without a team: the budgets of the team and of every team above it were skipped, and the request was booked on
no team. Now the person's last known team is used; a person this worker has not seen yet is reported as
unknown (``AdmissionContext.team_unknown``), so a check can refuse instead of skipping. Group memberships
never use an old answer: a person taken out of a group would keep what was shared with it.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.services.extensions import AdmissionContext, Refusal
from faden_gateway.services.extensions import registry as extension_registry
from faden_gateway.services.gateway.usage_group import (
    GroupsUnavailableError,
    UsageGroupResolver,
    UsageTeam,
    build_user_resolvers,
)
from tests.test_gateway_api import _FakeObservability, _seed_basic_graph, _token
from tests.test_usage_caps import ASK, USAGE, _answers, _caps, _rows

TEAM = UsageTeam("sales-north", ("company", "sales", "sales-north"))


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Backend:
    """The backend database's answers; ``down`` makes every lookup fail."""

    def __init__(self, teams: dict[str, Any]) -> None:
        self.teams = teams
        self.down = False

    async def __call__(self, user_id: str) -> Any:
        if self.down:
            raise ConnectionError("backend database unreachable")
        return self.teams.get(user_id)


def _resolver(backend: _Backend, clock: _Clock, **options: Any) -> UsageGroupResolver[Any]:
    return UsageGroupResolver(backend, clock=clock, ttl_sec=60.0, error_ttl_sec=15.0, **options)


# ── The resolver ────────────────────────────────────────────────────


@pytest.mark.anyio
async def test_a_failed_lookup_answers_with_the_last_known_team() -> None:
    backend, clock = _Backend({"u1": TEAM}), _Clock()
    resolver = _resolver(backend, clock, keep_last_known=True)
    assert await resolver.resolve("u1") == TEAM
    backend.down = True
    clock.now += 61  # the answer is old: it is asked again, and that fails
    assert await resolver.resolve_known("u1") == (TEAM, False)
    assert await resolver.resolve("u1") == TEAM
    clock.now += 16  # the failure is no longer kept either: asked again, failing again
    assert await resolver.resolve_known("u1") == (TEAM, False)


@pytest.mark.anyio
async def test_a_person_not_seen_before_is_unknown_when_the_lookup_fails() -> None:
    backend, clock = _Backend({"u1": TEAM}), _Clock()
    backend.down = True
    resolver = _resolver(backend, clock, keep_last_known=True)
    assert await resolver.resolve_known("u1") == (None, True)
    assert await resolver.resolve("u1") is None


@pytest.mark.anyio
async def test_a_person_known_to_have_no_team_stays_known() -> None:
    backend, clock = _Backend({}), _Clock()
    resolver = _resolver(backend, clock, keep_last_known=True)
    assert await resolver.resolve_known("u1") == (None, False)
    backend.down = True
    clock.now += 61
    assert await resolver.resolve_known("u1") == (None, False)


@pytest.mark.anyio
async def test_the_team_after_a_change_is_the_new_one() -> None:
    backend, clock = _Backend({"u1": TEAM}), _Clock()
    resolver = _resolver(backend, clock, keep_last_known=True)
    await resolver.resolve("u1")
    moved = UsageTeam("sales-south", ("company", "sales", "sales-south"))
    backend.teams["u1"] = moved
    clock.now += 61
    assert await resolver.resolve("u1") == moved
    backend.down = True
    clock.now += 61
    assert await resolver.resolve("u1") == moved


@pytest.mark.anyio
async def test_forgetting_a_person_forgets_their_last_known_team() -> None:
    backend, clock = _Backend({"u1": TEAM, "u2": TEAM}), _Clock()
    resolver = _resolver(backend, clock, keep_last_known=True)
    await resolver.resolve("u1")
    await resolver.resolve("u2")
    backend.down = True
    resolver.invalidate("u1")
    assert await resolver.resolve_known("u1") == (None, True)
    assert await resolver.resolve_known("u2") == (TEAM, False)
    resolver.invalidate()
    clock.now += 61
    assert await resolver.resolve_known("u2") == (None, True)


@pytest.mark.anyio
async def test_without_the_option_a_failure_is_unknown_as_before() -> None:
    backend, clock = _Backend({"u1": TEAM}), _Clock()
    resolver = _resolver(backend, clock)
    await resolver.resolve("u1")
    backend.down = True
    clock.now += 61
    assert await resolver.resolve_known("u1") == (None, True)
    assert await resolver.resolve("u1") is None


@pytest.mark.anyio
async def test_a_policy_read_never_uses_an_old_answer() -> None:
    backend, clock = _Backend({"u1": ("g1",)}), _Clock()
    resolver = _resolver(backend, clock, keep_last_known=True)
    await resolver.resolve_for_policy("u1")
    backend.down = True
    clock.now += 61
    with pytest.raises(GroupsUnavailableError):
        await resolver.resolve_for_policy("u1")


@pytest.mark.anyio
async def test_the_last_known_teams_are_bounded() -> None:
    backend, clock = _Backend({f"u{i}": f"g{i}" for i in range(5)}), _Clock()
    resolver = _resolver(backend, clock, keep_last_known=True, max_entries=3)
    for i in range(5):
        await resolver.resolve(f"u{i}")
    backend.down = True
    clock.now += 61
    assert await resolver.resolve_known("u0") == (None, True), "the oldest went"
    assert await resolver.resolve_known("u4") == ("g4", False)


def test_only_the_usage_team_keeps_its_last_answer() -> None:
    class _Settings:
        backend_db_base, db_user, db_pass, db_host, db_port = "faden_backend", "u", "p", "localhost", 5432

    usage, groups = build_user_resolvers(_Settings())
    assert usage is not None and groups is not None
    assert usage._keep_last is True  # noqa: SLF001
    assert groups._keep_last is False, "memberships never use an old answer"  # noqa: SLF001


# ── Through the gateway ─────────────────────────────────────────────


@pytest.mark.anyio
async def test_the_teams_budget_applies_while_the_lookup_fails_for_a_person_seen_before(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_basic_graph(db_session)
    await _caps(db_session, rpm_limit=50, tpm_limit=1_000_000)
    fastapi_app.state.gateway_observability = _FakeObservability()
    _answers(monkeypatch, USAGE)
    backend, clock = _Backend({"user-1": TEAM, "user-2": TEAM}), _Clock()
    fastapi_app.state.usage_group_resolver = _resolver(backend, clock, keep_last_known=True)
    seen: list[AdmissionContext] = []

    async def team_budget(context: AdmissionContext) -> Refusal | None:
        """A team's hard budget that is used up; it refuses a person whose team it cannot know."""
        seen.append(context)
        if context.group_id == TEAM.group_id or context.team_unknown:
            return Refusal(message="This team's budget is used up.")
        return None

    monkeypatch.setattr(extension_registry, "admission_checks", [team_budget])
    monkeypatch.setattr(extension_registry, "usage_listeners", [])

    def ask(user: str) -> Any:
        return client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token(sub=user)}"}, json=ASK)

    assert (await ask("user-1")).status_code == 429
    backend.down = True
    clock.now += 61
    assert (await ask("user-1")).status_code == 429, "the last known team's budget still applies"
    assert (await ask("user-2")).status_code == 429, "not seen before: unknown, and the check refuses"
    assert [(c.user_id, c.group_id, c.group_path, c.team_unknown) for c in seen] == [
        ("user-1", "sales-north", TEAM.path, False),
        ("user-1", "sales-north", TEAM.path, False),
        ("user-2", None, (), True),
    ]
    rows = sorted(await _rows(db_session), key=lambda row: row.created_at)
    assert [row.group_id for row in rows] == ["sales-north", "sales-north", None], "booked on the team"


# ── A lookup cancelled while others wait on it ──────────────────────


@pytest.mark.anyio
async def test_a_cancelled_lookup_does_not_leave_the_others_waiting() -> None:
    import asyncio  # noqa: PLC0415

    gate = asyncio.Event()

    async def slow(user_id: str) -> Any:  # noqa: ARG001
        await gate.wait()
        return TEAM

    resolver: UsageGroupResolver[Any] = UsageGroupResolver(slow, keep_last_known=True)
    first = asyncio.create_task(resolver.resolve("u1"))
    await asyncio.sleep(0)
    second = asyncio.create_task(resolver.resolve_known("u1"))
    await asyncio.sleep(0)
    first.cancel()
    assert await asyncio.wait_for(second, timeout=2.0) == (None, True), "told it is unknown, not left waiting"
    # The next lookup asks again and gets the answer.
    gate.set()
    assert await asyncio.wait_for(resolver.resolve_known("u1"), timeout=2.0) == (TEAM, False)


@pytest.mark.anyio
async def test_a_cancelled_waiter_does_not_cancel_the_lookup() -> None:
    import asyncio  # noqa: PLC0415

    gate = asyncio.Event()

    async def slow(user_id: str) -> Any:  # noqa: ARG001
        await gate.wait()
        return TEAM

    resolver: UsageGroupResolver[Any] = UsageGroupResolver(slow, keep_last_known=True)
    first = asyncio.create_task(resolver.resolve("u1"))
    await asyncio.sleep(0)
    second = asyncio.create_task(resolver.resolve("u1"))
    await asyncio.sleep(0)
    second.cancel()
    gate.set()
    assert await asyncio.wait_for(first, timeout=2.0) == TEAM
