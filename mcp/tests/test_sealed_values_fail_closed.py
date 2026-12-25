"""A stored header or env value that no key in .env opens fails closed.

It read as its ciphertext (EncryptedText), or as None (EncryptedJSON): the
server connected with no headers, or with the ciphertext as a header, and a
later edit merged into nothing. It now reads as ``Unreadable``: whatever uses
it gets ``UnreadableValueError`` with what to do, it is never written back,
the server does not connect, and the admin list still loads and marks it.
Plain values from before encryption read as before.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from faden_mcp.db import crypto
from faden_mcp.db.crypto import (
    EncryptedJSON,
    EncryptedText,
    Unreadable,
    UnreadableValueError,
)
from faden_mcp.services import connection_manager
from faden_mcp.services.connection_manager import MCPConnectionManager
from faden_mcp.services.transport.base import MCPConnectError
from faden_mcp.web.api.admin import views as admin
from faden_mcp.web.api.admin.schemas import UpdateServerRequest
from faden_mcp.web.api.internal import views as internal
from faden_mcp.web.application import _unopened_value

TOKEN = {"Authorization": "Bearer t0ken"}
MESSAGE = (
    "A stored value of this MCP server does not open with the keys in .env. "
    "Put back the .env it was saved with, or run faden secrets clear-unreadable "
    "and enter the server's headers or environment again "
    "(Help: Backups, The key record)."
)
DAMAGED = (
    "A stored value of this MCP server (headers or environment) is damaged "
    "and cannot be read. Delete the server and add it again."
)


@pytest.fixture(autouse=True)
def _keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test sets its own key; the globals are restored after."""
    monkeypatch.setattr(crypto, "_key_provider", None)
    monkeypatch.setattr(crypto, "_previous_provider", None)


def _sealed_under(key: str) -> tuple[str, str]:
    crypto.configure(key)
    return (
        EncryptedJSON("mcp-server-headers").process_bind_param(TOKEN, None) or "",
        EncryptedText("t").process_bind_param("Bearer t0ken", None) or "",
    )


def test_the_message_is_the_agreed_one() -> None:
    """Word for word as agreed, with the command and the Help pages."""
    assert UnreadableValueError.MESSAGE == MESSAGE
    assert UnreadableValueError.DAMAGED == DAMAGED


def test_a_value_that_opens_into_no_utf8_or_no_json_is_damaged() -> None:
    """The key check does not count these: they say to add the server again."""
    crypto.configure("the key")
    fernet = crypto._fernet_for("mcp-server-headers")  # noqa: SLF001
    assert fernet is not None
    no_utf8 = fernet.encrypt(b"\xff\xfe").decode("ascii")
    no_json = fernet.encrypt(b"not json").decode("ascii")
    for value in (
        EncryptedJSON("mcp-server-headers").process_result_value(no_utf8, None),
        EncryptedJSON("mcp-server-headers").process_result_value(no_json, None),
        EncryptedJSON("mcp-server-headers").process_result_value("not json", None),
        EncryptedText("mcp-server-headers").process_result_value(no_utf8, None),
    ):
        assert isinstance(value, Unreadable) and value.damaged
        with pytest.raises(UnreadableValueError, match="Delete the server"):
            dict(value)  # type: ignore[call-overload]
    sealed, _ = _sealed_under("another key")
    crypto.configure("the key")
    other = EncryptedJSON("mcp-server-headers").process_result_value(sealed, None)
    assert isinstance(other, Unreadable) and not other.damaged


@pytest.mark.parametrize("later", ["another key", ""])
def test_a_value_sealed_under_another_key_or_with_none_set_is_unreadable(
    later: str,
) -> None:
    """Never the ciphertext or None; every use raises."""
    as_json, as_text = _sealed_under("the key it was saved with")
    if later:
        crypto.configure(later)
    else:
        crypto._key_provider = None  # noqa: SLF001  (no key set)
    for value in (
        EncryptedJSON("mcp-server-headers").process_result_value(as_json, None),
        EncryptedText("t").process_result_value(as_text, None),
    ):
        assert isinstance(value, Unreadable), "never the ciphertext, never None"
        for use in (
            bool,
            len,
            list,
            sorted,
            lambda v: v["Authorization"],
            dict,
            lambda v: v.items(),
        ):
            with pytest.raises(UnreadableValueError, match="clear-unreadable"):
                use(value)


def test_an_unreadable_value_is_never_written_back() -> None:
    """Saving it again would replace the stored value."""
    crypto.configure("a key")
    for column in (EncryptedJSON("mcp-server-headers"), EncryptedText("t")):
        with pytest.raises(UnreadableValueError):
            column.process_bind_param(Unreadable("mcp-server-headers"), None)  # type: ignore[arg-type]


def test_what_opens_and_plain_values_from_before_read_as_before() -> None:
    """Sealed with the key set, or plain from before encryption."""
    as_json, as_text = _sealed_under("the key")
    assert (
        EncryptedJSON("mcp-server-headers").process_result_value(as_json, None) == TOKEN
    )
    assert EncryptedText("t").process_result_value(as_text, None) == "Bearer t0ken"
    plain = '{"Authorization":"Bearer t0ken"}'
    assert (
        EncryptedJSON("mcp-server-headers").process_result_value(plain, None) == TOKEN
    )
    assert (
        EncryptedText("t").process_result_value("Bearer t0ken", None) == "Bearer t0ken"
    )
    crypto._key_provider = None  # noqa: SLF001  (no key set at all)
    assert (
        EncryptedJSON("mcp-server-headers").process_result_value(plain, None) == TOKEN
    )
    assert isinstance(
        EncryptedJSON("mcp-server-headers").process_result_value("not json", None),
        Unreadable,
    )


def _server(**values: Any) -> SimpleNamespace:
    now = datetime.now(timezone.utc)
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "name": "github",
        "transport": "streamable_http",
        "status": "active",
        "url": "http://mcp-github:8080/mcp",
        "command_json": None,
        "args_json": [],
        "working_dir": None,
        "tool_prefix": "gh",
        "pii_mode": "allow",
        "enabled": True,
        "timeout_sec": 60,
        "heartbeat_interval_sec": 30,
        "tenant_id": "default",
        "headers_json_encrypted": TOKEN,
        "env_json_encrypted": None,
        "settings_schema_json": None,
        "created_at": now,
        "updated_at": now,
        "last_discovery_at": None,
        "last_error": None,
        "tools": [],
    }
    fields.update(values)
    return SimpleNamespace(**fields)


@pytest.mark.asyncio
async def test_the_server_is_not_connected_with_what_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No adapter is made; the reason is the message."""
    made: list[object] = []
    monkeypatch.setattr(connection_manager, "_create_adapter", made.append)
    for sealed, said in (
        ({"headers_json_encrypted": Unreadable("h")}, MESSAGE),
        ({"env_json_encrypted": Unreadable("e")}, MESSAGE),
        ({"env_json_encrypted": Unreadable("e", damaged=True)}, DAMAGED),
    ):
        with pytest.raises(MCPConnectError) as refused:
            await MCPConnectionManager().start(_server(**sealed))  # type: ignore[arg-type]
        assert str(refused.value) == said
    assert made == []
    assert admin._reason(MCPConnectError(MESSAGE), _server()) == MESSAGE  # noqa: SLF001  (recorded as is)


def test_the_admin_list_still_shows_it_marked() -> None:
    """Status error, the message, no names; the others as they are."""
    fine = admin._server_to_response(_server())  # noqa: SLF001
    assert (fine.unreadable, fine.header_names, fine.status) == (
        False,
        ["Authorization"],
        "active",
    )
    marked = admin._server_to_response(_server(headers_json_encrypted=Unreadable("h")))  # noqa: SLF001
    assert (marked.unreadable, marked.status, marked.last_error) == (
        True,
        "error",
        MESSAGE,
    )
    assert marked.header_names == [] and marked.env_names == []
    damaged = admin._server_to_response(  # noqa: SLF001
        _server(
            headers_json_encrypted=Unreadable("h"),
            env_json_encrypted=Unreadable("e", damaged=True),
        ),
    )
    assert (damaged.unreadable, damaged.last_error) == (True, DAMAGED)


class _Dao:
    def __init__(
        self,
        server: SimpleNamespace,
        tool: SimpleNamespace | None = None,
    ) -> None:
        self.server, self.tool, self.updated = server, tool, False

    async def get_server(self, _server_id: object) -> SimpleNamespace:
        return self.server

    async def get_tool_by_qualified_name(self, **_kw: object) -> SimpleNamespace | None:
        return self.tool

    async def update_server(self, *_a: object, **_kw: object) -> SimpleNamespace:
        self.updated = True
        return self.server


@pytest.mark.parametrize(
    "body",
    [{"headers": {"Authorization": "Bearer new"}}, {"env": {"TOKEN": "x"}}],
)
@pytest.mark.asyncio
async def test_a_change_is_not_merged_into_what_nothing_opens(
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, Any],
) -> None:
    """409; nothing is stored."""
    dao = _Dao(
        _server(
            headers_json_encrypted=Unreadable("h"),
            env_json_encrypted=Unreadable("e"),
        ),
    )
    monkeypatch.setattr(admin, "MCPDao", lambda _session: dao)
    with pytest.raises(HTTPException) as refused:
        await admin.update_server(
            uuid.uuid4(),
            UpdateServerRequest(**body),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),  # type: ignore[arg-type]
        )
    assert (refused.value.status_code, refused.value.detail) == (409, MESSAGE)
    assert dao.updated is False

    dao.server.headers_json_encrypted = Unreadable("h", damaged=True)
    dao.server.env_json_encrypted = Unreadable("e", damaged=True)
    with pytest.raises(HTTPException) as damaged:
        await admin.update_server(
            uuid.uuid4(),
            UpdateServerRequest(**body),
            SimpleNamespace(),
            SimpleNamespace(),
            SimpleNamespace(),  # type: ignore[arg-type]
        )
    assert (damaged.value.status_code, damaged.value.detail) == (409, DAMAGED)


@pytest.mark.asyncio
async def test_a_call_to_it_fails_with_what_to_do(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """502 with a text for a chat, the message in the log; another server says so."""
    server = _server(headers_json_encrypted=Unreadable("h"))
    tool = SimpleNamespace(
        enabled=True,
        server_id=server.id,
        upstream_name="search",
        raw_schema_json={},
    )
    monkeypatch.setattr(internal, "MCPDao", lambda _session: _Dao(server, tool))
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(connection_manager=MCPConnectionManager()),
        ),
    )
    with pytest.raises(HTTPException) as failed:
        await internal.call_tool(
            internal.ToolCallRequest(qualified_name="gh.search"),
            request,
            SimpleNamespace(),  # type: ignore[arg-type]
        )
    assert (failed.value.status_code, failed.value.detail) == (502, internal.UNUSABLE)
    for told in ("clear-unreadable", ".env", "secrets", "key"):
        assert told not in failed.value.detail, "no key, command or path in a chat"
    assert MESSAGE in caplog.text

    server.headers_json_encrypted = TOKEN  # another reason it is not connected
    with pytest.raises(HTTPException) as other:
        await internal.call_tool(
            internal.ToolCallRequest(qualified_name="gh.search"),
            request,
            SimpleNamespace(),  # type: ignore[arg-type]
        )
    assert other.value.detail == "Server not connected."


@pytest.mark.asyncio
async def test_any_other_use_answers_409_with_what_to_do() -> None:
    """The application's handler for any route that uses one."""
    answer = await _unopened_value(SimpleNamespace(), UnreadableValueError("h"))  # type: ignore[arg-type]
    assert answer.status_code == 409
    assert MESSAGE.encode() in answer.body
    damaged = await _unopened_value(
        SimpleNamespace(),  # type: ignore[arg-type]
        UnreadableValueError("h", damaged=True),
    )
    assert DAMAGED.encode() in damaged.body
