"""A chat's attached pictures past the limit of one request stay behind, and the chat says so (``picture_check.Room``).

The gateway adds the pictures of the chat and of its project to every turn. The person cannot leave one out of a
question, so a chat with too many must not refuse every message. The newest pictures go, the others are named to
the model and to the chat (``faden.attachment_left_out``, ``reason: picture_limit``). The pictures a client sends
in the question take their room first. A picture that cannot be read is left out in the same way.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import AttachmentScope, ChatAttachment, ExtractionStatus
from faden_gateway.services.gateway.context_assembler import AssembledContext, ContextAssembler
from faden_gateway.services.gateway.picture_check import Room
from faden_gateway.settings import settings
from tests.pictures import data_url, gif, gif_text, jpeg, png, with_texts
from tests.test_context_budget import _Dao
from tests.test_faden_events import EVENTS
from tests.test_gateway_chat_pictures import VISION, _chat, _events, _image_urls, _system_text
from tests.test_gateway_pipeline_combined import ALIAS, _model_answers, _token

OVER = "the pictures together are over the limit for one request"
UNREADABLE = "the picture could not be read"


class _Files:
    """A file store with the pictures by name, and the names that were read."""

    def __init__(self, **files: bytes) -> None:
        self.files, self.read = files, []

    async def get_bytes(self, key: str) -> bytes:
        self.read.append(key)
        return self.files[key]


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "media_max_pictures", 3)
    monkeypatch.setattr(settings, "media_max_picture_pixels", 1_000)


def _attached(name: str, *, project: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), filename=name, storage_key=name, content_type="image/png", extracted_text=None,
        extraction_status=ExtractionStatus.SKIPPED, truncated=False,
        session_id=None if project else uuid.uuid4(), project_id=uuid.uuid4() if project else None,
    )


async def _assemble(
    files: _Files, own: list[str], project: list[str] = (), *, times: int = 1, **how: Any,
) -> AssembledContext:
    dao = _Dao([], own_files=[_attached(n) for n in own], project_files=[_attached(n, project=True) for n in project])
    assembler = ContextAssembler(dao=dao, file_store=files, **how)  # type: ignore[arg-type]
    for _ in range(times):
        result = await assembler.assemble(
            session_id=uuid.uuid4(), tenant_id="t", user_id="u",
            current_messages=[{"role": "user", "content": "What is in them?"}],
            project=SimpleNamespace(id=uuid.uuid4(), system_instructions=None) if project else None,
        )
    return result


def _names(files: list[Any]) -> list[str]:
    return [f.filename for f in files]


def _notes(result: AssembledContext) -> list[str]:
    return [m["content"] for m in result.messages if m["role"] == "system"]


@pytest.mark.anyio
async def test_the_newest_pictures_go_and_the_others_are_named() -> None:
    files = _Files(a=png(), b=png(), c=png(), d=png(), e=png())
    result = await _assemble(files, ["a", "b", "c", "d", "e"])

    assert _names(result.attachments_used) == ["c", "d", "e"], "in the order they were attached"
    assert _names(result.pictures_over_limit) == ["a", "b"]
    assert _notes(result) == [f"[Attached image: {n} -- not sent: {OVER}.]" for n in "ab"]
    assert files.read == ["e", "d", "c"], "the ones past the number are not even read"


@pytest.mark.anyio
async def test_the_chats_own_pictures_go_before_the_projects() -> None:
    files = _Files(own1=png(), own2=png(), team1=png(), team2=png())
    result = await _assemble(files, ["own1", "own2"], ["team1", "team2"])

    assert _names(result.attachments_used) == ["team2", "own1", "own2"]
    assert _names(result.pictures_over_limit) == ["team1"]


@pytest.mark.anyio
async def test_a_picture_too_large_for_the_room_left_takes_none_of_it() -> None:
    files = _Files(small=png(10, 10), poster=jpeg(30, 30), icon=gif(20, 20))
    result = await _assemble(files, ["small", "poster", "icon"])

    assert _names(result.attachments_used) == ["small", "icon"]
    assert _names(result.pictures_over_limit) == ["poster"]


@pytest.mark.anyio
async def test_pictures_that_cannot_be_read_are_named_and_take_no_room() -> None:
    files = _Files(a=png(), b=png()[:20], c=b"%!PS-Adobe-3.0", d=png(), e=png())
    result = await _assemble(files, ["a", "b", "c", "lost", "d", "e"])

    assert _names(result.attachments_used) == ["a", "d", "e"]
    assert _names(result.pictures_unreadable) == ["b", "c", "lost"]
    assert result.pictures_over_limit == []
    assert _notes(result) == [f"[Attached image: {n} -- not sent: {UNREADABLE}.]" for n in ("b", "c", "lost")]


@pytest.mark.anyio
@pytest.mark.parametrize("times", [1, 2])
async def test_no_picture_is_read_once_the_steps_are_used_up(times: int) -> None:
    files = _Files(a=png(), b=png(), endless=with_texts(gif(), gif_text(20_000, size=1)), d=png())
    result = await _assemble(files, ["a", "b", "endless", "d"], times=times, room=Room(pictures=3, pixels=1_000))

    assert _names(result.attachments_used) == ["d"]
    assert _names(result.pictures_unreadable) == ["endless"]
    assert _names(result.pictures_over_limit) == ["a", "b"]
    assert files.read == ["d", "endless"] * times


@pytest.mark.anyio
async def test_the_clients_pictures_leave_less_room_also_when_the_context_is_built_twice() -> None:
    room = Room(pictures=1, pixels=1_000)
    for times in (1, 2):
        result = await _assemble(_Files(a=png(), b=png()), ["a", "b"], times=times, room=room)
        assert (_names(result.attachments_used), _names(result.pictures_over_limit)) == (["b"], ["a"])
    assert room == Room(pictures=1, pixels=1_000), "the request's room is not used up by building the context"


@pytest.mark.anyio
async def test_nothing_is_read_for_a_model_that_does_not_take_pictures() -> None:
    async def no_vision() -> bool:
        return False

    files = _Files(a=png(), b=png(), c=png(), d=png())
    result = await _assemble(files, ["a", "b", "c", "d"], vision=no_vision)

    assert files.read == []
    assert _names(result.pictures_left_out) == ["a", "b", "c", "d"]
    assert result.pictures_over_limit == [] and result.pictures_unreadable == []


# ── the route ─────────────────────────────────────────────────────────


async def _attach(db: AsyncSession, sid: uuid.UUID, names: list[str]) -> None:
    start = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    for minute, name in enumerate(names):
        db.add(ChatAttachment(
            tenant_id="tenant-a", user_id="user-1", session_id=sid, filename=name, content_type="image/png",
            size_bytes=1, storage_key=name, extraction_status=ExtractionStatus.SKIPPED,
            scope=AttachmentScope.SESSION, created_at=start + timedelta(minutes=minute),
        ))
    await db.commit()


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
async def test_a_chat_with_too_many_pictures_still_answers_and_says_which_stayed_behind(
    stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two pictures of the question and one of the chat's four: three altogether, as the limit says."""
    sid, _ = await _chat(fastapi_app, db_session, VISION)
    files = {"old.png": png(1, 2), "torn.png": png()[:20], "older.png": png(1, 3), "new.png": png(1, 4)}
    fastapi_app.state.chat_file_store = _Files(**files)
    await _attach(db_session, sid, list(files))
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, "Cats.", sent)
    own = [data_url(png(2, 2)), data_url(jpeg(3, 3), "image/jpeg")]

    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}", **EVENTS}, json={
        "model": ALIAS, "session_id": str(sid), "stream": stream, "messages": [{"role": "user", "content": [
            {"type": "text", "text": "What is in them?"},
            *[{"type": "image_url", "image_url": {"url": url}} for url in own],
        ]}],
    })

    assert r.status_code == 200, r.text
    assert _image_urls(sent[0]) == [data_url(files["new.png"]), *own]
    assert _system_text(sent[0]).count("-- not sent: ") == 3
    told = [(e["value"]["filename"], e["value"]["reason"], e["value"]["message"]) for e in _events(r, stream=stream)]
    newest = "The chat's newest pictures go first."
    assert told == [
        ("old.png", "picture_limit", f"old.png was not sent: {OVER}. {newest}"),
        ("torn.png", "picture_limit", f"torn.png was not sent: {OVER}. {newest}"),
        ("older.png", "picture_limit", f"older.png was not sent: {OVER}. {newest}"),
    ], "past the number nothing is read, so torn.png is not known to be torn"


@pytest.mark.anyio
async def test_a_torn_picture_no_longer_stops_the_chat(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid, _ = await _chat(fastapi_app, db_session, VISION)
    fastapi_app.state.chat_file_store = _Files(**{"torn.png": png()[:20]})
    await _attach(db_session, sid, ["torn.png"])
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, "I see none.", sent)

    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}", **EVENTS}, json={
        "model": ALIAS, "session_id": str(sid), "messages": [{"role": "user", "content": "What is in it?"}],
    })

    assert r.status_code == 200, r.text
    assert _image_urls(sent[0]) == []
    [event] = _events(r, stream=False)
    assert event["value"]["reason"] == "picture_unreadable"
    assert event["value"]["message"] == (
        f"torn.png was not sent: {UNREADABLE}. Save it as PNG or JPEG and attach it again."
    )
