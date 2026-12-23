"""Artifact state-machine behaviour against a real session (4C-01, 4C-03, 4C-06, 4C-07).

These drive ``ModelArtifactCoordinator`` through a real database rather than a
mocked DAO.  The defects they pin were all invisible to the mock-based suite:
a mocked DAO records calls but cannot show that a row's state was destroyed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.inference_dao import ModelAvailabilityDAO
from faden_backend.db.models.inference import (
    InferenceControlPlane,
    InferenceEnvironment,
    InferenceEnvironmentNode,
    ModelAvailabilityStatus,
)
from faden_backend.db.models.llm import LLMModel, ModelSource, ModelStatus
from faden_backend.db.models.node_control import InfraNode, InfraNodeCommand
from faden_backend.services.inference.artifacts import (
    ModelArtifactCoordinator,
    _default_revision,
)
from faden_backend.services.inference.drivers.ray.commands import NodeCommandGateway


async def _environment(dbsession: AsyncSession, *, nodes: int = 1):
    cp = InferenceControlPlane(name=f"cp-{uuid.uuid4().hex[:6]}", driver="ray")
    dbsession.add(cp)
    await dbsession.flush()
    env = InferenceEnvironment(
        control_plane_id=cp.id, name=f"env-{uuid.uuid4().hex[:6]}", desired_state="running",
    )
    dbsession.add(env)
    model = LLMModel(
        display_name=f"m-{uuid.uuid4().hex[:6]}",
        source=ModelSource.HUGGINGFACE,
        hf_repo_id=f"org/m-{uuid.uuid4().hex[:6]}",
        status=ModelStatus.AVAILABLE,
    )
    dbsession.add(model)
    made: list[InfraNode] = []
    for i in range(nodes):
        n = InfraNode(agent_id=f"n-{uuid.uuid4().hex[:6]}", host=f"10.0.0.{i + 1}", status="healthy")
        dbsession.add(n)
        made.append(n)
    await dbsession.flush()
    for n in made:
        dbsession.add(
            InferenceEnvironmentNode(environment_id=env.id, node_id=n.id, role="head")
        )
    await dbsession.flush()
    return env, model, made


async def _commands_for(dbsession: AsyncSession, node_id: uuid.UUID) -> list[InfraNodeCommand]:
    res = await dbsession.execute(
        select(InfraNodeCommand).where(InfraNodeCommand.node_id == node_id)
    )
    return list(res.scalars().all())


@pytest.mark.anyio()
async def test_in_flight_sync_is_not_reset_to_pending(dbsession: AsyncSession) -> None:
    """A reconcile pass must not destroy the progress of a running sync.

    ``evaluate`` files a SYNCING row under "pending", and ``ensure`` used to
    re-mark every pending node PENDING with "Sync command queued" - so the row
    flapped PENDING/SYNCING for the whole transfer and the reported percentage
    reset on every pass.
    """
    env, model, nodes = await _environment(dbsession)
    node = nodes[0]
    dao = ModelAvailabilityDAO(dbsession)
    await dao.mark(
        model.id, node.id, ModelAvailabilityStatus.SYNCING,
        progress=42.0, status_message="Model sync blob abc123 (42%)",
    )
    await dbsession.flush()

    coordinator = ModelArtifactCoordinator(dbsession, gateway=NodeCommandGateway(dbsession))
    await coordinator.ensure(model=model, environment=env)
    await dbsession.flush()

    row = await dao.get(model.id, node.id)
    assert row.status == ModelAvailabilityStatus.SYNCING.value
    assert row.progress == 42.0
    assert "42%" in (row.status_message or "")


@pytest.mark.anyio()
async def test_a_model_still_downloading_here_is_not_sent(
    dbsession: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the release VM did with Qwen3-0.6B.

    The pass after the one that started the download found the partial blob
    in the folder and sent it; both machines refused "Invalid blob hash",
    attempt after attempt, until the download finished.
    """
    from faden_backend.db.models.llm import DownloadJob, DownloadJobStatus
    from faden_backend.settings import settings

    monkeypatch.setattr(settings, "model_store_root", str(tmp_path))
    env, model, nodes = await _environment(dbsession, nodes=2)
    blobs = tmp_path / f"models--{model.hf_repo_id.replace('/', '--')}" / "blobs"
    blobs.mkdir(parents=True)
    (blobs / "0a1b2c3d").write_bytes(b"config")
    (blobs / "f47f7117.incomplete").write_bytes(b"half the weights")
    dbsession.add(DownloadJob(model_id=model.id, status=DownloadJobStatus.RUNNING, progress=40))
    await dbsession.flush()

    readiness = await ModelArtifactCoordinator(dbsession, gateway=NodeCommandGateway(dbsession)).ensure(
        model=model, environment=env, fetch_to_server=True,
    )
    await dbsession.flush()

    assert readiness.waiting_on is not None
    assert "(40%)" in readiness.waiting_on
    for node in nodes:
        assert await _commands_for(dbsession, node.id) == []


@pytest.mark.anyio()
async def test_a_part_left_by_a_stopped_attempt_does_not_hold_back_a_finished_copy(
    dbsession: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A download stopped halfway and then resumed, as seen with Qwen3.8-27B-FP8.

    The worker was stopped mid-download. The resumed download finished every blob,
    but huggingface_hub had named the stopped attempt's part ``<hash>.<random>.incomplete``
    and left it. Each pass counted it, started a new download, and the deployment
    stayed on "Downloading" for good. A part whose blob is complete beside it is not
    a missing file; a part without its blob still is.
    """
    from faden_backend.db.models.llm import DownloadJob, DownloadJobStatus
    from faden_backend.services.inference.server_copy import incomplete_server_copy
    from faden_backend.settings import settings

    monkeypatch.setattr(settings, "model_store_root", str(tmp_path))
    _env, model, _nodes = await _environment(dbsession)
    blobs = tmp_path / f"models--{model.hf_repo_id.replace('/', '--')}" / "blobs"
    blobs.mkdir(parents=True)
    (blobs / "8d63f461").write_bytes(b"the whole shard")
    (blobs / "8d63f461.78363333.incomplete").write_bytes(b"")
    dbsession.add(DownloadJob(model_id=model.id, status=DownloadJobStatus.SUCCESS, progress=100))
    await dbsession.flush()

    assert await incomplete_server_copy(dbsession, model) is None

    (blobs / "f47f7117.21554433.incomplete").write_bytes(b"half the weights")
    reason = await incomplete_server_copy(dbsession, model)
    assert reason is not None
    assert "1 file(s)" in reason


@pytest.mark.anyio()
async def test_failed_sync_is_retried_after_backoff(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient failure must not disable local artifacts forever.

    The server must actually hold the model for a retry to mean anything:
    without files there is nothing to re-send, and dispatching a fileless
    payload only records a second node failure for a server-side gap.
    """
    import faden_backend.services.llm.artifacts as artifacts_mod

    monkeypatch.setattr(artifacts_mod, "model_cache_dir", lambda _repo: Path("/srv/models/x"))
    monkeypatch.setattr(
        artifacts_mod,
        "build_cache_manifest",
        lambda _d: {"blobs": [{"sha256": "abc", "size": 4}], "refs": [], "snapshots": []},
    )

    env, model, nodes = await _environment(dbsession)
    node = nodes[0]
    dao = ModelAvailabilityDAO(dbsession)
    gateway = NodeCommandGateway(dbsession)

    # Just failed: within the backoff window, so no new command.
    await dao.mark(
        model.id, node.id, ModelAvailabilityStatus.FAILED, status_message="connection reset",
    )
    await dbsession.flush()
    await ModelArtifactCoordinator(dbsession, gateway=gateway).ensure(
        model=model, environment=env
    )
    await dbsession.flush()
    assert len(await _commands_for(dbsession, node.id)) == 0

    # Failure is now old: the node is retried.
    row = await dao.get(model.id, node.id)
    row.updated_at = datetime.now(tz=UTC) - timedelta(hours=1)
    await dbsession.flush()
    await ModelArtifactCoordinator(dbsession, gateway=gateway).ensure(
        model=model, environment=env
    )
    await dbsession.flush()
    assert len(await _commands_for(dbsession, node.id)) == 1


@pytest.mark.anyio()
async def test_read_only_evaluate_writes_nothing(dbsession: AsyncSession) -> None:
    """The readiness route must not reconcile rows just by being polled."""
    env, model, nodes = await _environment(dbsession)
    node = nodes[0]
    dao = ModelAvailabilityDAO(dbsession)

    coordinator = ModelArtifactCoordinator(dbsession)
    readiness = await coordinator.evaluate(model=model, environment=env, persist=False)
    await dbsession.flush()

    assert readiness.all_ready is False
    assert str(node.id) in readiness.pending_node_ids
    assert await dao.get(model.id, node.id) is None, "read-only evaluate created a row"

    # The reconciling form still records what it found.
    await coordinator.evaluate(model=model, environment=env)
    await dbsession.flush()
    row = await dao.get(model.id, node.id)
    assert row is not None
    assert row.status == ModelAvailabilityStatus.MISSING.value


def test_default_revision_prefers_main_over_alphabetical_first() -> None:
    """The backend must record the revision the agent will actually land on.

    ``build_cache_manifest`` sorts refs by filename, so taking ``refs[0]``
    recorded ``dev`` while the agent - which prefers ``main`` - synced ``main``.
    """
    refs = [{"name": "dev", "commit": "deadbeef"}, {"name": "main", "commit": "cafebabe"}]
    assert _default_revision(refs) == "cafebabe"
    assert _default_revision([{"name": "master", "commit": "abc"}]) == "abc"
    assert _default_revision([{"name": "only", "commit": "xyz"}]) == "xyz"
    assert _default_revision([]) is None


@pytest.mark.anyio()
async def test_an_abandoned_sync_is_eventually_retried(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SYNCING row is a claim, and claims expire.

    ``PENDING``/``SYNCING`` means "a sync is already under way", so the
    coordinator skips that node. If the sync dies -- the agent is killed, the
    command is reaped, the container stops -- the row stays, the node is
    skipped on every future pass, and the artifact never becomes ready. The
    deployment waiting on it waits for good, with nothing reported anywhere.
    """
    import faden_backend.services.llm.artifacts as artifacts_mod

    monkeypatch.setattr(artifacts_mod, "model_cache_dir", lambda _repo: Path("/srv/models/x"))
    monkeypatch.setattr(
        artifacts_mod,
        "build_cache_manifest",
        lambda _d: {"blobs": [{"sha256": "abc", "size": 4}], "refs": [], "snapshots": []},
    )

    env, model, nodes = await _environment(dbsession)
    node = nodes[0]
    dao = ModelAvailabilityDAO(dbsession)
    gateway = NodeCommandGateway(dbsession)

    await dao.mark(model.id, node.id, ModelAvailabilityStatus.SYNCING, status_message="syncing")
    await dbsession.flush()

    # Fresh: genuinely in flight, so the node is left alone.
    await ModelArtifactCoordinator(dbsession, gateway=gateway).ensure(
        model=model, environment=env
    )
    await dbsession.flush()
    assert len(await _commands_for(dbsession, node.id)) == 0

    # Untouched for far longer than any transfer takes: abandoned.
    row = await dao.get(model.id, node.id)
    row.updated_at = datetime.now(tz=UTC) - timedelta(
        seconds=artifacts_mod_stale_sec() + 600
    )
    await dbsession.flush()

    await ModelArtifactCoordinator(dbsession, gateway=gateway).ensure(
        model=model, environment=env
    )
    await dbsession.flush()
    assert len(await _commands_for(dbsession, node.id)) == 1, (
        "an abandoned sync must be re-issued, or the node is skipped forever"
    )


def artifacts_mod_stale_sec() -> float:
    from faden_backend.services.inference.artifacts import _IN_FLIGHT_STALE_SEC

    return _IN_FLIGHT_STALE_SEC
