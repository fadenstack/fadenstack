"""The machine profile reaches the agent with a revision, and the agent confirms it.

The server sends ``{"profile": ..., "revision": ...}`` on assign, edit, unassign and delete, and the
profile in ``hello_ack``. The agent stores the profile and answers with the revision, so the server
can show the profile as applied on this machine. A 0.7.4 server sent the profile itself as the
payload, on assign only, and no revision: the agent still reads it.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from faden_agent.dispatcher import CommandDispatcher, synced_profile
from faden_agent.event_buffer import EventBuffer
from faden_agent.policy_guard import PolicyGuard
from faden_agent.state_store import StateStore
from faden_agent.stream_client import StreamClient

PROFILE = {
    "id": "6d0c1a2b-0000-4000-8000-000000000001",
    "name": "gpu-default",
    "update_config": {"reboot_policy": "never", "firmware_enabled": False},
}


def _dispatcher(tmp_path: Path) -> tuple[CommandDispatcher, StateStore]:
    store = StateStore(tmp_path / "state.json")
    dispatcher = CommandDispatcher(
        state_store=store,
        runtime_manager=MagicMock(),
        policy_guard=PolicyGuard(),
        events=EventBuffer(),
        on_refresh_inventory=MagicMock(),
    )
    return dispatcher, store


async def _sync(dispatcher: CommandDispatcher, payload: dict[str, Any], command_id: str = "s-1") -> dict[str, Any]:
    return await dispatcher.handle(
        {"id": command_id, "command_type": "sync_node_profile", "payload": payload}, AsyncMock(),
    )


@pytest.mark.asyncio
async def test_the_profile_is_stored_and_its_revision_confirmed(tmp_path: Path) -> None:
    dispatcher, store = _dispatcher(tmp_path)
    result = await _sync(dispatcher, {"profile": PROFILE, "revision": "rev-3"})
    assert result["success"] is True
    assert result["result"] == {"synced": True, "revision": "rev-3"}
    assert store.state.profile == PROFILE
    assert StateStore(tmp_path / "state.json").state.profile == PROFILE, "kept on disk"


@pytest.mark.asyncio
async def test_none_unassigns(tmp_path: Path) -> None:
    dispatcher, store = _dispatcher(tmp_path)
    await _sync(dispatcher, {"profile": PROFILE, "revision": "rev-3"})
    result = await _sync(dispatcher, {"profile": None, "revision": "none"}, command_id="s-2")
    assert result["result"] == {"synced": True, "revision": "none"}
    assert store.state.profile is None
    assert update_settings_read_by_system_updates(store) == {}


@pytest.mark.asyncio
async def test_a_0_7_4_server_sent_the_profile_itself_and_no_revision(tmp_path: Path) -> None:
    dispatcher, store = _dispatcher(tmp_path)
    result = await _sync(dispatcher, PROFILE)
    assert result["result"] == {"synced": True, "revision": None}
    assert store.state.profile == PROFILE
    assert update_settings_read_by_system_updates(store) == PROFILE["update_config"]


def test_what_is_not_a_profile_is_read_as_none() -> None:
    assert synced_profile({}) == (None, None)
    assert synced_profile({"profile": "gpu-default", "revision": 3}) == (None, None)
    assert synced_profile({"profile": PROFILE, "revision": ""}) == (PROFILE, None)
    assert synced_profile({"name": "no id or sections"}) == (None, None)


def update_settings_read_by_system_updates(store: StateStore) -> dict[str, Any]:
    """What the dispatcher hands the system updates (``check_system_updates``, ``apply_system_updates``)."""
    return (store.state.profile or {}).get("update_config") or {}


class _Socket:
    def __init__(self, incoming: list[dict[str, Any]]) -> None:
        self.sent: list[dict[str, Any]] = []
        self._incoming = list(incoming)

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def recv(self) -> str:
        from websockets.exceptions import ConnectionClosedOK

        if not self._incoming:
            raise ConnectionClosedOK(None, None)
        return json.dumps(self._incoming.pop(0))


def _client(tmp_path: Path) -> StreamClient:
    client = StreamClient.__new__(StreamClient)
    client._config = SimpleNamespace(require_signed_commands="auto")  # type: ignore[attr-defined]
    client._state = StateStore(tmp_path / "state.json")  # type: ignore[attr-defined]
    client._send_lock = asyncio.Lock()  # type: ignore[attr-defined]
    return client


@pytest.mark.asyncio
async def test_hello_ack_brings_the_profile(tmp_path: Path) -> None:
    client = _client(tmp_path)
    hello = {"type": "hello_ack", "commands": [], "profile": PROFILE}
    await client._receive_loop(_Socket([hello]))  # type: ignore[arg-type]
    assert client._state.state.profile == PROFILE

    await client._receive_loop(_Socket([{"type": "hello_ack", "commands": [], "profile": None}]))  # type: ignore[arg-type]
    assert client._state.state.profile is None
