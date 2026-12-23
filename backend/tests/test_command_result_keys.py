"""No text watermark key in what a machine answers, as stored or shown (ASVS 5.0 V8.2.2, V14.2.6).

A cluster's description (``DESCRIBE_RAY_CLUSTER``) lists each app's engine settings as Serve runs them,
the installation's text watermark key included, and its check of a candidate lists where the two
differ, values included. The machine compares the full settings (``agent/faden_agent/ray/inspect.py``);
the backend takes the key out before it stores the answer or shows it, to any role, and a takeover
never keeps it in a deployment's spec. The clean-up revision does the same for rows stored before.
"""

from __future__ import annotations

import copy
import importlib.util
import logging
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.models.inference import InferenceDeployment
from faden_backend.db.models.node_control import InfraNode, InfraNodeEvent, NodeCommandType
from faden_backend.services.inference import engine_guard, takeover, wakeup
from faden_backend.services.inference.drivers.ray.compiler import compile_deployment
from faden_backend.services.nodes import payload_secrets
from faden_backend.services.nodes.service import NodeControlService
from tests.test_inference_takeover import APP, RUNNING, STRAY, _doc, _machine, _managed_pair, _stray_app

pytestmark = pytest.mark.anyio

#: The installation's key, as a machine running one of its models answers with it.
KEY = 8314559120734552031
#: Another key: what a candidate, or another installation's model, carries.
OTHER = 5927368211905548113
_MARK = {"algorithm": "gumbel", "context_width": 4}
_PATH = "llm_configs.0.engine_kwargs.watermark_config"
OTHER_APP = "faden-0b5c2e4e-6f0f-4c55-9a43-2d6c8b1f7a10"


@pytest.fixture(autouse=True)
def _reconciler_left_asleep() -> Iterator[None]:
    """A takeover wakes the reconciler when it commits; the next test starts with it asleep.

    The wake-up is kept per event loop, by the loop's id, and a later test's loop can get the same id.
    """
    yield
    wakeup._events.clear()  # noqa: SLF001 - no wake-up left for the next test


def _keys_in(value: Any) -> list[int]:
    return [key for key in (KEY, OTHER) if str(key) in str(value)]


def _service(dbsession: AsyncSession) -> NodeControlService:
    return NodeControlService(NodeControlDAO(dbsession), pepper="p", enrollment_ttl_minutes=10,
                              default_command_timeout_sec=60)


async def _node(dbsession: AsyncSession) -> InfraNode:
    node = InfraNode(agent_id=f"a-{uuid.uuid4().hex[:6]}", host="10.0.0.1", status="healthy")
    dbsession.add(node)
    await dbsession.commit()
    return node


def _answer() -> dict[str, Any]:
    """What the head answers to a check: one app runs another key, the other none."""
    engine = {"tool_call_parser": "hermes", "watermark_config": {**_MARK, "key": KEY}}
    return {
        "attached": True,
        "apps": [
            {"name": APP, "llm_configs": [{"engine_kwargs": engine}], "verify": {"equal": False, "diff": [
                {"path": f"{_PATH}.key", "running": KEY, "candidate": OTHER},
                {"path": "llm_configs.0.engine_kwargs.tool_call_parser", "running": "hermes", "candidate": "x"},
            ]}},
            {"name": OTHER_APP, "llm_configs": [{"engine_kwargs": {"tool_call_parser": "hermes"}}],
             "verify": {"equal": False, "diff": [
                 {"path": _PATH, "running": None, "candidate": {**_MARK, "key": OTHER}},
             ]}},
        ],
    }


# ── What is stored and shown ────────────────────────────────────────


async def test_a_described_cluster_is_stored_and_shown_without_the_key(dbsession: AsyncSession) -> None:
    node = await _node(dbsession)
    service = _service(dbsession)
    candidate = {"llm_configs": [{"engine_kwargs": {"watermark_config": {**_MARK, "key": OTHER}}}]}
    command = await service.issue_command(
        node_id=node.id, command_type=NodeCommandType.DESCRIBE_RAY_CLUSTER.value,
        payload={"verify": {APP: candidate}}, issued_by=None, correlation_id=None, timeout_sec=60,
        idempotency_key=uuid.uuid4().hex,
    )
    await dbsession.commit()

    await service.record_command_result(node_id=node.id, command_id=command.id, payload={
        "success": True, "result": {**_answer(), "cluster_token": "plain-secret"}})
    await dbsession.commit()

    dao = NodeControlDAO(dbsession)
    stored = await dao.get_command(command.id)
    assert stored is not None
    events = [e.payload_json for e in await dao.list_command_events(command_id=command.id)]
    shown = service.serialize_command(stored)
    timeline = await service.get_command_timeline(command_id=command.id)
    for where, value in {"result": stored.result_json, "events": events, "command page": shown,
                         "timeline": timeline}.items():
        assert _keys_in(value) == [], f"no key in the {where}"

    ours, theirs = stored.result_json["apps"]
    assert ours["llm_configs"][0]["engine_kwargs"] == {"tool_call_parser": "hermes", "watermark_config": _MARK}
    assert ours["verify"] == {"equal": False, "diff": [
        {"path": f"{_PATH}.key", "running": "hidden", "candidate": "hidden"},
        {"path": "llm_configs.0.engine_kwargs.tool_call_parser", "running": "hermes", "candidate": "x"},
    ]}, "the keys differ, and the check still says so"
    assert theirs["verify"] == {"equal": False, "diff": [{"path": _PATH, "running": None, "candidate": _MARK}]}
    assert "cluster_token" not in stored.result_json and stored.result_json["cluster_token_sealed"], (
        "the cluster token is still sealed")


async def test_a_result_stored_before_is_shown_without_the_key(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows written by an earlier release are left to the clean-up revision; no view shows their key."""
    _keys_on(monkeypatch, {1: KEY, 2: OTHER})
    node = await _node(dbsession)
    dao = NodeControlDAO(dbsession)
    command = await dao.create_command(
        node_id=node.id, command_type=NodeCommandType.DESCRIBE_RAY_CLUSTER.value, payload_json={},
        idempotency_key=uuid.uuid4().hex, issued_by=None, correlation_id=None, timeout_sec=60,
    )
    command.result_json = _answer()
    command.error_message = f"Serve said: key {KEY} refused"
    await dao.append_command_event(command_id=command.id, phase="result", message=f"Serve said: {_TAIL}",
                                   payload_json={"success": True, "result": _answer()})
    await dbsession.commit()
    assert _keys_in(command.result_json) == [KEY, OTHER], "stored as an earlier release stored it"

    service = _service(dbsession)
    assert _keys_in(service.serialize_command(command)) == []
    assert service.serialize_command(command)["error_message"] == "Serve said: key hidden refused"
    timeline = await service.get_command_timeline(command_id=command.id)
    assert _keys_in(timeline) == [] and str(KEY)[6:] not in str(timeline), "no key, nor a piece of one"


async def test_acks_progress_and_machine_events_are_stored_without_the_key(dbsession: AsyncSession) -> None:
    node = await _node(dbsession)
    service = _service(dbsession)
    dao = NodeControlDAO(dbsession)
    command = await dao.create_command(
        node_id=node.id, command_type=NodeCommandType.DESCRIBE_RAY_CLUSTER.value, payload_json={},
        idempotency_key=uuid.uuid4().hex, issued_by=None, correlation_id=None, timeout_sec=60,
    )
    await dbsession.commit()
    engine = {"engine_kwargs": {"watermark_config": {**_MARK, "key": KEY}}}

    await service.record_command_ack(node_id=node.id, command_id=command.id, payload={"message": "ok", **engine})
    await service.record_command_progress(node_id=node.id, command_id=command.id,
                                          payload={"message": "reading", **engine})
    await service.record_node_events(node_id=node.id, events=[{"event_type": "agent.note", **engine}])
    await dbsession.commit()

    events = [e.payload_json for e in await dao.list_command_events(command_id=command.id)]
    assert [e for e in events if e and "engine_kwargs" in e] == [
        {"message": "ok", "engine_kwargs": {"watermark_config": _MARK}},
        {"message": "reading", "engine_kwargs": {"watermark_config": _MARK}},
    ]
    rows = (await dbsession.execute(select(InfraNodeEvent).where(InfraNodeEvent.node_id == node.id))).scalars()
    assert [r.payload_json for r in rows] == [{"event_type": "agent.note", "engine_kwargs": {"watermark_config": _MARK}}]


#: What a machine quotes when a command's output was cut: the end of the key, and the start of one.
_TAIL = f'inspection produced no result (exit 1): {str(KEY)[6:]}}}}}, "max_model_len": 4096'
_HEAD = f'Serve refused the app: {{"watermark_config": {{"key": {str(KEY)[:13]}'


async def test_an_error_that_quotes_a_cut_piece_of_the_key_is_stored_and_shown_without_it(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not even part of a key: the rest of one that opens a quoted end of output, or twelve digits of one."""
    _keys_on(monkeypatch, {1: KEY})
    node = await _node(dbsession)
    service = _service(dbsession)
    described = await service.issue_command(
        node_id=node.id, command_type=NodeCommandType.DESCRIBE_RAY_CLUSTER.value, payload={},
        issued_by=None, correlation_id=None, timeout_sec=60, idempotency_key=uuid.uuid4().hex,
    )
    failed = await service.issue_command(
        node_id=node.id, command_type=NodeCommandType.RUN_SERVE_APP.value, payload={},
        issued_by=None, correlation_id=None, timeout_sec=60, idempotency_key=uuid.uuid4().hex,
    )
    await service.record_command_result(node_id=node.id, command_id=described.id, payload={
        "success": True, "result": {"attached": False, "error": _TAIL, "at": "2026-12-23T17:04:00Z"}})
    await service.record_command_result(node_id=node.id, command_id=failed.id, payload={
        "success": False, "error_code": "serve_failed", "error_message": _HEAD})
    await dbsession.commit()

    dao = NodeControlDAO(dbsession)
    shown = []
    for command_id in (described.id, failed.id):
        stored = await dao.get_command(command_id)
        assert stored is not None
        shown += [stored.result_json, stored.error_message, service.serialize_command(stored),
                  [(e.message, e.payload_json) for e in await dao.list_command_events(command_id=command_id)],
                  await service.get_command_timeline(command_id=command_id)]
    for piece in (str(KEY)[6:], str(KEY)[:13]):
        assert piece not in str(shown), "no piece of the key, stored or shown"
    stored = await dao.get_command(described.id)
    assert stored is not None
    assert stored.result_json == {"attached": False, "at": "2026-12-23T17:04:00Z",
                                  "error": 'inspection produced no result (exit 1): hidden}}, "max_model_len": 4096'}
    assert (await dao.get_command(failed.id)).error_message == (  # type: ignore[union-attr]
        'Serve refused the app: {"watermark_config": {"key": hidden')


async def test_a_takeover_refused_on_a_cut_piece_of_the_key_shows_none_of_it(
    dbsession: AsyncSession, head: InfraNode, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    env = await _managed_pair(dbsession, head, monkeypatch)
    _keys_on(monkeypatch, {1: KEY})
    machine = _Stored(dbsession, {"attached": False, "error": _TAIL})
    monkeypatch.setattr(takeover, "_client", lambda gateway: machine)

    with caplog.at_level(logging.DEBUG), pytest.raises(takeover.TakeoverError) as refused:
        await takeover.take_over_models(dbsession, None, environment_id=env.id, app_names=[STRAY])

    assert "hidden" in str(refused.value)
    for where, text in {"refusal": str(refused.value), "logs": caplog.text, "stored": str(machine.stored)}.items():
        assert str(KEY)[6:] not in text and not [p for p in _traces(str(KEY)) if p in text], where


def test_what_text_shows_says_nothing_about_a_key() -> None:
    """Short of a whole key, text reads the same whichever keys are installed: nothing to probe with."""
    digits = str(KEY)
    probes = [
        "a/b-" + "-".join(digits[:n] for n in range(4, 12)),
        "a/b-" + "-".join(digits[-n:] for n in range(4, 12)),
        f"pulled {digits[2:9]} of {digits[:11]} bytes at 2026-12-23T17:04:00Z on port 8000 (exit 1)",
    ]
    for text in probes:
        for value in (text, {"error": text}, {"message": text, "errors": [text]}, {"image": text}):
            assert payload_secrets.without_keys(value, (digits,)) == payload_secrets.without_keys(value, ()), text
    assert payload_secrets.without_keys({"error": f"x {digits}"}, ()) == {"error": "x hidden"}, (
        "a whole key reads hidden in free text, installed or not")
    assert payload_secrets.without_keys({"errors": ["(exit 2): 5552031 rest"], "token_error": f"t {digits[:12]}"},
                                        ()) == {"errors": ["(exit 2): hidden rest"], "token_error": "t hidden"}


def test_installed_keys_are_hidden_with_the_provenance_module_off_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A model started before keeps its key until it restarts."""
    from faden_backend.settings import settings

    monkeypatch.setattr(settings, "provenance_enabled", False)
    monkeypatch.setattr(settings, "provenance_watermark_keys", f"1:{KEY}, 2:{OTHER},bad")
    assert payload_secrets.secret_digits() == (str(KEY), str(OTHER))
    assert payload_secrets.without_keys({"n": KEY, "image": f"x{OTHER}"}) == {"n": "hidden", "image": "xhidden"}


async def test_progress_after_the_end_and_a_clusters_progress_show_no_key(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late progress message is stored without it; a cluster's progress line, stored before, is shown without it."""
    from faden_backend.db.models.node_control import NodeCommandStatus
    from faden_backend.services.inference.service import EnvironmentService
    from tests.test_environment_failure_backoff import _bound_environment

    _keys_on(monkeypatch, {1: KEY})
    node = await _node(dbsession)
    service = _service(dbsession)
    over = await service.issue_command(
        node_id=node.id, command_type=NodeCommandType.RUN_SERVE_APP.value, payload={},
        issued_by=None, correlation_id=None, timeout_sec=60, idempotency_key=uuid.uuid4().hex,
    )
    over.status = NodeCommandStatus.SUCCEEDED.value
    await service.record_command_progress(node_id=node.id, command_id=over.id,
                                          payload={"message": f"still applying, key {KEY}"})
    dao = NodeControlDAO(dbsession)
    late = [e.message for e in await dao.list_command_events(command_id=over.id) if e.phase == "late-progress"]
    assert late == ["still applying, key hidden"]

    env = await _bound_environment(dbsession)
    coming_up = await dao.create_command(
        node_id=node.id, command_type=NodeCommandType.ENSURE_RUNTIME_IMAGE.value, payload_json={},
        timeout_sec=3600, issued_by=None, correlation_id=None,
        idempotency_key=f"inference-env:{env.id}:1:ensure-image:{node.id}",
    )
    coming_up.status = NodeCommandStatus.RUNNING.value
    await dao.append_command_event(command_id=coming_up.id, phase="progress",
                                   message=f"Serve said: {_TAIL}", payload_json={"progress_pct": 40})
    await dbsession.flush()
    progress = await EnvironmentService(session=dbsession).lifecycle_progress(env.id)
    assert progress is not None and str(KEY)[6:] not in str(progress), progress
    assert progress["message"] == 'Serve said: inspection produced no result (exit 1): hidden}}, "max_model_len": 4096'


def test_a_setting_written_as_text_is_hidden_in_a_difference() -> None:
    """The engine also takes the setting as JSON text; a difference never shows one."""
    found = payload_secrets.without_keys({"diff": [
        {"path": _PATH, "running": f'{{"key": {KEY}}}', "candidate": None},
        {"path": f"{_PATH}.algorithm", "running": "gumbel", "candidate": "dual_key_gumbel"},
        {"path": f"{_PATH}.key", "running": None, "candidate": OTHER},
    ]})
    assert found == {"diff": [
        {"path": _PATH, "running": "hidden", "candidate": None},
        {"path": f"{_PATH}.algorithm", "running": "gumbel", "candidate": "dual_key_gumbel"},
        {"path": f"{_PATH}.key", "running": None, "candidate": "hidden"},
    ]}, "what differs is still said; a key never"


# ── Taking over ─────────────────────────────────────────────────────


def _marked(config: dict[str, Any], key: int) -> dict[str, Any]:
    return {**config, "engine_kwargs": {**config["engine_kwargs"], "watermark_config": {**_MARK, "key": key}}}


def test_a_taken_over_spec_holds_no_key_and_compiles_with_the_installations_own() -> None:
    recovered = takeover.recover_deployment({"name": APP, "llm_configs": [_marked(RUNNING, KEY)]})
    assert recovered is not None
    assert "watermark_config" not in recovered.spec["engine"]["config"], "as this server builds it: left out"
    assert not [name for name in engine_guard.unapproved(recovered.spec) if "watermark" in name], (
        "no setting only a superuser may change that nobody changed")
    assert _keys_in(recovered.spec) == []
    view = takeover._app_view(recovered, {"name": APP}, set())  # noqa: SLF001 - what both lists show
    assert _keys_in(view) == [], "found clusters, stray models"

    def compiled(spec: dict[str, Any]) -> dict[str, Any]:
        return compile_deployment(spec_data=spec, model_display_name="Qwen2.5-0.5B-Instruct",
                                  model_source="huggingface", hf_repo_id=recovered.hf_repo_id,
                                  watermark_key=(2, OTHER))

    args = compiled(recovered.spec)
    assert args["llm_configs"][0]["engine_kwargs"]["watermark_config"] == {**_MARK, "key": OTHER}
    with_the_running_key = copy.deepcopy(recovered.spec)
    with_the_running_key["engine"]["config"]["watermark_config"] = {**_MARK, "key": KEY}
    assert compiled(with_the_running_key) == args, "a key in the spec never reached the engine"

    tuned = {**RUNNING, "engine_kwargs": {**RUNNING["engine_kwargs"],
                                          "watermark_config": {**_MARK, "context_width": 8, "key": KEY}}}
    kept = takeover.recover_deployment({"name": APP, "llm_configs": [tuned]})
    assert kept is not None
    assert kept.spec["engine"]["config"]["watermark_config"] == {**_MARK, "context_width": 8}, (
        "a setting someone changed stays, without the key, for a superuser to approve")


class _Stored:
    """The head machine as the Ray client sees it: the agent's answer, as the backend stored it.

    Its check compares the watermark setting as ``inspect.py`` does, on the full values: dicts field
    by field, anything else whole. The rest is taken to match.
    """

    def __init__(self, dbsession: AsyncSession, doc: dict[str, Any]) -> None:
        self.dbsession, self.doc = dbsession, doc
        self.sent: list[dict[str, Any]] = []
        self.stored: list[dict[str, Any]] = []

    @staticmethod
    def _walk(a: Any, b: Any, path: str, diff: list[dict[str, Any]]) -> None:
        if isinstance(a, dict) and isinstance(b, dict):
            for name in sorted(set(a) | set(b)):
                _Stored._walk(a.get(name), b.get(name), f"{path}.{name}", diff)
        elif a != b:
            diff.append({"path": path, "running": a, "candidate": b})

    async def describe_cluster(self, *, node_id: Any, verify: dict | None = None,
                               hand_over_token: bool = False, budget_sec: float | None = None) -> dict[str, Any]:
        answer = copy.deepcopy(self.doc)
        if verify:
            self.sent.append(copy.deepcopy(verify))
            for app in answer["apps"]:
                if app["name"] in verify:
                    diff: list[dict[str, Any]] = []
                    self._walk(app["llm_configs"][0]["engine_kwargs"].get("watermark_config"),
                               verify[app["name"]]["llm_configs"][0]["engine_kwargs"].get("watermark_config"),
                               _PATH, diff)
                    app["verify"] = {"equal": not diff, "diff": diff}
        service = _service(self.dbsession)
        command = await service.issue_command(
            node_id=node_id, command_type=NodeCommandType.DESCRIBE_RAY_CLUSTER.value,
            payload={"verify": verify} if verify else {}, issued_by=None, correlation_id=None,
            timeout_sec=60, idempotency_key=uuid.uuid4().hex,
        )
        await service.record_command_result(node_id=node_id, command_id=command.id,
                                            payload={"success": True, "result": answer})
        stored = await NodeControlDAO(self.dbsession).get_command(command.id)
        assert stored is not None
        self.stored.append(copy.deepcopy(stored.result_json))
        return stored.result_json


def _stray(key: int | None) -> dict[str, Any]:
    app = _stray_app()
    if key is not None:
        app["llm_configs"] = [_marked(app["llm_configs"][0], key)]
    return _doc(apps=[*_doc()["apps"], app])


@pytest.fixture()
async def head(dbsession: AsyncSession) -> InfraNode:
    head = _machine("gpu-01", "192.0.2.71", "10.100.0.2", "10.100.1.2")
    worker = _machine("gpu-02", "192.0.2.49", "10.100.0.1", "10.100.1.1")
    dbsession.add_all([head, worker])
    await dbsession.commit()
    return head


def _keys_on(monkeypatch: pytest.MonkeyPatch, versions: dict[int, int]) -> None:
    """The provenance module on with these watermark keys, on a runtime that has the watermark."""
    from faden_backend.services.provenance import watermark
    from faden_backend.settings import settings

    monkeypatch.setattr(settings, "provenance_enabled", True)
    monkeypatch.setattr(settings, "provenance_watermark_keys", ",".join(f"{v}:{k}" for v, k in versions.items()))
    monkeypatch.setattr(watermark, "runtime_has_it", lambda version: True)


def _traces(*secrets: str) -> set[str]:
    """Every piece of eight characters of each secret: no prefix, suffix or middle of one may show."""
    return {s[i:i + 8] for s in secrets for i in range(len(s) - 7)}


async def _reconciled(dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch, app: str) -> tuple[Any, list[str]]:
    """The deployment of *app* after one reconcile pass, and the commands that pass issued."""
    from faden_backend.services.inference.drivers.ray.client import _parse_serve_status
    from faden_backend.services.inference.drivers.ray.deployment import RayDeploymentManager
    from tests.test_inference_deployment_preparation import _FakeNodeControlService, _make_serve_status

    dep = await dbsession.get(InferenceDeployment, uuid.UUID(app.removeprefix("faden-")))
    assert dep is not None
    manager = RayDeploymentManager()

    async def serving(*args: Any, **kwargs: Any) -> Any:
        return _parse_serve_status(_make_serve_status(app, status="RUNNING", ready=1))

    monkeypatch.setattr(manager, "_probe_serve", serving)
    control = _FakeNodeControlService()
    await manager.reconcile_deployment(dbsession, dep, node_control=control)
    return dep, [c["command_type"] for c in control.issued]


@pytest.mark.parametrize("key", [KEY, OTHER], ids=["this-installations", "another"])
async def test_with_the_watermark_off_a_model_with_a_key_is_refused_as_before(
    dbsession: AsyncSession, head: InfraNode, monkeypatch: pytest.MonkeyPatch, key: int,
) -> None:
    """Without the provenance module's keys the check carries no key, so a model running with one differs."""
    env = await _managed_pair(dbsession, head, monkeypatch)
    machine = _Stored(dbsession, _stray(key))
    monkeypatch.setattr(takeover, "_client", lambda gateway: machine)

    listed = await takeover.stray_models(dbsession, None, env.id)
    assert [m["app_name"] for m in listed["models"]] == [STRAY] and _keys_in(listed) == []
    with pytest.raises(takeover.TakeoverError, match=r"would restart Qwen3-0\.6B") as refused:
        await takeover.take_over_models(dbsession, None, environment_id=env.id, app_names=[STRAY])

    assert _keys_in(str(refused.value)) == [] and "watermark_config" in str(refused.value), str(refused.value)
    assert _keys_in(machine.stored) == [], "the answers were stored without it"
    assert "watermark_config" not in str(machine.sent[-1]), "the check carries no key"
    assert await dbsession.get(InferenceDeployment, uuid.UUID(STRAY.removeprefix("faden-"))) is None


async def test_with_the_watermark_off_a_model_without_a_key_is_taken_over_as_before(
    dbsession: AsyncSession, head: InfraNode, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = await _managed_pair(dbsession, head, monkeypatch)
    monkeypatch.setattr(takeover, "_client", lambda gateway: _Stored(dbsession, _stray(None)))
    await takeover.take_over_models(dbsession, None, environment_id=env.id, app_names=[STRAY])

    dep, issued = await _reconciled(dbsession, monkeypatch, STRAY)
    assert dep.observed_status_json["applied_watermark"] is None
    assert NodeCommandType.RUN_SERVE_APP.value not in issued, issued


@pytest.mark.parametrize("key", [OTHER, None], ids=["another-key", "no-key"])
async def test_with_the_watermark_on_a_model_with_another_key_or_none_is_refused_and_nothing_shows_ours(
    dbsession: AsyncSession, head: InfraNode, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    key: int | None,
) -> None:
    """Refused before anything is recorded or routed; the refusal, the logs and the stored answers show no key."""
    env = await _managed_pair(dbsession, head, monkeypatch)
    _keys_on(monkeypatch, {1: KEY})
    machine = _Stored(dbsession, _stray(key))
    monkeypatch.setattr(takeover, "_client", lambda gateway: machine)

    with caplog.at_level(logging.DEBUG), pytest.raises(takeover.TakeoverError, match=r"would restart Qwen3-0\.6B") as refused:
        await takeover.take_over_models(dbsession, None, environment_id=env.id, app_names=[STRAY])

    assert await dbsession.get(InferenceDeployment, uuid.UUID(STRAY.removeprefix("faden-"))) is None
    candidate = machine.sent[-1][STRAY]
    assert candidate["llm_configs"][0]["engine_kwargs"]["watermark_config"] == {**_MARK, "key": KEY}, (
        "the check carries the key this server would start it with")
    hidden = _traces(str(KEY), str(OTHER), takeover.config_hash(candidate))
    for where, text in {"refusal": str(refused.value), "logs": caplog.text, "stored": str(machine.stored)}.items():
        assert [piece for piece in hidden if piece in text] == [], f"no piece of a key or its digest in the {where}"
    assert "watermark_config" in str(refused.value), "it says where the difference is"


async def test_with_the_watermark_on_a_model_with_our_current_key_is_taken_over_without_a_restart(
    dbsession: AsyncSession, head: InfraNode, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    env = await _managed_pair(dbsession, head, monkeypatch)
    _keys_on(monkeypatch, {1: OTHER, 2: KEY})
    machine = _Stored(dbsession, _stray(KEY))
    monkeypatch.setattr(takeover, "_client", lambda gateway: machine)
    with caplog.at_level(logging.DEBUG):
        await takeover.take_over_models(dbsession, None, environment_id=env.id, app_names=[STRAY])
        dep, issued = await _reconciled(dbsession, monkeypatch, STRAY)

    assert len(machine.sent) == 1, "checked once, with the current version"
    assert dep.observed_status_json["applied_watermark"]["key_version"] == 2
    assert _keys_in(dep.spec_json) == []
    assert NodeCommandType.RUN_SERVE_APP.value not in issued, issued
    digest = dep.observed_status_json["applied_config_hash"]
    hidden = _traces(str(KEY), str(OTHER), digest)
    for where, text in {"logs": caplog.text, "stored": str(machine.stored)}.items():
        assert [piece for piece in hidden if piece in text] == [], f"no piece of a key or its digest in the {where}"


async def test_with_the_watermark_on_a_model_with_an_older_kept_key_is_taken_over_and_keeps_it(
    dbsession: AsyncSession, head: InfraNode, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reconciler keeps the key version a deployment was applied with; so does a takeover."""
    env = await _managed_pair(dbsession, head, monkeypatch)
    _keys_on(monkeypatch, {1: KEY, 2: OTHER})
    machine = _Stored(dbsession, _stray(KEY))
    monkeypatch.setattr(takeover, "_client", lambda gateway: machine)
    await takeover.take_over_models(dbsession, None, environment_id=env.id, app_names=[STRAY])

    assert len(machine.sent) == 2, "the current version differs in the key alone, so the older one is checked"
    dep, issued = await _reconciled(dbsession, monkeypatch, STRAY)
    assert dep.observed_status_json["applied_watermark"]["key_version"] == 1
    assert NodeCommandType.RUN_SERVE_APP.value not in issued, issued


async def test_a_whole_cluster_with_another_key_is_not_taken_over(
    dbsession: AsyncSession, head: InfraNode, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from faden_backend.db.models.inference import InferenceEnvironment

    _keys_on(monkeypatch, {1: KEY})
    doc = _doc()
    doc["apps"][0]["llm_configs"] = [_marked(doc["apps"][0]["llm_configs"][0], OTHER)]
    machine = _Stored(dbsession, {**doc, "cluster_token": "cluster-tok3n"})
    monkeypatch.setattr(takeover, "_client", lambda gateway: machine)
    with pytest.raises(takeover.TakeoverError, match="would restart") as refused:
        await takeover.take_over(dbsession, None, node_id=head.id, name="dgx-pair")
    assert _keys_in(str(refused.value)) == []
    assert (await dbsession.execute(
        select(InferenceEnvironment).where(InferenceEnvironment.name == "dgx-pair"))).scalar_one_or_none() is None


async def test_a_whole_cluster_with_our_key_is_taken_over_without_a_restart(
    dbsession: AsyncSession, head: InfraNode, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check carries the key the head's runtime would start the model with."""
    _keys_on(monkeypatch, {1: KEY})
    doc = _doc()
    doc["apps"][0]["llm_configs"] = [_marked(doc["apps"][0]["llm_configs"][0], KEY)]
    machine = _Stored(dbsession, {**doc, "cluster_token": "cluster-tok3n"})
    monkeypatch.setattr(takeover, "_client", lambda gateway: machine)
    await takeover.take_over(dbsession, None, node_id=head.id, name="dgx-pair")

    assert machine.sent[-1][APP]["llm_configs"][0]["engine_kwargs"]["watermark_config"] == {**_MARK, "key": KEY}
    dep, issued = await _reconciled(dbsession, monkeypatch, APP)
    assert dep.observed_status_json["applied_watermark"]["key_version"] == 1
    assert NodeCommandType.RUN_SERVE_APP.value not in issued, issued
    assert _keys_in(machine.stored) == []


def test_the_api_shows_no_digest_of_what_was_applied() -> None:
    """Both digests cover the compiled settings, watermark key included."""
    from datetime import UTC, datetime

    from faden_backend.web.api.inference.schema import DeploymentDTO

    now = datetime.now(tz=UTC)
    shown = DeploymentDTO.model_validate({
        "id": uuid.uuid4(), "environment_id": uuid.uuid4(), "model_id": uuid.uuid4(), "name": "m",
        "description": None, "spec_json": {}, "desired_state": "active", "phase": "running", "generation": 1,
        "observed_generation": 1, "phase_message": None, "ready_replicas": 1, "total_replicas": 1,
        "created_at": now, "updated_at": now,
        "observed_status_json": {"applied_config_hash": "a" * 64, "applied_shape_hash": "b" * 64,
                                 "applied_watermark": {"key_version": 1}, "last_run": {"app": APP}},
    })
    assert shown.observed_status == {"applied_watermark": {"key_version": 1}, "last_run": {"app": APP}}


# ── The clean-up revision ───────────────────────────────────────────

MIGRATION = (
    Path(__file__).resolve().parent.parent / "faden_backend" / "db" / "migrations" / "versions"
    / "2026-12-23-18-00_k3ys0ut.py"
)


def _revision() -> Any:
    spec = importlib.util.spec_from_file_location("k3ys0ut", MIGRATION)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert (migration.revision, migration.down_revision) == ("k3ys0ut", "cr3d0n3")
    return migration


async def _migrate(dbsession: AsyncSession, step: str) -> None:
    """Run the revision's *step* on the test database, inside the test's transaction."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = _revision()

    def run(sync_conn: Any) -> None:
        with Operations.context(MigrationContext.configure(sync_conn)):
            getattr(migration, step)()

    connection = await dbsession.connection()
    await connection.run_sync(run)


def test_the_revision_takes_keys_out_as_this_release_does() -> None:
    """Its copy of the rules gives what ``payload_secrets.without_keys`` gives."""
    migration = _revision()
    digits = (str(KEY),)
    for value in (_answer(), {"event_type": "x", "engine_kwargs": {"watermark_config": {**_MARK, "key": KEY}}},
                  {"engine": {"config": {"watermark_config": {**_MARK, "key_sealed": "x"}}}},
                  {"error": f"no result (exit 1): {str(KEY)[5:]}, more", "n": KEY, "b": True},
                  {"image": f"sha256:{str(KEY)[:6]}ab", "at": f"{str(KEY)[-4:]}-12-23", "logs": [f"x {str(KEY)[:9]}"]},
                  {"errors": ["(exit 2): 5552031 rest", f"x {str(KEY)[:12]}"], "token_error": "(exit -9): 7"},
                  {"message": f"pulled {str(KEY)[2:9]} at 2026-12-23 port 8000", "size": 137438953472},
                  f"tail {str(KEY)[3:]}", f"(exit 1): {str(KEY)[3:]}", "text", {}, None):
        assert migration.without_keys(value, digits) == payload_secrets.without_keys(value, digits)
        assert migration.without_keys(value, ()) == payload_secrets.without_keys(value, ())


async def _old_rows(dbsession: AsyncSession, head: InfraNode) -> dict[str, Any]:
    """Rows as an earlier release stored them: keys in answers, events and an error text."""
    dao = NodeControlDAO(dbsession)
    command = await dao.create_command(
        node_id=head.id, command_type=NodeCommandType.DESCRIBE_RAY_CLUSTER.value, payload_json={},
        idempotency_key=uuid.uuid4().hex, issued_by=None, correlation_id=None, timeout_sec=60,
    )
    command.result_json = _answer()
    failed = await dao.create_command(
        node_id=head.id, command_type=NodeCommandType.DESCRIBE_RAY_CLUSTER.value, payload_json={},
        idempotency_key=uuid.uuid4().hex, issued_by=None, correlation_id=None, timeout_sec=60,
    )
    cut = f"inspection produced no result (exit 1): {str(KEY)[7:]}}}}}]}}"
    failed.result_json = {"attached": False, "error": cut}
    failed.error_message = f"Serve said: key {KEY} refused"
    event = await dao.append_command_event(command_id=command.id, phase="result", message="Command succeeded.",
                                           payload_json={"success": True, "result": _answer()})
    said = await dao.append_command_event(command_id=failed.id, phase="progress", message=f"Serve said: {cut}",
                                          payload_json=None)
    await dao.add_node_events(node_id=head.id, events=[
        {"event_type": "agent.note", "engine_kwargs": {"watermark_config": {**_MARK, "key": KEY}}}])
    untouched = await dao.create_command(
        node_id=head.id, command_type=NodeCommandType.RUN_SERVE_APP.value,
        payload_json={"llm_serving_args": {"llm_configs": [
            {"engine_kwargs": {"watermark_config": {**_MARK, "key_sealed": "sealed-key"}}}]}},
        idempotency_key=uuid.uuid4().hex, issued_by=None, correlation_id=None, timeout_sec=60,
    )
    await dbsession.commit()
    return {"command": command, "failed": failed, "event": event, "said": said, "untouched": untouched}


def _counts(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Watermark keys taken out")]


@pytest.mark.parametrize("given", [True, False], ids=["keys-given", "no-keys-as-the-compose-migrator"])
async def test_the_revision_takes_the_keys_out_of_rows_stored_before(
    dbsession: AsyncSession, head: InfraNode, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    given: bool,
) -> None:
    """The keys are not needed for it: the migrator of the shipped Compose file is given none."""
    from faden_backend.settings import settings

    monkeypatch.setattr(settings, "provenance_watermark_keys", f"1:{KEY}" if given else "")
    rows = await _old_rows(dbsession, head)

    with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
        await _migrate(dbsession, "upgrade")
    for row in rows.values():
        await dbsession.refresh(row)
    machine_event = (await dbsession.execute(
        select(InfraNodeEvent).where(InfraNodeEvent.node_id == head.id))).scalars().one()

    digits = (str(KEY),) if given else ()
    assert rows["command"].result_json == payload_secrets.without_keys(_answer(), digits)
    assert rows["event"].payload_json == {"success": True, "result": payload_secrets.without_keys(_answer(), digits)}
    assert machine_event.payload_json == {"event_type": "agent.note", "engine_kwargs": {"watermark_config": _MARK}}
    assert rows["failed"].result_json == {"attached": False,
                                          "error": "inspection produced no result (exit 1): hidden}}]}"}
    assert rows["failed"].error_message == "Serve said: key hidden refused"
    assert rows["said"].message == "Serve said: inspection produced no result (exit 1): hidden}}]}"
    stored = [rows["command"].result_json, rows["failed"].result_json, rows["failed"].error_message,
              rows["event"].payload_json, rows["said"].message, machine_event.payload_json]
    assert [piece for piece in _traces(str(KEY), str(OTHER)) if piece in str(stored)] == []
    assert rows["untouched"].payload_json["llm_serving_args"]["llm_configs"][0]["engine_kwargs"][
        "watermark_config"] == {**_MARK, "key_sealed": "sealed-key"}, "a command keeps its sealed key: a machine needs it"
    counts = _counts(caplog)
    assert len(counts) == 5 and all(not m.endswith(": 0 row(s).") for m in counts), counts

    caplog.clear()
    with caplog.at_level(logging.INFO, logger="alembic.runtime.migration"):
        await _migrate(dbsession, "upgrade")
    again = _counts(caplog)
    assert len(again) == 5 and all(m.endswith(": 0 row(s).") for m in again), "run again, it changes nothing"
    await _migrate(dbsession, "downgrade")


@pytest.mark.parametrize("marked", [True, False], ids=["watermark-on", "watermark-off"])
async def test_the_upgrade_restarts_no_model(
    dbsession: AsyncSession, head: InfraNode, monkeypatch: pytest.MonkeyPatch, marked: bool,
) -> None:
    """Taken over, then the revision runs: each deployment keeps its applied digest, and no pass starts it again."""
    env = await _managed_pair(dbsession, head, monkeypatch)
    if marked:
        _keys_on(monkeypatch, {1: KEY})
    monkeypatch.setattr(takeover, "_client", lambda gateway: _Stored(dbsession, _stray(KEY if marked else None)))
    await takeover.take_over_models(dbsession, None, environment_id=env.id, app_names=[STRAY])
    dep = await dbsession.get(InferenceDeployment, uuid.UUID(STRAY.removeprefix("faden-")))
    assert dep is not None
    applied = (dep.observed_status_json["applied_config_hash"], copy.deepcopy(dep.spec_json))
    await _old_rows(dbsession, head)

    await _migrate(dbsession, "upgrade")
    await dbsession.refresh(dep)

    assert (dep.observed_status_json["applied_config_hash"], dep.spec_json) == applied
    dep, issued = await _reconciled(dbsession, monkeypatch, STRAY)
    assert NodeCommandType.RUN_SERVE_APP.value not in issued, issued
    assert dep.observed_status_json["applied_config_hash"] == applied[0]
