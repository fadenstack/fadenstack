"""``python -m faden_backend.tools.clear_unreadable``: list, and clear for good, what no key opens.

The list counts the sealed values (tokens) that neither the current nor the previous key opens, and only
reads. ``--clear --expect`` removes exactly those, in one transaction that recounts under row locks first,
by the rule of each column; values that open, plain text and NULL stay as they are.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from faden_backend.db.models.inference import InferenceControlPlane, InferenceEnvironment
from faden_backend.db.models.llm import LLMProvider, ProviderType
from faden_backend.db.models.machine_tls import MachineCA, MachineCertificate, MachineTlsClient, RayClusterCA
from faden_backend.db.models.node_control import InfraNode
from faden_backend.services.machine_tls import authority as auth
from faden_backend.services.machine_tls import ray_ca, store
from faden_backend.services.system_settings.crypto import SettingsCrypto, fernet_for
from faden_backend.settings import settings
from faden_backend.tools import check_keys, clear_unreadable
from faden_backend.tools.key_check import (
    cannot,
    check,
    delete_row,
    execute,
    seal_empty,
    set_null,
    verdict,
)
from faden_backend.tools.key_rotation import Scheme, Target
from faden_backend.web import lifespan

CURRENT = "the-current-master-key-0123456789"
PREVIOUS = "the-previous-master-key-abcdef01"
OTHER = "a-key-from-another-install-98765"
SCHEME = Scheme(fernet_for(CURRENT), fernet_for(PREVIOUS))
ENV_KEY = "FADEN_BACKEND_SETTINGS_MASTER_KEY"
LABEL = "check_probe.secret"


def seal(key: str, value: str) -> str:
    return SettingsCrypto(key).encrypt(value)


class _Joined:
    """An engine look-alike that runs the job in a savepoint of the test's own connection."""

    def __init__(self, connection: AsyncConnection) -> None:
        self._connection = connection

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncConnection]:
        nested = await self._connection.begin_nested()
        try:
            yield self._connection
        except BaseException:
            await nested.rollback()
            raise
        await nested.commit()


@pytest.fixture
async def probe(dbsession: AsyncSession) -> AsyncIterator[AsyncConnection]:
    """A scratch table of sealed values, in the test's own transaction."""
    connection = await dbsession.connection()
    await connection.execute(text("CREATE TABLE check_probe (id integer PRIMARY KEY, secret text)"))
    yield connection


async def _fill(connection: AsyncConnection, values: dict[int, str | None]) -> None:
    await connection.execute(
        text("INSERT INTO check_probe (id, secret) VALUES (:i, :s)"), [{"i": k, "s": v} for k, v in values.items()],
    )


async def _snapshot(connection: AsyncConnection) -> list[tuple[int, str | None]]:
    rows = await connection.execute(text("SELECT id, secret FROM check_probe ORDER BY id"))
    return [(row.id, row.secret) for row in rows]


def _target(**kwargs: Any) -> Target:
    return Target("check_probe", ("id",), "secret", SCHEME, **kwargs)


def _run(connection: AsyncConnection, rule: Any, *, clear: bool = False, expect: Any = None, target: Target | None = None):
    return execute(
        _Joined(connection), {"THE_KEY": [target or _target()]}, {LABEL: rule},  # type: ignore[arg-type]
        clear=clear, expect=expect,
    )


def _mix() -> dict[int, str | None]:
    return {
        1: seal(CURRENT, "opens with the current key"),
        2: seal(PREVIOUS, "opens with the previous key"),
        3: seal(OTHER, "left from another install"),
        4: seal(OTHER, "another one"),
        5: "plain text from before it was sealed",
        6: None,
        7: seal(CURRENT, "also good"),
    }


# ── the list ──────────────────────────────────────────────────────


async def test_the_list_counts_exactly_the_tokens_no_key_opens(probe: AsyncConnection) -> None:
    await _fill(probe, _mix())
    before = await _snapshot(probe)
    outcome = await _run(probe, set_null("Sets it to NULL."))
    assert await _snapshot(probe) == before, "the list writes nothing"
    assert outcome == {
        "ok": True,
        "unreadable": {"THE_KEY": {LABEL: 2}},
        "how": {LABEL: "Sets it to NULL."},
        "not_checked": [],
        "optional": {},
        "cannot_clear": {},
    }


async def test_the_list_has_no_cap_and_reads_past_one_batch(probe: AsyncConnection) -> None:
    shut = seal(OTHER, "x")
    rows: dict[int, str | None] = {i: shut for i in range(1, 1204)}
    rows[2000] = seal(CURRENT, "late")
    rows[2001] = seal(PREVIOUS, "later")
    await _fill(probe, rows)
    assert (await _run(probe, set_null("n")))["unreadable"] == {"THE_KEY": {LABEL: 1203}}


async def test_a_column_with_nothing_unreadable_is_not_listed(probe: AsyncConnection) -> None:
    await _fill(probe, {1: seal(CURRENT, "a"), 2: "plain", 3: None})
    outcome = await _run(probe, set_null("n"))
    assert outcome["ok"] is True
    assert outcome["unreadable"] == {}
    assert outcome["how"] == {}


async def _statements(connection: AsyncConnection, job: Any) -> list[str]:
    seen: list[str] = []

    def spy(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        seen.append(statement.upper())

    event.listen(connection.sync_engine, "before_cursor_execute", spy)
    try:
        await job
    finally:
        event.remove(connection.sync_engine, "before_cursor_execute", spy)
    return seen


async def test_the_list_takes_no_lock_and_the_clearing_does(probe: AsyncConnection) -> None:
    await _fill(probe, _mix())
    listed = await _statements(probe, _run(probe, set_null("n")))
    assert any("CHECK_PROBE" in sql for sql in listed)
    assert not any("FOR UPDATE" in sql or sql.startswith(("UPDATE", "DELETE")) for sql in listed)
    cleared = await _statements(probe, _run(probe, set_null("n"), clear=True, expect={"THE_KEY": {LABEL: 2}}))
    assert any("FOR UPDATE" in sql for sql in cleared)


async def test_an_optional_column_is_only_reported_and_never_cleared(probe: AsyncConnection) -> None:
    await _fill(probe, _mix())
    target = _target(optional=True)
    before = await _snapshot(probe)
    listed = await _run(probe, set_null("n"), target=target)
    assert listed["unreadable"] == {}
    assert listed["optional"] == {LABEL: 2}
    cleared = await _run(probe, set_null("n"), clear=True, expect={}, target=target)
    assert cleared == {"ok": True, "cleared": {}}
    assert await _snapshot(probe) == before
    named = await _run(probe, set_null("n"), clear=True, expect={"THE_KEY": {LABEL: 2}}, target=target)
    assert named["ok"] is False
    assert "never cleared" in named["error"]


async def test_a_column_the_database_does_not_have_is_not_checked_in_both_tools(probe: AsyncConnection) -> None:
    group = {"THE_KEY": [_target(), Target("not_yet", ("id",), "sealed", SCHEME)]}
    checked = verdict(await check(_Joined(probe), group))  # type: ignore[arg-type]
    listed = await execute(_Joined(probe), group, {}, clear=False, expect=None)  # type: ignore[arg-type]
    assert checked["ok"] is True
    assert checked["keys"]["THE_KEY"]["not_checked"] == ["not_yet.sealed"]
    assert checked["keys"]["THE_KEY"]["empty"] == [LABEL]
    assert listed["not_checked"] == ["not_yet.sealed"]
    # A column of a table that is there, which has no such column yet.
    await probe.execute(text("CREATE TABLE half (id integer PRIMARY KEY, other text)"))
    half = verdict(await check(_Joined(probe), {"K": [Target("half", ("id",), "secret", SCHEME)]}))  # type: ignore[arg-type]
    assert half["ok"] is True
    assert half["keys"]["K"]["not_checked"] == ["half.secret"]


# ── clearing ──────────────────────────────────────────────────────


async def test_clearing_by_null_removes_exactly_the_unreadable_values(probe: AsyncConnection) -> None:
    await _fill(probe, _mix())
    before = dict(await _snapshot(probe))
    outcome = await _run(probe, set_null("n"), clear=True, expect={"THE_KEY": {LABEL: 2}})
    after = dict(await _snapshot(probe))
    assert outcome == {"ok": True, "cleared": {"THE_KEY": {LABEL: 2}}}
    assert after[3] is None
    assert after[4] is None
    for key in (1, 2, 5, 6, 7):
        assert after[key] == before[key], "what opens, plain text and NULL stay byte for byte"


async def test_clearing_by_delete_removes_exactly_those_rows(probe: AsyncConnection) -> None:
    await _fill(probe, _mix())
    before = dict(await _snapshot(probe))
    outcome = await _run(probe, delete_row("d"), clear=True, expect={"THE_KEY": {LABEL: 2}})
    after = dict(await _snapshot(probe))
    assert outcome["ok"] is True
    assert set(after) == {1, 2, 5, 6, 7}
    assert all(after[k] == before[k] for k in after)


async def test_clearing_by_sealing_the_empty_value_seals_it_with_the_current_key(probe: AsyncConnection) -> None:
    await _fill(probe, _mix())
    before = dict(await _snapshot(probe))
    outcome = await _run(probe, seal_empty("s"), clear=True, expect={"THE_KEY": {LABEL: 2}})
    after = dict(await _snapshot(probe))
    assert outcome["ok"] is True
    for key in (3, 4):
        assert after[key] != before[key]
        assert SCHEME.current.decrypt(after[key].encode()) == b"", "sealed with the current key, empty"
    assert all(after[k] == before[k] for k in (1, 2, 5, 6, 7))


async def test_clearing_by_sealing_empty_json_seals_the_value_the_readers_expect(probe: AsyncConnection) -> None:
    await _fill(probe, {1: seal(OTHER, "x"), 2: seal(CURRENT, "{}")})
    outcome = await _run(
        probe, seal_empty("s", empty={}, as_json=True), clear=True, expect={"THE_KEY": {LABEL: 1}},
    )
    after = dict(await _snapshot(probe))
    assert outcome["ok"] is True
    assert SCHEME.current.decrypt(after[1].encode()) == b"{}"


async def test_the_check_passes_afterwards(probe: AsyncConnection) -> None:
    await _fill(probe, {1: seal(OTHER, "a"), 2: seal(OTHER, "b")})
    group = {"THE_KEY": [_target()]}
    failing = verdict(await check(_Joined(probe), group))  # type: ignore[arg-type]
    await _run(probe, set_null("n"), clear=True, expect={"THE_KEY": {LABEL: 2}})
    passing = verdict(await check(_Joined(probe), group))  # type: ignore[arg-type]
    assert failing["ok"] is False
    assert passing["ok"] is True
    assert passing["keys"]["THE_KEY"]["empty"] == [LABEL]
    assert (await _run(probe, set_null("n")))["unreadable"] == {}


async def test_a_composite_key_is_cleared_row_by_row(probe: AsyncConnection) -> None:
    await probe.execute(text("CREATE TABLE check_pair (a integer, b integer, secret text, PRIMARY KEY (a, b))"))
    rows = [(1, 1, seal(OTHER, "x")), (1, 2, seal(CURRENT, "y")), (2, 1, seal(OTHER, "z")), (2, 2, None)]
    await probe.execute(
        text("INSERT INTO check_pair VALUES (:a, :b, :s)"), [{"a": a, "b": b, "s": s} for a, b, s in rows],
    )
    outcome = await execute(
        _Joined(probe), {"K": [Target("check_pair", ("a", "b"), "secret", SCHEME)]},  # type: ignore[arg-type]
        {"check_pair.secret": set_null("n")}, clear=True, expect={"K": {"check_pair.secret": 2}},
    )
    left = {(r.a, r.b): r.secret for r in await probe.execute(text("SELECT * FROM check_pair"))}
    assert outcome["ok"] is True
    assert left[(1, 1)] is None
    assert left[(2, 1)] is None
    assert left[(1, 2)] == rows[1][2]
    assert left[(2, 2)] is None


@pytest.mark.parametrize(
    "listed",
    [
        {"THE_KEY": {LABEL: 1}},  # fewer than there are
        {"THE_KEY": {LABEL: 3}},  # more than there are
        {"THE_KEY": {LABEL: 2, "check_probe.other": 1}},  # a column that is not a target
        {"OTHER_KEY": {LABEL: 2}},  # under another key
        {},  # none listed, two there
    ],
)
async def test_a_list_that_differs_from_what_is_there_rolls_back_and_changes_nothing(
    probe: AsyncConnection, listed: dict,
) -> None:
    await _fill(probe, _mix())
    before = await _snapshot(probe)
    outcome = await _run(probe, set_null("n"), clear=True, expect=listed)
    assert await _snapshot(probe) == before
    assert outcome["ok"] is False
    assert "changed since it was listed" in outcome["error"]
    assert outcome["differs"]


async def test_a_value_that_became_unreadable_after_the_list_is_not_cleared_unlisted(
    probe: AsyncConnection,
) -> None:
    await _fill(probe, _mix())
    listed = (await _run(probe, set_null("n")))["unreadable"]
    await probe.execute(text("UPDATE check_probe SET secret = :s WHERE id = 1"), {"s": seal(OTHER, "late")})
    before = await _snapshot(probe)
    outcome = await _run(probe, set_null("n"), clear=True, expect=listed)
    assert await _snapshot(probe) == before
    assert outcome["ok"] is False
    assert outcome["differs"] == {LABEL: {"listed": 2, "now": 3}}


async def test_a_column_with_no_safe_clearing_is_reported_and_refused(probe: AsyncConnection) -> None:
    await _fill(probe, _mix())
    before = await _snapshot(probe)
    listed = await _run(probe, cannot("Nothing safe to put there."))
    refused = await _run(probe, cannot("Nothing safe to put there."), clear=True, expect={"THE_KEY": {LABEL: 2}})
    assert await _snapshot(probe) == before
    assert listed["cannot_clear"] == {LABEL: "Nothing safe to put there."}
    assert listed["unreadable"] == {"THE_KEY": {LABEL: 2}}
    assert refused["ok"] is False
    assert "cannot be cleared" in refused["error"]


async def test_the_arguments_are_checked(probe: AsyncConnection) -> None:
    await _fill(probe, _mix())
    before = await _snapshot(probe)
    assert (await _run(probe, set_null("n"), clear=True))["ok"] is False
    assert (await _run(probe, set_null("n"), expect={}))["ok"] is False
    for bad in ([], {"K": []}, {"K": {LABEL: "2"}}, {"K": {LABEL: -1}}, {"K": {LABEL: True}}):
        assert (await _run(probe, set_null("n"), clear=True, expect=bad))["ok"] is False
    assert await _snapshot(probe) == before


async def test_no_value_and_no_key_appears_in_any_output(probe: AsyncConnection) -> None:
    rows = _mix()
    await _fill(probe, rows)
    listed = await _run(probe, set_null("n"))
    bad = await _run(probe, set_null("n"), clear=True, expect={"THE_KEY": {LABEL: 9}})
    done = await _run(probe, set_null("n"), clear=True, expect={"THE_KEY": {LABEL: 2}})
    shown = json.dumps([listed, bad, done])
    for secret in (CURRENT, PREVIOUS, OTHER, "left from another install", "opens with the current key"):
        assert secret not in shown
    for value in rows.values():
        if value:
            assert value not in shown


# ── the command ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("field", "name", "bad"),
    [
        ("settings_master_key", ENV_KEY, ""),
        ("settings_master_key", ENV_KEY, "openbao:secret/faden/master"),
        ("settings_master_key_previous", f"{ENV_KEY}_PREVIOUS", "openbao:secret/faden/old"),
    ],
)
async def test_a_key_that_is_empty_or_a_placeholder_is_refused_before_anything_is_read(
    monkeypatch: pytest.MonkeyPatch, field: str, name: str, bad: str,
) -> None:
    monkeypatch.setattr(settings, "settings_master_key", CURRENT)
    monkeypatch.setattr(settings, field, bad)
    for outcome in (
        await clear_unreadable.run(engine=None),  # no engine: nothing may be opened
        await clear_unreadable.run(clear=True, expect={}, engine=None),
        await check_keys.run(engine=None),
    ):
        assert outcome["ok"] is False
        assert outcome["refused"] == name
        assert name in outcome["error"]
        assert "secret/faden" not in json.dumps(outcome), "the value is never printed"


def test_every_column_has_a_rule_and_none_is_left_without_one() -> None:
    found = clear_unreadable.targets(CURRENT, PREVIOUS)
    owned = {t.label for t in found if not t.optional}
    assert owned == set(clear_unreadable.RULES), "a sealed column needs a rule in RULES (and only those)"
    assert all(rule.kind != "cannot" for rule in clear_unreadable.RULES.values())


async def _empty_the_sealed_tables(session: AsyncSession) -> AsyncConnection:
    # Another test's rows in this transaction-scoped database are not ours to judge.
    for table in ("system_setting_secret", "machine_certificate", "machine_ca", "machine_tls_client", "ray_cluster_ca"):
        await session.execute(text(f"DELETE FROM {table}"))  # noqa: S608 - fixed names
    await session.execute(text("UPDATE llm_providers SET api_key_encrypted = NULL"))
    await session.execute(text("DELETE FROM auth_providers"))
    return await session.connection()


def _hold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "settings_master_key", CURRENT)
    monkeypatch.setattr(settings, "settings_master_key_previous", PREVIOUS)


async def _secret(session: AsyncSession, key: str, sealed: str) -> None:
    await session.execute(
        text("INSERT INTO system_setting_secret (key, ciphertext, nonce, kek_version) VALUES (:k, :c, '', 'v1')"),
        {"k": key, "c": sealed},
    )


async def _remaining(session: AsyncSession, sql: str) -> list[Any]:
    return [tuple(r) for r in await session.execute(text(sql))]


async def test_the_secrets_the_console_stored_are_deleted_and_the_backend_starts_again(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = await _empty_the_sealed_tables(dbsession)
    _hold(monkeypatch)
    plane = InferenceControlPlane(name="Default-Ray", driver="ray", credential_ref="cp-" + str(uuid.uuid4()))
    other = InferenceControlPlane(name="Ray (kept)", driver="ray", credential_ref="cp-" + str(uuid.uuid4()))
    dbsession.add_all([plane, other])
    await dbsession.flush()
    await _secret(dbsession, "faden_backend.users_secret", seal(OTHER, "old-session-secret"))
    await _secret(dbsession, "faden_gateway.jwt_secret", seal(OTHER, "old-session-secret"))
    await _secret(dbsession, "llm_backend.hf_token", seal(PREVIOUS, "hf_kept"))
    await _secret(dbsession, "tls.edge.key_pem", seal(OTHER, "pem"))
    await _secret(dbsession, "shared.redis.password", "typed as plain text")
    await _secret(dbsession, f"inference.ray_cluster_token/{plane.credential_ref}", seal(OTHER, "token"))
    await _secret(dbsession, f"inference.ray_cluster_token/{other.credential_ref}", seal(CURRENT, "token"))
    other_ref = other.credential_ref
    engine = _Joined(connection)

    # Before: the backend would stop (an undecryptable users_secret), as it must.
    app = SimpleNamespace(state=SimpleNamespace(db_session_factory=lambda: _Session(dbsession)))
    with pytest.raises(RuntimeError, match="faden_backend.users_secret"):
        await lifespan._seed_secrets(app)  # type: ignore[arg-type]

    listed = await clear_unreadable.run(engine=engine)  # type: ignore[arg-type]
    assert listed["unreadable"] == {ENV_KEY: {"system_setting_secret.ciphertext": 4}}
    cleared = await clear_unreadable.run(clear=True, expect=listed["unreadable"], engine=engine)  # type: ignore[arg-type]
    assert cleared == {"ok": True, "cleared": listed["unreadable"]}

    keys = [r[0] for r in await _remaining(dbsession, "SELECT key FROM system_setting_secret ORDER BY key")]
    assert keys == [
        "inference.ray_cluster_token/" + other_ref, "llm_backend.hf_token", "shared.redis.password",
    ], "what opens and the plain text stay"
    refs = dict(await _remaining(dbsession, "SELECT name, credential_ref FROM inference_control_planes"))
    assert refs["Default-Ray"] is None, "the control plane no longer points at a token that is gone"
    assert refs["Ray (kept)"] == other_ref

    # After: the backend starts and makes the sign-in secret again.
    monkeypatch.setattr(settings, "users_secret", "")
    await lifespan._seed_secrets(app)  # type: ignore[arg-type]
    assert settings.users_secret
    both = await _remaining(
        dbsession, "SELECT key FROM system_setting_secret WHERE key IN ('faden_backend.users_secret', 'faden_gateway.jwt_secret')",
    )
    assert len(both) == 2
    assert (await check_keys.run(engine=engine))["ok"] is True  # type: ignore[arg-type]


class _Session:
    """What ``app.state.db_session_factory()`` gives: the test's own session, which it must not close."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(self, *exc: object) -> None:
        return None


async def test_a_provider_key_no_key_opens_is_set_to_null_and_the_one_that_opens_stays(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = await _empty_the_sealed_tables(dbsession)
    _hold(monkeypatch)
    lost = LLMProvider(name="lost", type=ProviderType.VLLM, api_key_encrypted=seal(OTHER, "sk-lost"))
    kept = LLMProvider(name="kept", type=ProviderType.VLLM, api_key_encrypted=seal(PREVIOUS, "sk-kept"))
    dbsession.add_all([lost, kept])
    await dbsession.flush()
    kept_value = kept.api_key_encrypted
    outcome = await clear_unreadable.run(
        clear=True, expect={ENV_KEY: {"llm_providers.api_key_encrypted": 1}}, engine=_Joined(connection),  # type: ignore[arg-type]
    )
    assert outcome["ok"] is True
    rows = dict(await _remaining(dbsession, "SELECT name, api_key_encrypted FROM llm_providers"))
    assert rows["lost"] is None
    assert rows["kept"] == kept_value
    assert "sk-lost" not in json.dumps(outcome)


async def test_an_unreadable_machine_ca_is_deleted_with_what_hangs_from_it_and_the_backend_makes_a_new_one(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = await _empty_the_sealed_tables(dbsession)
    _hold(monkeypatch)
    now = datetime.now(UTC)
    ca = MachineCA(
        id=uuid.uuid4(), cert_pem="pem", key_sealed=auth.seal(b"key", OTHER, auth.KEY_PURPOSE_CA),
        fingerprint_sha256="a" * 64, not_after=now + timedelta(days=300), issuing_from=now - timedelta(days=1),
    )
    node = InfraNode(agent_id="agent-ca", host="10.0.0.9")
    dbsession.add_all([ca, node])
    await dbsession.flush()
    dbsession.add_all([
        # readable, but it hangs from the CA that goes
        MachineTlsClient(
            name=auth.GATEWAY_CLIENT, cert_pem="pem", key_sealed=auth.seal(b"key", CURRENT, auth.KEY_PURPOSE_CLIENT),
            not_after=now + timedelta(days=30), ca_id=ca.id,
        ),
        MachineCertificate(
            node_id=node.id, serial="01", names_json=["10.0.0.9"], not_after=now + timedelta(days=30), ca_id=ca.id,
        ),
    ])
    await dbsession.flush()
    engine = _Joined(connection)

    listed = await clear_unreadable.run(engine=engine)  # type: ignore[arg-type]
    assert listed["unreadable"] == {ENV_KEY: {"machine_ca.key_sealed": 1}}
    outcome = await clear_unreadable.run(clear=True, expect=listed["unreadable"], engine=engine)  # type: ignore[arg-type]
    assert outcome["ok"] is True, outcome
    assert await _remaining(dbsession, "SELECT count(*) FROM machine_ca") == [(0,)]
    assert await _remaining(dbsession, "SELECT count(*) FROM machine_tls_client") == [(0,)]
    assert await _remaining(dbsession, "SELECT count(*) FROM machine_certificate") == [(0,)]

    made = await store.maintain(dbsession, CURRENT)  # what the backend does at its start
    assert made.created is True
    assert made.gateway_renewed is True
    assert (await check_keys.run(engine=engine))["ok"] is True  # type: ignore[arg-type]
    assert await _remaining(dbsession, "SELECT reason FROM machine_ca") == [("first",)]


async def test_an_unreadable_gateway_client_key_is_deleted_and_issued_again(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = await _empty_the_sealed_tables(dbsession)
    _hold(monkeypatch)
    await store.maintain(dbsession, CURRENT)
    await dbsession.execute(
        text("UPDATE machine_tls_client SET key_sealed = :s"),
        {"s": auth.seal(b"key", OTHER, auth.KEY_PURPOSE_CLIENT)},
    )
    engine = _Joined(connection)
    listed = await clear_unreadable.run(engine=engine)  # type: ignore[arg-type]
    assert listed["unreadable"] == {ENV_KEY: {"machine_tls_client.key_sealed": 1}}
    assert (await clear_unreadable.run(clear=True, expect=listed["unreadable"], engine=engine))["ok"] is True  # type: ignore[arg-type]
    assert await _remaining(dbsession, "SELECT count(*) FROM machine_tls_client") == [(0,)]
    assert await _remaining(dbsession, "SELECT count(*) FROM machine_ca") == [(1,)], "the CA stays"
    assert (await store.maintain(dbsession, CURRENT)).gateway_renewed is True
    assert (await check_keys.run(engine=engine))["ok"] is True  # type: ignore[arg-type]


async def test_an_unreadable_ray_ca_is_deleted_and_the_next_node_gets_a_new_one(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = await _empty_the_sealed_tables(dbsession)
    _hold(monkeypatch)
    plane = InferenceControlPlane(name="CP", driver="ray")
    dbsession.add(plane)
    await dbsession.flush()
    env = InferenceEnvironment(control_plane_id=plane.id, name="ray-env")
    dbsession.add(env)
    await dbsession.flush()
    now = datetime.now(UTC)
    dbsession.add(RayClusterCA(
        environment_id=env.id, cert_pem="pem", key_sealed=auth.seal(b"key", OTHER, ray_ca.KEY_PURPOSE),
        not_after=now + timedelta(days=3000),
    ))
    await dbsession.flush()
    engine = _Joined(connection)
    listed = await clear_unreadable.run(engine=engine)  # type: ignore[arg-type]
    assert listed["unreadable"] == {ENV_KEY: {"ray_cluster_ca.key_sealed": 1}}
    assert (await clear_unreadable.run(clear=True, expect=listed["unreadable"], engine=engine))["ok"] is True  # type: ignore[arg-type]
    assert await _remaining(dbsession, "SELECT count(*) FROM ray_cluster_ca") == [(0,)]
    assert await _remaining(dbsession, "SELECT count(*) FROM inference_environments") == [(1,)], "the cluster stays"
    await ray_ca._ensure_ca(dbsession, CURRENT, env.id, now)
    assert (await check_keys.run(engine=engine))["ok"] is True  # type: ignore[arg-type]


async def test_the_sign_in_providers_column_is_counted_as_optional_and_never_cleared(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = await _empty_the_sealed_tables(dbsession)
    _hold(monkeypatch)
    await dbsession.execute(
        text(
            "INSERT INTO auth_providers (id, name, provider_type, client_id, client_secret_encrypted) "
            "VALUES (:i, 'sso', 'oidc', 'cid', :s)",
        ),
        {"i": uuid.uuid4(), "s": seal(OTHER, "client-secret")},
    )
    engine = _Joined(connection)
    listed = await clear_unreadable.run(engine=engine)  # type: ignore[arg-type]
    assert listed["optional"] == {"auth_providers.client_secret_encrypted": 1}
    assert listed["unreadable"] == {}
    outcome = await clear_unreadable.run(clear=True, expect={}, engine=engine)  # type: ignore[arg-type]
    assert outcome == {"ok": True, "cleared": {}}
    assert await _remaining(dbsession, "SELECT count(*) FROM auth_providers") == [(1,)]
    assert "client-secret" not in json.dumps(listed)


async def test_an_older_schema_is_not_checked_and_an_empty_database_passes(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = await _empty_the_sealed_tables(dbsession)
    _hold(monkeypatch)
    engine = _Joined(connection)
    await dbsession.execute(text("DROP TABLE ray_cluster_ca"))
    older = await check_keys.run(engine=engine)  # type: ignore[arg-type]
    assert older["ok"] is True
    assert older["keys"][ENV_KEY]["not_checked"] == ["ray_cluster_ca.key_sealed"]
    listed = await clear_unreadable.run(engine=engine)  # type: ignore[arg-type]
    assert listed["not_checked"] == ["ray_cluster_ca.key_sealed"]
    # No table of the sealed columns at all: a database nothing has migrated yet.
    for table in ("system_setting_secret", "llm_providers", "machine_certificate", "machine_tls_client", "machine_ca", "auth_providers"):
        await dbsession.execute(text(f"DROP TABLE IF EXISTS {table} CASCADE"))  # noqa: S608 - fixed names
    empty = await check_keys.run(engine=engine)  # type: ignore[arg-type]
    assert empty["ok"] is True
    assert empty["keys"][ENV_KEY]["failed"] == []
    assert len(empty["keys"][ENV_KEY]["not_checked"]) == 6
    assert (await clear_unreadable.run(engine=engine))["unreadable"] == {}  # type: ignore[arg-type]
    assert (await clear_unreadable.run(clear=True, expect={}, engine=engine))["ok"] is True  # type: ignore[arg-type]


def test_main_prints_one_json_line_last_and_exits_1_when_not_ok(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(settings, "settings_master_key", "")
    assert clear_unreadable.main([]) == 1
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(last)["ok"] is False


@pytest.mark.parametrize("argv", [["--clear"], ["--expect", "{}"], ["--clear", "--expect", "{not json"], ["--nope"]])
def test_main_turns_a_wrong_command_line_into_the_json_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], argv: list[str],
) -> None:
    _hold(monkeypatch)
    assert clear_unreadable.main(argv) == 1
    outcome = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert outcome["ok"] is False
    assert outcome["error"]


def test_main_turns_any_exception_into_the_json_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    async def boom(**kwargs: Any) -> dict:
        raise ConnectionRefusedError("no database")

    monkeypatch.setattr(clear_unreadable, "run", boom)
    assert clear_unreadable.main([]) == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1]) == {
        "ok": False, "error": "ConnectionRefusedError: no database",
    }


async def test_a_clear_whose_container_is_removed_before_it_commits_leaves_every_row_as_it_was(
    _engine: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI removes a throwaway container it no longer waits for (a timeout, Ctrl-C): `docker rm -f`.

    The tool's connection to PostgreSQL ends with it, before its transaction commits, and PostgreSQL rolls back
    what it had cleared. Here the clearing is held after its updates and before its commit, and its server
    session is ended as a removed container's would be.
    """
    import asyncio  # noqa: PLC0415
    from contextlib import suppress  # noqa: PLC0415

    from sqlalchemy.ext.asyncio import create_async_engine  # noqa: PLC0415

    from faden_backend.tools import key_check as shared  # noqa: PLC0415

    table = "removed_clear_probe"
    async with _engine.begin() as conn:
        await conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
        await conn.execute(text(f"CREATE TABLE {table} (id integer PRIMARY KEY, secret text)"))
        await conn.execute(
            text(f"INSERT INTO {table} (id, secret) VALUES (:i, :s)"), [{"i": k, "s": v} for k, v in _mix().items()],
        )

    async def rows() -> list[tuple[int, str | None]]:
        async with _engine.connect() as conn:
            return [(r.id, r.secret) for r in await conn.execute(text(f"SELECT id, secret FROM {table} ORDER BY id"))]

    before = await rows()
    held = asyncio.Event()
    session: dict[str, int] = {}

    async def hold_before_the_commit(conn: AsyncConnection, scans: Any) -> None:
        session["pid"] = (await conn.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        session["null_inside"] = (
            await conn.execute(text(f"SELECT count(*) FROM {table} WHERE secret IS NULL"))
        ).scalar_one()
        held.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(shared, "_verify", hold_before_the_commit)
    container = create_async_engine(str(settings.db_url))  # its own connection, as the container has
    target = Target(table, ("id",), "secret", SCHEME)
    job = asyncio.create_task(execute(
        container, {ENV_KEY: [target]}, {f"{table}.secret": set_null("Sets it to NULL.")},
        clear=True, expect={ENV_KEY: {f"{table}.secret": 2}},
    ))
    try:
        await asyncio.wait_for(held.wait(), 30)
        async with _engine.connect() as conn:
            await conn.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": session["pid"]})
        job.cancel()
        with suppress(BaseException):
            await job
        await container.dispose()

        assert session["null_inside"] == 3, "inside its transaction the two unreadable values were cleared"
        assert await rows() == before, "the two values it had cleared are back: nothing was committed"
    finally:
        async with _engine.begin() as conn:
            await conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
