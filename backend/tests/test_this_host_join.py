"""Which machine the server takes for its own: decided at the join, by the token, never by what a machine reports.

ASVS 5.0 V8.3.1. A machine that reports 127.0.0.1 would otherwise be dialled at this server's own host, get a
certificate with that host's name, and be told the memory left there.
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_backend.db.dao.node_control_dao import NodeControlDAO
from faden_backend.db.dao.rbac_dao import RbacDAO
from faden_backend.db.dependencies import get_db_session
from faden_backend.db.models.node_control import InfraNode
from faden_backend.db.models.users import User, current_active_user
from faden_backend.services.nodes import this_host as this_host_mod
from faden_backend.services.nodes.service import NodeControlService
from faden_backend.services.nodes.this_host import MARK, TOKEN_PREFIX, is_this_host
from faden_backend.settings import settings
from faden_backend.web.api.admin.system.schema import NodeEnrollmentTokenCreateRequest
from faden_backend.web.api.admin.system.views import (
    _resolve_agent_host,
    get_node_control_service,
    system_node_enrollment_token_create,
)
from faden_backend.web.application import get_app

pytestmark = pytest.mark.anyio()


@pytest.fixture(autouse=True)
def _no_route_table(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(this_host_mod, "_default_gateways", frozenset)


@pytest.fixture()
def service(dbsession: AsyncSession) -> NodeControlService:
    return NodeControlService(
        NodeControlDAO(dbsession), pepper=settings.machine_pepper,
        enrollment_ttl_minutes=60, default_command_timeout_sec=60,
    )


async def _enroll(service: NodeControlService, token: str, agent_id: str, host: str) -> InfraNode:
    joined = await service.enroll_node(
        enrollment_token=token, agent_id=agent_id, host=host, capabilities={}, version="0.3.1",
    )
    return await _stored(service, joined["node_id"])


async def _stored(service: NodeControlService, node_id: str) -> InfraNode:
    """What the database holds, not what the session remembers."""
    node = await service._dao.session.get(InfraNode, uuid.UUID(node_id))
    assert node is not None
    await service._dao.session.flush()
    await service._dao.session.refresh(node)
    return node


async def _token(service: NodeControlService, **body: Any) -> str:
    """As the console's API makes one."""
    made = await system_node_enrollment_token_create(
        NodeEnrollmentTokenCreateRequest(**body), SimpleNamespace(id=None), service,
    )
    return made.token


async def _approve(service: NodeControlService, agent_id: str, host: str) -> InfraNode:
    asked = await service.request_join(
        agent_id=agent_id, host=host, capabilities={}, version="0.3.1", source_ip="192.0.2.9",
    )
    await service.decide_join_request(request_id=uuid.UUID(asked["id"]), approve=True, decided_by=None)
    joined = await service.collect_join_result(request_id=uuid.UUID(asked["id"]), poll_secret=asked["poll_secret"])
    return await _stored(service, joined["node_id"])


def _name() -> str:
    return f"mac-{uuid.uuid4().hex[:8]}"


async def test_a_token_made_for_this_host_marks_the_machine(service: NodeControlService) -> None:
    node = await _enroll(service, await _token(service, this_host=True), _name(), "127.0.0.1")
    assert is_this_host(node)


@pytest.mark.parametrize("body", [{"this_host": True}, {}])
async def test_nobody_without_the_permission_gets_a_token(body: dict[str, Any]) -> None:
    """Through the API, as a role without system.nodes:manage (ASVS 5.0 V8.2.1)."""
    application = get_app()
    application.dependency_overrides[get_db_session] = MagicMock
    application.dependency_overrides[current_active_user] = lambda: MagicMock(spec=User, id=uuid.uuid4(), is_superuser=False)
    rights, control = MagicMock(spec=RbacDAO, has_permission=AsyncMock(return_value=False)), AsyncMock()
    application.dependency_overrides[RbacDAO] = lambda: rights
    application.dependency_overrides[get_node_control_service] = lambda: control
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        answer = await client.post("/api/admin/system/nodes/enrollment-tokens", json=body)
    assert answer.status_code == 403
    assert rights.has_permission.await_args.args[1:] == ("system.nodes", "manage")
    control.create_enrollment_token.assert_not_called()


async def test_no_other_way_in_marks_a_machine_that_says_loopback(
    service: NodeControlService, caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        by_token = await _enroll(service, await _token(service, note="this_host here."), _name(), "127.0.0.1")
        approved = await _approve(service, _name(), "127.0.0.1")
    assert not is_this_host(by_token)
    assert not is_this_host(approved)
    said = [r.getMessage() for r in caplog.records if "faden deploy --local-node" in r.getMessage()]
    assert [by_token.agent_id in said[0], approved.agent_id in said[1], len(said)] == [True, True, 2]


async def test_a_later_heartbeat_does_not_make_a_machine_this_host(
    service: NodeControlService, caplog: pytest.LogCaptureFixture,
) -> None:
    node = await _enroll(service, await _token(service), _name(), "192.0.2.10")
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            await service.heartbeat_node(
                node=node, status="healthy", capabilities={"this_host": True}, host="127.0.0.1",
            )
    assert node.host == "127.0.0.1"
    assert not is_this_host(node)
    assert sum("faden deploy --local-node" in r.getMessage() for r in caplog.records) == 1, "said once, not every time"


async def test_a_marked_machine_at_its_own_address_is_never_this_host(
    service: NodeControlService, caplog: pytest.LogCaptureFixture,
) -> None:
    """On Linux, faden deploy --local-node: marked, and at its own address from the join on."""
    node = await _enroll(service, await _token(service, this_host=True), _name(), "192.0.2.10")
    assert (node.labels_json or {}).get(MARK) is True
    assert not is_this_host(node)
    with caplog.at_level(logging.WARNING):
        for reported in ("192.0.2.10", "127.0.0.1", "0.0.0.0", "::", "::ffff:127.0.0.1", "localhost"):  # noqa: S104
            await service.heartbeat_node(node=node, status="healthy", capabilities={}, host=reported)
            stored = await _stored(service, str(node.id))
            assert (stored.host, is_this_host(stored)) == ("192.0.2.10", False), reported
    assert any("join it again" in r.getMessage() for r in caplog.records)
    await service.heartbeat_node(node=node, status="healthy", capabilities={}, host="192.0.2.11")
    assert (await _stored(service, str(node.id))).host == "192.0.2.11"  # another address of its own moves it


async def test_a_heartbeat_keeps_the_servers_own_mac_at_loopback(service: NodeControlService) -> None:
    """The join decides, either way: an address a Mac reports later does not take it away from loopback."""
    node = await _enroll(service, await _token(service, this_host=True), _name(), "127.0.0.1")
    await service.heartbeat_node(node=node, status="healthy", capabilities={}, host="192.0.2.10")
    stored = await _stored(service, str(node.id))
    assert (stored.host, is_this_host(stored)) == ("127.0.0.1", True)


async def test_heartbeats_keep_the_mark(service: NodeControlService) -> None:
    node = await _enroll(service, await _token(service, this_host=True), _name(), "127.0.0.1")
    await service.heartbeat_node(node=node, status="healthy", capabilities={"gpu_count": 1}, host="127.0.0.1")
    assert is_this_host(await _stored(service, str(node.id)))


@pytest.mark.parametrize("way", ["token", "approval"])
async def test_joining_again_as_the_same_machine_takes_the_mark_away(service: NodeControlService, way: str) -> None:
    """Anyone may ask to join under this machine's agent id."""
    name = _name()
    marked = await _enroll(service, await _token(service, this_host=True), name, "127.0.0.1")
    marked_id = marked.id
    again = (
        await _enroll(service, await _token(service), name, "127.0.0.1")
        if way == "token"
        else await _approve(service, name, "127.0.0.1")
    )
    assert again.id == marked_id
    assert not is_this_host(again)
    back = await _enroll(service, await _token(service, this_host=True), name, "127.0.0.1")
    assert is_this_host(back)


async def test_the_prefix_cannot_be_put_in_front_of_another_token(service: NodeControlService) -> None:
    plain = await _token(service)
    assert "." not in plain
    with pytest.raises(PermissionError):
        await _enroll(service, TOKEN_PREFIX + plain, _name(), "127.0.0.1")
    for_this_host = await _token(service, this_host=True)
    with pytest.raises(PermissionError):
        await _enroll(service, for_this_host.removeprefix(TOKEN_PREFIX), _name(), "127.0.0.1")


@pytest.mark.parametrize("name", ["host.docker.internal", "Host.Docker.Internal.", "host=host.docker.internal", "10.9.8.7"])
async def test_no_machine_takes_the_name_containers_have_for_this_host(
    service: NodeControlService, monkeypatch: pytest.MonkeyPatch, name: str,
) -> None:
    """Neither at the join nor later, marked or not: it would be dialled, scraped and certified there."""
    monkeypatch.setattr(settings, "this_host_address", "10.9.8.7")
    for this_host in (False, True):
        with pytest.raises(PermissionError, match="own host"):
            await _enroll(service, await _token(service, this_host=this_host), _name(), name)
    with pytest.raises(PermissionError, match="own host"):
        await _approve(service, _name(), name)
    node = await _enroll(service, await _token(service), _name(), "192.0.2.10")
    await service.heartbeat_node(node=node, status="healthy", capabilities={}, host=name)
    assert (await _stored(service, str(node.id))).host == "192.0.2.10"


async def test_a_join_with_no_address_or_host_name_is_refused(service: NodeControlService) -> None:
    """ASVS 5.0 V2.2.1: a user part or a port would change what the server dials."""
    for host in ("x@192.0.2.10", "192.0.2.10:22"):
        with pytest.raises(PermissionError, match="no address"):
            await _enroll(service, await _token(service), _name(), host)
    node = await _enroll(service, await _token(service), _name(), "192.0.2.11")
    await service.heartbeat_node(node=node, status="healthy", capabilities={}, host="x@192.0.2.12")
    assert (await _stored(service, str(node.id))).host == "192.0.2.11"


@pytest.mark.parametrize("address", ["", "host.docker.internal"])
async def test_a_machine_without_an_address_yet_is_not_refused(
    service: NodeControlService, monkeypatch: pytest.MonkeyPatch, address: str,
) -> None:
    monkeypatch.setattr(settings, "this_host_address", address)
    assert (await _enroll(service, await _token(service), _name(), "")).host == ""


@pytest.mark.parametrize("host", ["host.docker.internal", "10.9.8.7", "x@192.0.2.10", " 192.0.2.10", "fe80::1%@a.example"])
async def test_a_refused_host_never_waits_for_an_approval(
    service: NodeControlService, monkeypatch: pytest.MonkeyPatch, host: str,
) -> None:
    """ASVS 5.0 V8.3.1: refused at the request, not at collect after an administrator approved it."""
    monkeypatch.setattr(settings, "this_host_address", "10.9.8.7")
    name = _name()
    with pytest.raises(PermissionError, match="own host"):
        await service.request_join(
            agent_id=name, host=host, capabilities={}, version="0.3.1", source_ip="192.0.2.9",
        )
    assert await service._dao.find_pending_join_request_by_agent(name) is None


@pytest.mark.parametrize(("claimed", "resolved"), [
    ("192.0.2.10", "192.0.2.10"),
    ("fe80::1%eth0", "fe80::1"),
    ("fe80::1%@host.docker.internal", "192.0.2.9"),
    ("fe80::1%", "192.0.2.9"),
    ("gpu-01", "192.0.2.9"),
])
def test_a_claim_that_is_no_address_gives_way_to_the_source(claimed: str, resolved: str) -> None:
    """ASVS 5.0 V2.2.1."""
    request = SimpleNamespace(headers={}, client=SimpleNamespace(host="192.0.2.9"))
    assert _resolve_agent_host(claimed, request) == resolved


@pytest.mark.parametrize(("refusal", "code"), [
    (this_host_mod.HostRefusedError("own host"), 403), (PermissionError("queue full"), 429),
])
async def test_a_refused_host_is_final_for_the_join_request_view(refusal: PermissionError, code: int) -> None:
    """A full queue says "later"; a host no machine may report says no for good, which the agent stops on."""
    application = get_app()
    control = AsyncMock()
    control.request_join.side_effect = refusal
    application.dependency_overrides[get_node_control_service] = lambda: control
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        answer = await client.post("/api/admin/system/nodes/join-requests",
                                   json={"agent_id": "mac-a", "host": "192.0.2.10", "capabilities": {}, "version": "0.3.1"})
    assert answer.status_code == code


@pytest.mark.parametrize(("path", "claimed", "hint"), [
    ("/api/admin/system/nodes/enroll", "spark.lan", "FADEN_NODE_AGENT_HOST"),
    ("/api/admin/system/nodes/enroll", "192.0.2.10", None),
    ("/api/admin/system/nodes/join-requests", "spark.lan", "FADEN_NODE_AGENT_ADVERTISE_HOST"),
])
async def test_a_refused_host_says_what_to_do(path: str, claimed: str, hint: str | None) -> None:
    """403, not "token consumed": with a name, the address the machine came from was the refused one."""
    application = get_app()
    control = AsyncMock()
    control.enroll_node.side_effect = control.request_join.side_effect = this_host_mod.HostRefusedError("Own host.")
    application.dependency_overrides[get_node_control_service] = lambda: control
    body = {"agent_id": "spark-a", "host": claimed, "capabilities": {}, "version": "0.3.1", "enrollment_token": "t"}
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        answer = await client.post(path, json=body)
    assert answer.status_code == 403
    detail = answer.json()["detail"]
    assert (f"({hint})" in detail) if hint else "FADEN_NODE_AGENT" not in detail


# ── At loopback without a token made for this host: refused where the containers have an address for it ──


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "0.0.0.0", "localhost", "::ffff:127.0.0.1"])
async def test_a_machine_at_loopback_without_a_token_for_this_host_is_refused_both_ways_in(
    service: NodeControlService, monkeypatch: pytest.MonkeyPatch, host: str,
) -> None:
    """Its models would read as serving, and no request would reach them: a container dials itself there."""
    monkeypatch.setattr(settings, "this_host_address", "10.9.8.7")
    name = _name()
    with pytest.raises(this_host_mod.HostRefusedError, match="faden deploy --local-node"):
        await _enroll(service, await _token(service), name, host)
    with pytest.raises(this_host_mod.HostRefusedError, match="faden deploy --local-node"):
        await service.request_join(agent_id=name, host=host, capabilities={}, version="0.3.1", source_ip="192.0.2.9")
    assert await service._dao.get_node_by_agent_id(name) is None
    assert await service._dao.find_pending_join_request_by_agent(name) is None


async def test_a_token_made_for_this_host_still_joins_at_loopback(
    service: NodeControlService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "this_host_address", "10.9.8.7")
    node = await _enroll(service, await _token(service, this_host=True), _name(), "127.0.0.1")
    assert is_this_host(node)
    assert this_host_mod.dial_host(node) == "10.9.8.7"
    await service.heartbeat_node(node=node, status="healthy", capabilities={}, host="::1")
    assert ((await _stored(service, str(node.id))).host, is_this_host(node)) == ("::1", True)


async def test_a_heartbeat_does_not_move_an_unmarked_machine_to_loopback(
    service: NodeControlService, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """As at the join: a machine that lost its own address keeps the last one the containers can reach."""
    monkeypatch.setattr(settings, "this_host_address", "10.9.8.7")
    node = await _enroll(service, await _token(service), _name(), "192.0.2.10")
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            await service.heartbeat_node(node=node, status="healthy", capabilities={}, host="127.0.0.1")
    assert (await _stored(service, str(node.id))).host == "192.0.2.10"
    assert sum("faden deploy --local-node" in r.getMessage() for r in caplog.records) == 1, "said once"


async def test_without_an_address_for_its_host_the_server_takes_loopback_as_it_is(
    service: NodeControlService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its services are not in containers, so loopback reaches the machine."""
    monkeypatch.setattr(settings, "this_host_address", "")
    node = await _enroll(service, await _token(service), _name(), "127.0.0.1")
    assert (node.host, is_this_host(node)) == ("127.0.0.1", False)


@pytest.mark.parametrize("path", ["/api/admin/system/nodes/enroll", "/api/admin/system/nodes/join-requests"])
async def test_the_api_refuses_loopback_with_403_and_says_what_to_do(
    service: NodeControlService, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    """As the agent asks: with a token, or for a join code."""
    monkeypatch.setattr(settings, "this_host_address", "10.9.8.7")
    application = get_app()
    application.dependency_overrides[get_node_control_service] = lambda: service
    body = {"agent_id": _name(), "host": "127.0.0.1", "capabilities": {}, "version": "0.3.1",
            "enrollment_token": await _token(service)}
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        answer = await client.post(path, json=body)
    assert answer.status_code == 403
    assert "faden deploy --local-node" in answer.json()["detail"]
    assert await service._dao.get_node_by_agent_id(body["agent_id"]) is None


async def test_a_request_approved_before_the_server_had_its_hosts_address_gets_403_at_collect(
    service: NodeControlService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "this_host_address", "")
    name = _name()
    asked = await service.request_join(agent_id=name, host="127.0.0.1", capabilities={}, version="0.3.1", source_ip="192.0.2.9")
    await service.decide_join_request(request_id=uuid.UUID(asked["id"]), approve=True, decided_by=None)
    monkeypatch.setattr(settings, "this_host_address", "10.9.8.7")
    application = get_app()
    application.dependency_overrides[get_node_control_service] = lambda: service
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        answer = await client.post(f"/api/admin/system/nodes/join-requests/{asked['id']}/collect",
                                   json={"poll_secret": asked["poll_secret"]})
    assert answer.status_code == 403
    assert "faden deploy --local-node" in answer.json()["detail"]
    assert await service._dao.get_node_by_agent_id(name) is None
