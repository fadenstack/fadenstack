"""At the backend's start, Local Docker runtimes published on the network are made again on 127.0.0.1.

``services/llm/port_move.py``: the container keeps its name, settings and
start state; a running one runs again, a stopped one stays stopped; one that
cannot be made again stays as it was, and its runtime says to save it once.
"""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from aiodocker.exceptions import DockerError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.llm_dao import ModelDAO, ProviderDAO
from faden_backend.db.models.containers import AuditEvent, AuditResult
from faden_backend.db.models.llm import (
    LLMRuntime,
    ModelSource,
    ModelStatus,
    ProviderTarget,
    ProviderType,
    RuntimeStatus,
)
from faden_backend.db.models.node_control import InfraNode, InfraNodeEvent, NodeHealthStatus
from faden_backend.services import runtime_exposure_notice, runtime_settings_notice
from faden_backend.services.docker.client import resolve_binds
from faden_backend.services.llm import port_bind, port_move, runtime_guard
from faden_backend.services.llm.service import LLMService

IMAGE = {"Id": "sha256:vllm", "Config": {"Cmd": ["serve"], "Env": ["PATH=/usr/bin"], "Labels": {}}}


class _Docker:
    """Docker as far as a move needs it, keeping its containers by id."""

    def __init__(self, fail: str | None = None) -> None:
        self.containers: dict[str, dict[str, Any]] = {}
        self.fail = fail
        self.made: list[dict[str, Any]] = []
        self.new: set[str] = set()

    def add(self, name: str, host_ip: str, *, running: bool) -> str:
        cid = uuid.uuid4().hex * 2
        self.containers[cid] = {
            "Id": cid, "Name": f"/{name}", "Image": "sha256:vllm",
            "State": {"Running": running, "Status": "running" if running else "exited"},
            "Config": {
                "Image": "vllm/vllm-openai:v0.11", "Hostname": cid[:12], "Cmd": ["--model", "/models/m"],
                "Env": ["PATH=/usr/bin", "HF_HUB_OFFLINE=1"],
                "Labels": {"faden.service": "llm-runtime", "faden.runtime_id": "x"},
            },
            "HostConfig": {
                "NetworkMode": "default",
                "PortBindings": {"8000/tcp": [{"HostIp": host_ip, "HostPort": "18000"}]},
                "Binds": ["/srv/models:/models:ro"],
                "DeviceRequests": [{"Driver": "nvidia", "Count": -1, "Capabilities": [["gpu"]]}],
            },
            "NetworkSettings": {"Ports": {}, "Networks": {}},
        }
        return cid

    def _get(self, cid: str) -> dict[str, Any]:
        if cid not in self.containers:
            raise DockerError(404, {"message": f"No such container: {cid}"})
        return self.containers[cid]

    async def inspect_container(self, cid: str) -> dict[str, Any]:
        return copy.deepcopy(self._get(cid))

    async def inspect_image(self, ref: str) -> dict[str, Any]:
        return IMAGE

    async def rename(self, cid: str, name: str) -> None:
        self._get(cid)["Name"] = f"/{name}"

    async def create_from_config(self, config: dict[str, Any], *, name: str) -> str:
        if self.fail == "create":
            raise DockerError(409, {"message": "Conflict"})
        self.made.append(config)
        cid = uuid.uuid4().hex * 2
        self.new.add(cid)
        host = config["HostConfig"]
        self.containers[cid] = {
            "Id": cid, "Name": f"/{name}", "Image": "sha256:vllm", "State": {"Running": False},
            "Config": {key: value for key, value in config.items() if key != "HostConfig"},
            "HostConfig": host,
            "NetworkSettings": {"Ports": {}, "Networks": {}},
        }
        return cid

    async def connect_with_endpoint(self, network: str, cid: str, endpoint: dict[str, Any]) -> None:
        return None

    async def stop(self, cid: str) -> None:
        self._get(cid)["State"] = {"Running": False, "Status": "exited"}

    async def start(self, cid: str) -> None:
        if self.fail == "start" and cid in self.new:
            raise DockerError(500, {"message": "port is already allocated"})
        container = self._get(cid)
        container["State"] = {"Running": True, "Status": "running"}
        container["NetworkSettings"]["Ports"] = copy.deepcopy(container["HostConfig"]["PortBindings"])

    async def delete(self, cid: str, force: bool = False) -> None:
        self.containers.pop(cid, None)


async def _runtime(dbsession: AsyncSession, container_ref: str | None, **fields: Any) -> LLMRuntime:
    provider = await ProviderDAO(session=dbsession).create(
        name=f"v-{uuid.uuid4().hex[:6]}", type_=ProviderType.VLLM, target=ProviderTarget.LOCAL_DOCKER,
        endpoint_url="http://vllm:8000/v1", capabilities={}, extra_params={},
    )
    model = await ModelDAO(session=dbsession).create(
        display_name="m", source=ModelSource.HUGGINGFACE, hf_repo_id="org/model", hf_revision="main",
        license_ack_required=False, tags=[], status=ModelStatus.AVAILABLE,
    )
    values: dict[str, Any] = {
        "status": RuntimeStatus.RUNNING, "desired_state": "running", "execution_target": "local",
        "provider_config": {}, "generic_config": {}, **fields,
    }
    runtime = LLMRuntime(
        id=uuid.uuid4(), name=f"rt-{uuid.uuid4().hex[:6]}", provider_id=provider.id, model_id=model.id,
        openai_compat=True, container_ref=container_ref, endpoint_url="http://127.0.0.1:18000", **values,
    )
    dbsession.add(runtime)
    await dbsession.flush()
    return runtime


async def _events(dbsession: AsyncSession, runtime: LLMRuntime) -> list[AuditEvent]:
    rows = await dbsession.execute(
        select(AuditEvent).where(AuditEvent.action == port_move.ACTION, AuditEvent.target_id == str(runtime.id)),
    )
    return list(rows.scalars())


async def test_a_running_engine_on_the_network_runs_again_on_loopback(dbsession: AsyncSession) -> None:
    docker = _Docker()
    old = docker.add("faden-rt-a", "", running=True)
    runtime = await _runtime(dbsession, old)

    moved = await port_move.move_runtime_ports(dbsession, docker)

    assert [(m.ports, m.error) for m in moved] == [(["*:18000"], None)]
    await dbsession.refresh(runtime)
    new = docker.containers[runtime.container_ref or ""]
    assert old not in docker.containers and new["Name"] == "/faden-rt-a"
    assert new["HostConfig"]["PortBindings"] == {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18000"}]}
    assert port_bind.open_bindings(new) == []
    # What it was made with stays: command, settings, mounts, GPUs, labels.
    made = docker.made[0]
    assert made["Cmd"] == ["--model", "/models/m"] and made["Env"] == ["HF_HUB_OFFLINE=1"]
    assert made["HostConfig"]["DeviceRequests"][0]["Driver"] == "nvidia"
    assert made["HostConfig"]["Binds"] == resolve_binds(["/srv/models:/models:ro"])
    assert made["Labels"]["faden.service"] == "llm-runtime"
    assert new["State"]["Running"] is True
    assert (runtime.status, runtime.endpoint_url) == (RuntimeStatus.STARTING, "http://127.0.0.1:18000")
    [event] = await _events(dbsession, runtime)
    assert event.result == AuditResult.ALLOW and json.loads(event.metadata_json)["ports"] == ["*:18000"]


async def test_one_whose_settings_would_not_start_today_is_named_and_stays_held(dbsession: AsyncSession) -> None:
    """Made again as it ran; the event says so, the notice names it, and its next start is checked."""
    docker = _Docker()
    held = await _runtime(dbsession, docker.add("faden-rt-f", "", running=True),
                          provider_config={"image": "registry.example/vllm:custom"})
    plain = await _runtime(dbsession, docker.add("faden-rt-g", "", running=True))
    moved = {m.runtime_id: m for m in await port_move.move_runtime_ports(dbsession, docker)}
    assert moved[str(held.id)].guard_refuses and not moved[str(plain.id)].guard_refuses
    assert [m.error for m in moved.values()] == [None, None]
    [event] = await _events(dbsession, held)
    assert json.loads(event.metadata_json)["guard_refuses_start"] is True
    [other] = await _events(dbsession, plain)
    assert "guard_refuses_start" not in json.loads(other.metadata_json)

    [notice] = await runtime_settings_notice.notices(dbsession)
    assert (notice.code, notice.severity) == ("runtime_settings_unapproved", "warning")
    names = str(notice.params["names"]).split(runtime_settings_notice.SEPARATOR)
    assert held.name in names and plain.name not in names
    assert "registry.example" not in str(notice.params)  # names only, no setting or value
    await dbsession.refresh(held)
    with pytest.raises(runtime_guard.RuntimeStartRefused):
        LLMService._check_start(held)  # noqa: SLF001 - the start, restart and save path's own check


def test_the_runtime_notices_have_a_text_in_every_language() -> None:
    root = Path(__file__).resolve().parents[2]
    wanted = {
        runtime_settings_notice.CODE: ["{{names}}"],
        runtime_exposure_notice.CODE: ["{{names}}"],
        runtime_exposure_notice.CODE_UNCHECKED: ["{{unchecked}}"],
        runtime_exposure_notice.CODE_BOTH: ["{{names}}", "{{unchecked}}"],
    }
    for lang in ("en", "de", "fr", "es", "zh"):
        texts = json.loads((root / "backend" / "i18n" / lang / "common.json").read_text(encoding="utf-8"))
        for code, params in wanted.items():
            assert all(param in texts["notices"][code] for param in params), (lang, code)


async def test_runtimes_that_serve_on_the_network_are_named_until_saved(
    dbsession: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed move and a machine engine made without the proxy, while they serve; and what was not checked."""
    docker = _Docker(fail="create")
    failed = await _runtime(dbsession, docker.add("faden-rt-h", "", running=True))
    stopped_open = await _runtime(dbsession, docker.add("faden-rt-i", "0.0.0.0", running=False),  # noqa: S104
                                  status=RuntimeStatus.STOPPED)
    [moved] = [m for m in await port_move.move_runtime_ports(dbsession, docker) if m.runtime_id == str(failed.id)]
    assert moved.error
    docker.fail = None
    loopback = await _runtime(dbsession, docker.add("faden-rt-j", "127.0.0.1", running=True))
    plain = await _runtime(dbsession, None, execution_target="node", machine_tls=False)
    plain_stopped = await _runtime(dbsession, None, execution_target="node", machine_tls=False,
                                   status=RuntimeStatus.STOPPED)
    proxied = await _runtime(dbsession, None, execution_target="node", machine_tls=True)

    gone = await _runtime(dbsession, "c-gone")  # the database says running; Docker: no such container

    [notice] = await runtime_exposure_notice.notices(dbsession, docker=docker)
    assert (notice.code, notice.severity, list(notice.params)) == (runtime_exposure_notice.CODE, "error", ["names"])
    names = set(str(notice.params["names"]).split(runtime_exposure_notice.SEPARATOR))
    assert names == {failed.name, plain.name}
    assert not names & {stopped_open.name, loopback.name, plain_stopped.name, proxied.name, gone.name}

    # One Docker cannot read is named as not checked while the database says it serves; a stopped one is not.
    unreadable = await _runtime(dbsession, "c-busy")
    await _runtime(dbsession, "c-busy-stopped", status=RuntimeStatus.STOPPED)
    read = docker.inspect_container

    async def busy(cid: str) -> dict[str, Any]:
        if cid.startswith("c-busy"):
            raise DockerError(500, {"message": "daemon busy"})
        return await read(cid)

    monkeypatch.setattr(docker, "inspect_container", busy)
    [notice] = await runtime_exposure_notice.notices(dbsession, docker=docker)
    assert notice.code == runtime_exposure_notice.CODE_BOTH
    assert notice.params["unchecked"] == unreadable.name
    assert set(str(notice.params["names"]).split(runtime_exposure_notice.SEPARATOR)) == {failed.name, plain.name}

    # A machine engine without the proxy in error is not checked, unless its agent last said it stopped.
    lost = await _runtime(dbsession, None, execution_target="node", machine_tls=False, status=RuntimeStatus.ERROR)
    reported = await _runtime(dbsession, None, execution_target="node", machine_tls=False,
                              status=RuntimeStatus.ERROR)
    node = InfraNode(id=uuid.uuid4(), agent_id=f"agent-{uuid.uuid4().hex}", host="gpu-a",
                     status=NodeHealthStatus.HEALTHY.value)
    dbsession.add(node)
    await dbsession.flush()
    reported.assigned_node_id = node.id
    for kind, ts in (("workload.health.running", "2026-12-18T19:00:00+00:00"),
                     ("workload.health.stopped", "2026-12-18T19:00:01+00:00")):
        dbsession.add(InfraNodeEvent(node_id=node.id, event_type=kind, correlation_id=str(reported.id),
                                     payload_json={"event_type": kind, "ts": ts}))
    dbsession.add(InfraNodeEvent(node_id=node.id, event_type="workload.health.crash_loop",
                                 correlation_id=str(lost.id), payload_json={"ts": "2026-12-18T19:00:02+00:00"}))
    await dbsession.flush()
    [notice] = await runtime_exposure_notice.notices(dbsession, docker=docker)
    assert set(str(notice.params["unchecked"]).split(runtime_exposure_notice.SEPARATOR)) == {
        unreadable.name, lost.name,
    }
    lost.status = RuntimeStatus.STOPPED

    # Once saved or stopped, they leave the list; with no Docker at all, a running one is not checked.
    plain.machine_tls = True
    for runtime in (failed, unreadable, loopback, gone):
        runtime.status = RuntimeStatus.STOPPED
    await docker.stop(failed.container_ref or "")  # Docker's word counts for Local Docker, not the status
    await dbsession.flush()
    assert await runtime_exposure_notice.notices(dbsession, docker=docker) == []
    loopback.status = RuntimeStatus.RUNNING
    await dbsession.flush()
    [notice] = await runtime_exposure_notice.notices(dbsession)
    assert (notice.code, notice.params) == (runtime_exposure_notice.CODE_UNCHECKED, {"unchecked": loopback.name})


async def test_a_stopped_one_is_made_again_and_stays_stopped(dbsession: AsyncSession) -> None:
    docker = _Docker()
    runtime = await _runtime(dbsession, docker.add("faden-rt-b", "0.0.0.0", running=False),  # noqa: S104 - the case
                             status=RuntimeStatus.STOPPED)
    await port_move.move_runtime_ports(dbsession, docker)
    await dbsession.refresh(runtime)
    new = docker.containers[runtime.container_ref or ""]
    assert new["State"]["Running"] is False and runtime.status == RuntimeStatus.STOPPED
    assert port_bind.open_bindings(new) == []


async def test_loopback_machine_and_remote_runtimes_are_left_alone(dbsession: AsyncSession) -> None:
    docker = _Docker()
    on_loopback = docker.add("faden-rt-c", "127.0.0.1", running=True)
    await _runtime(dbsession, on_loopback)
    await _runtime(dbsession, f"node:{uuid.uuid4()}:x", execution_target="node")
    await _runtime(dbsession, None)
    await _runtime(dbsession, "gone")  # its container was removed by hand
    assert await port_move.move_runtime_ports(dbsession, docker) == []
    assert docker.made == [] and on_loopback in docker.containers


@pytest.mark.parametrize("fail", ["create", "start"])
async def test_one_that_cannot_be_made_again_stays_as_it_was_and_says_so(
    dbsession: AsyncSession, fail: str,
) -> None:
    docker = _Docker(fail=fail)
    old = docker.add("faden-rt-d", "", running=True)
    runtime = await _runtime(dbsession, old)
    [moved] = await port_move.move_runtime_ports(dbsession, docker)
    assert moved.error
    await dbsession.refresh(runtime)
    assert runtime.container_ref == old
    assert docker.containers[old]["Name"] == "/faden-rt-d" and docker.containers[old]["State"]["Running"] is True
    assert "Save the runtime once" in (runtime.status_message or "")
    [event] = await _events(dbsession, runtime)
    assert event.result == AuditResult.DENY and event.severity == "high"


async def test_a_move_cut_short_takes_the_runtimes_name_back(dbsession: AsyncSession) -> None:
    """Stopped half way, the old container waits under its aside name: the new one gets the runtime's."""
    docker = _Docker()
    old = docker.add("faden-rt-e-replaced-0123abcd", "", running=False)
    runtime = await _runtime(dbsession, old, status=RuntimeStatus.STOPPED)
    await port_move.move_runtime_ports(dbsession, docker)
    await dbsession.refresh(runtime)
    assert docker.containers[runtime.container_ref or ""]["Name"] == "/faden-rt-e"
