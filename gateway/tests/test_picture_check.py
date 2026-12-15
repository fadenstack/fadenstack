"""What a chat request may carry besides text (``picture_check``; release plan §12.3, vLLM 0.31.0 advisories).

GHSA-h3rc-j82p-2c3h: vLLM opens a picture by its own first bytes, so an EPS file labelled ``image/png`` reaches
Ghostscript where the image has it. GHSA-6757-hggm-hp2w: a forged multimodal shared-memory handle reaches
``pickle.loads`` on a worker. The gateway lets through PNG, JPEG, WebP and GIF only, and drops what names a
multimodal item held elsewhere. It takes only so many pictures a request, and so many pixels together, and no
sound or video.
"""

from __future__ import annotations

import asyncio
import base64
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from faden_gateway.db.models.gateway import ProviderType
from faden_gateway.services.gateway import llm_adapter, picture_check
from faden_gateway.services.gateway.errors import GatewayError
from faden_gateway.settings import Settings, settings
from tests.pictures import data_url as _data
from tests.pictures import gif, gif_text, jpeg, png, webp, with_texts
from tests.test_agent_routes import URL as AGENT_URL
from tests.test_agent_routes import _chat as _agent_chat
from tests.test_agent_routes import _headers as _agent_headers
from tests.test_agent_routes import _model as _agent_model
from tests.test_agent_routes import backend  # noqa: F401 - the fixture the agent route needs
from tests.test_gateway_pipeline_combined import ALIAS, _model_answers, _Observability, _seed, _token

PNG, JPEG, WEBP, GIF = png(), jpeg(), webp(), gif()
#: A model whose runtime marks its answers: the gateway asks for several of them one by one (answer_variety.py).
WATERMARK = {"watermark": {"algorithm": "gumbel", "key_version": 2, "context_width": 4}}
EPS = b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 1 1\n"
EPS_BINARY = b"\xc5\xd0\xd3\xc6\x20\x00\x00\x00"


def _picture(raw: bytes) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": _data(raw)}}


def _payload(*parts: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"model": "m", "messages": [{"role": "user", "content": [{"type": "text", "text": "Look"}, *parts]}],
            **extra}


def _refusal(payload: dict[str, Any]) -> GatewayError:
    with pytest.raises(GatewayError) as refused:
        picture_check.checked(payload)
    assert refused.value.status_code == 400
    return refused.value


@pytest.mark.parametrize(("raw", "kind"), [(PNG, "PNG"), (JPEG, "JPEG"), (WEBP, "WebP"), (GIF, "GIF")])
def test_the_four_formats_pass_by_their_first_bytes_whatever_their_label(raw: bytes, kind: str) -> None:
    assert picture_check.kind_of(raw) == kind
    payload = _payload({"type": "image_url", "image_url": {"url": _data(raw, "image/x-whatever")}})
    assert picture_check.checked(payload) is payload, "nothing to drop: the payload itself"


@pytest.mark.parametrize(
    ("raw", "named"),
    [(EPS, "PostScript (EPS)"), (EPS_BINARY, "PostScript (EPS)"), (b"%PDF-1.7\n", "PDF"), (b"BM6\x00\x00\x00", "BMP"),
     (b"II*\x00\x08\x00", "TIFF"), (b"<svg xmlns='x'/>", "SVG or XML"), (b"hello world", "not a picture")],
)
def test_anything_else_labelled_a_picture_is_refused(raw: bytes, named: str) -> None:
    refused = _refusal(_payload({"type": "image_url", "image_url": {"url": _data(raw, "image/png")}}))

    assert refused.code == "picture_type_not_allowed"
    assert refused.param == "messages[0].content[1]"
    assert named in refused.message and "PNG, JPEG, WebP and GIF" in refused.message


@pytest.mark.parametrize(
    "part",
    [
        {"type": "input_image", "image_url": _data(EPS)},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                     "data": base64.b64encode(EPS).decode()}},
        {"image_url": {"url": _data(EPS)}},
        {"type": "image_url", "image_url": {"url": "data:image/png," + "%25%21PS-Adobe-3.0"}},
    ],
    ids=["responses", "anthropic", "no-type", "not-base64"],
)
def test_every_shape_of_a_picture_part_is_checked(part: dict[str, Any]) -> None:
    assert _refusal(_payload(part)).code == "picture_type_not_allowed"


def test_a_picture_in_any_message_is_checked_and_a_good_one_in_parts_and_alone() -> None:
    payload = {"model": "m", "messages": [
        {"role": "user", "content": {"type": "image_url", "image_url": {"url": _data(PNG)}}},
        {"role": "tool", "tool_call_id": "c", "content": [{"type": "image_url", "image_url": {"url": _data(EPS)}}]},
    ]}
    assert _refusal(payload).param == "messages[1].content[0]"


@pytest.mark.parametrize("part", [
    {"type": "image_url", "image_url": None, "uuid": "sha256:deadbeef"},
    {"type": "image_url", "image_url": {"url": ""}},
    {"type": "image_url", "uuid": "a-cached-item"},
])
def test_a_picture_part_without_data_is_refused(part: dict[str, Any]) -> None:
    assert _refusal(_payload(part)).code == "picture_missing"


def test_a_parts_uuid_and_the_handle_fields_are_dropped_and_the_clients_objects_kept() -> None:
    picture = {"type": "image_url", "image_url": {"url": _data(PNG)}, "uuid": "another-requests-item"}
    caption = {"type": "text", "text": "A cat", "uuid": "x"}
    payload = _payload(picture, caption, features={"kwargs_data": "forged"}, mm_hashes={"image": ["h"]},
                       kwargs_data="x", multi_modal_uuids={"image": ["u"]}, temperature=0.2)

    out = picture_check.checked(payload)

    assert out["messages"][0]["content"][1] == {"type": "image_url", "image_url": {"url": _data(PNG)}}
    assert out["messages"][0]["content"][2] == {"type": "text", "text": "A cat"}, "from a part without media too"
    assert picture_check.HANDLE_FIELDS.isdisjoint(out)
    assert out["temperature"] == 0.2 and out["model"] == "m"
    assert picture["uuid"] == "another-requests-item" and "features" in payload, "the client's objects unchanged"


@pytest.mark.parametrize("kind", ["image_embeds", "audio_embeds", "video_embeds", "prompt_embeds", "image_pil"])
def test_embeddings_and_objects_of_the_server_as_input_are_refused(kind: str) -> None:
    tensor = base64.b64encode(b"PK\x03\x04torch").decode()
    for part in ({"type": kind, kind: tensor}, {kind: tensor}, {"type": "text", "text": "Look", kind: tensor}):
        assert _refusal(_payload(part)).code == "embeds_not_allowed"


SOUND = "data:audio/wav;base64,UklGRg=="
VIDEO = "data:video/mp4;base64,AAAAIGZ0eXA="


@pytest.mark.parametrize(("part", "code"), [
    ({"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}}, "audio_not_allowed"),
    ({"type": "audio_url", "audio_url": {"url": SOUND}}, "audio_not_allowed"),
    ({"type": "video_url", "video_url": {"url": VIDEO}}, "video_not_allowed"),
    ({"type": "video_url", "video_url": {"url": "data:video/jpeg;base64,/9j/,/9j/"}}, "video_not_allowed"),
    ({"type": "video_url", "video_url": {"url": "https://films.example.com/a.mp4"}}, "video_not_allowed"),
    ({"video_url": {"url": VIDEO}}, "video_not_allowed"),
    ({"type": "text", "text": "Look", "video_url": {"url": VIDEO}}, "video_not_allowed"),
    ({"type": "image_url", "image_url": {"url": _data(PNG)}, "video_url": {"url": VIDEO}}, "video_not_allowed"),
    ({"type": "file", "file": {"file_data": VIDEO}}, "video_not_allowed"),
    ({"type": "file", "file": {"file_data": " DATA:Video/mp4;base64,AAAA"}}, "video_not_allowed"),
    ({"type": "file", "file": {"file_data": "AAAA", "format": "video/mp4"}}, "video_not_allowed"),
    ({"type": "document", "source": {"media_type": "audio/mpeg", "data": "AAAA"}}, "audio_not_allowed"),
], ids=[
    "input-audio", "audio-url", "video-url", "video-of-pictures", "video-to-fetch", "no-type", "beside-text",
    "beside-a-picture", "file", "file-spaced", "file-format", "document",
])
def test_sound_and_video_are_refused_wherever_a_part_names_them(part: dict[str, Any], code: str) -> None:
    refused = _refusal(_payload(part))
    assert refused.code == code
    assert refused.param == "messages[0].content[1]"


def test_text_and_files_pass_as_they_are() -> None:
    for payload in (
        {"model": "m", "messages": [{"role": "user", "content": "Hello"}]},
        _payload({"type": "file", "file": {"filename": "plan.pdf", "file_data": "data:application/pdf;base64,JVBERg=="}}),
        _payload({"type": ["not", "a", "name"], "text": "x"}),
    ):
        assert picture_check.checked(payload) is payload


# ── how many, and how large together ──────────────────────────────────


def test_twenty_pictures_go_and_one_more_is_refused() -> None:
    assert Settings.model_fields["media_max_pictures"].default == 20
    payload = _payload(*[_picture(PNG)] * 20)
    assert picture_check.checked(payload) is payload

    refused = _refusal(_payload(*[_picture(PNG)] * 21))
    assert refused.code == "too_many_pictures"
    assert refused.param == "messages[0].content[21]"
    assert "at most 20 pictures" in refused.message


def test_the_pictures_of_every_message_count_together() -> None:
    one = [_picture(PNG)]
    messages = [{"role": role, "content": one} for role in ("user", "assistant", "tool") for _ in range(7)]
    refused = _refusal({"model": "m", "messages": messages})
    assert (refused.code, refused.param) == ("too_many_pictures", "messages[20].content[0]")


def test_the_pixels_of_all_pictures_count_together_not_the_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings.model_fields["media_max_picture_pixels"].default == 178_956_970, "what vLLM takes for one"
    for raw in (png(20_000, 9_000), jpeg(20_000, 9_000), gif(20_000, 9_000), webp(16_000, 12_000)):
        assert len(raw) < 100
        assert _refusal(_payload(_picture(raw))).code == "pictures_too_large"

    monkeypatch.setattr(settings, "media_max_picture_pixels", 1_000)
    fits = _payload(_picture(png(20, 25)), _picture(jpeg(25, 20)))
    assert picture_check.checked(fits) is fits
    refused = _refusal(_payload(_picture(png(20, 25)), _picture(jpeg(25, 20)), _picture(gif(1, 1))))
    assert (refused.code, refused.param) == ("pictures_too_large", "messages[0].content[3]")
    assert "1,000 pixels together" in refused.message


def test_a_part_that_holds_two_pictures_counts_as_two(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "media_max_pictures", 1)
    both = {"type": "image_url", "image_url": {"url": _data(PNG)}, "image": _data(PNG)}
    assert _refusal(_payload(both)).code == "too_many_pictures"


def test_a_picture_whose_size_cannot_be_read_is_refused() -> None:
    refused = _refusal(_payload(_picture(PNG[:20])))
    assert refused.code == "picture_unreadable"
    assert "PNG" in refused.message


def test_the_pictures_of_a_request_share_the_steps_for_reading_their_sizes() -> None:
    """A picture with a long text goes, and ten of them; a request whose texts have no end is refused."""
    long = with_texts(GIF, gif_text(1_500))
    ten = _payload(*[_picture(long)] * 10)
    assert picture_check.checked(ten) is ten

    refused = _refusal(_payload(*[_picture(long)] * 11))
    assert (refused.code, refused.param) == ("picture_unreadable", "messages[0].content[11]")


#: Longer than what is decoded to read its size, and without padding: nothing at its start shows what follows it.
LONG_PNG = PNG + bytes(6_000 - len(PNG) % 3)
LARGE = _data(png(20_000, 9_000)).partition(",")[2]


@pytest.mark.parametrize("url", [
    f"{_data(LONG_PNG)},{LARGE}",
    f"{_data(LONG_PNG)},",
    "data:image/png," + "".join(f"%{byte:02X}" for byte in PNG) + f",{LARGE}",
    _data(LONG_PNG).partition(",")[2] + f",{LARGE}",
], ids=["two", "comma-at-the-end", "percent", "bare-base64"])
def test_a_picture_with_a_comma_in_its_data_is_refused(url: str) -> None:
    """LiteLLM sends what follows the last comma to some providers: not what was read here."""
    assert _refusal(_payload({"type": "image_url", "image_url": {"url": url}})).code == "picture_type_not_allowed"


def test_a_picture_in_percent_encoding_is_read() -> None:
    url = "data:image/png," + "".join(f"%{byte:02X}" for byte in PNG)
    payload = _payload({"type": "image_url", "image_url": {"url": url}})
    assert picture_check.checked(payload) is payload


def test_the_room_left_after_the_clients_pictures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "media_max_pictures", 3)
    monkeypatch.setattr(settings, "media_max_picture_pixels", 1_000)
    room = picture_check.Room.for_request()
    picture_check.checked(_payload(_picture(png(20, 20))), room)

    assert (room.pictures, room.pixels) == (2, 600)
    assert not room.take(601)
    assert (room.pictures, room.pixels) == (2, 600), "one that does not fit takes nothing"
    assert room.take(600) and room.take(0)
    assert not room.take(0), "no picture left"


def test_a_copy_of_the_room_is_used_up_on_its_own() -> None:
    room = picture_check.Room.for_request()
    copy = room.copy()
    assert copy == room

    assert copy.take(5) and copy.steps.take()
    assert copy != room == picture_check.Room.for_request()


def test_no_request_field_changes_how_the_model_server_opens_a_picture() -> None:
    """A request can give vLLM options for reading media and for its picture processor; none is forwarded."""
    forwarded = llm_adapter._DIRECT_BODY_KEYS | set(llm_adapter._OPENAI_PARAMS)  # noqa: SLF001
    assert forwarded.isdisjoint({"media_io_kwargs", "mm_processor_kwargs", *picture_check.HANDLE_FIELDS})


def test_with_the_url_check_off_a_picture_url_goes_on_unchecked_but_counts() -> None:
    url = {"type": "image_url", "image_url": {"url": "https://pictures.example.com/cat.png"}}
    payload = _payload(url)
    assert picture_check.checked(payload) is payload
    assert _refusal(_payload(*[url] * 21)).code == "too_many_pictures"


# ── the route ─────────────────────────────────────────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
async def test_an_eps_labelled_png_is_refused_before_the_model_is_asked(
    stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, "ok", sent)

    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
        "model": ALIAS, "stream": stream,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "What is this?"},
            {"type": "image_url", "image_url": {"url": _data(EPS)}},
        ]}],
    })

    assert r.status_code == 400, r.text
    error = r.json()["error"]
    assert error["code"] == "picture_type_not_allowed"
    assert error["param"] == "messages[0].content[1]"
    assert sent == [], "the model was not asked"


#: What each refused part is called with, on both routes.
REFUSED = {
    "too_many_pictures": [_picture(PNG)] * 21,
    "pictures_too_large": [_picture(png(20_000, 9_000))],
    "picture_unreadable": [_picture(PNG[:20])],
    "audio_not_allowed": [{"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}}],
    "video_not_allowed": [{"type": "video_url", "video_url": {"url": VIDEO}}],
    "embeds_not_allowed": [{"type": "prompt_embeds", "prompt_embeds": "UEsDBA=="}],
}


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
@pytest.mark.parametrize("code", REFUSED)
async def test_what_a_request_may_not_carry_is_refused_on_the_chat_route(
    code: str, stream: bool, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, "ok", sent)

    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
        "model": ALIAS, "stream": stream, "messages": [{"role": "user", "content": REFUSED[code]}],
    })

    assert (r.status_code, r.json()["error"]["code"]) == (400, code), r.text
    assert sent == [], "the model was not asked"


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "streamed"])
@pytest.mark.parametrize("code", REFUSED)
async def test_what_a_request_may_not_carry_is_refused_on_the_agent_route(
    code: str, stream: bool, client: AsyncClient, db_session: AsyncSession, backend: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    sent: list[dict[str, Any]] = []
    _agent_model(monkeypatch, sent)

    r = await client.post(AGENT_URL, headers=_agent_headers(), json=_agent_chat(
        stream=stream, messages=[{"role": "user", "content": REFUSED[code]}],
    ))

    assert (r.status_code, r.json()["error"]["code"]) == (400, code), r.text
    assert sent == []


# ── Embeddings take text only ─────────────────────────────────────


@pytest.fixture
def embedded(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What reached the model server's embeddings API."""
    sent: list[dict[str, Any]] = []

    async def embedding(self: llm_adapter.LLMAdapter, **kwargs: Any) -> llm_adapter.CompletionResult:
        sent.append(kwargs["payload"])
        return llm_adapter.CompletionResult(status_code=200, payload={
            "object": "list", "data": [{"object": "embedding", "index": 0, "embedding": [0.1]}],
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        })

    monkeypatch.setattr(llm_adapter.LLMAdapter, "embedding", embedding)
    return sent


async def _embed(client: AsyncClient, given: Any) -> Any:
    return await client.post("/v1/embeddings", headers={"Authorization": f"Bearer {_token()}"},
                             json={"model": ALIAS, "input": given})


_MESSAGE = {"role": "user", "content": [{"type": "text", "text": "Look"}, _picture(PNG)]}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "given",
    [
        [_MESSAGE], [[_MESSAGE], [_MESSAGE]], _MESSAGE, [{"role": "user", "content": [{"type": "video_url"}]}],
        ["a text", _MESSAGE], [[1, 2], _MESSAGE], ["a text", 3], [[1, "2"]], [["a text"]], [True], [1.5], 7, None,
    ],
    ids=["messages", "message-lists", "one-message", "video", "text-and-message", "tokens-and-message",
         "text-and-token", "token-and-text", "texts-in-a-list", "bool", "float", "number", "nothing"],
)
async def test_embeddings_take_no_messages(
    given: Any, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, embedded: list[dict[str, Any]],
) -> None:
    """vLLM reads chat messages in ``input`` too: their pictures passed none of the checks above."""
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata={"task": "embeddings"})
    fastapi_app.state.gateway_observability = _Observability()

    r = await _embed(client, given)

    assert r.status_code == 400, r.text
    error = r.json()["error"]
    assert error["code"] == "validation_error"
    assert error["message"] == (
        "input: send a text, a list of texts, the token numbers of a text, or a list of such lists"
    )
    assert embedded == [], "the model was not asked"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "given", ["a text", ["a", "b"], [1, 2, 3], [[1, 2], [3]]], ids=["text", "texts", "tokens", "token-lists"],
)
async def test_embeddings_take_the_four_forms_of_a_text(
    given: Any, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, embedded: list[dict[str, Any]],
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata={"task": "embeddings"})
    fastapi_app.state.gateway_observability = _Observability()

    r = await _embed(client, given)

    assert r.status_code == 200, r.text
    assert [payload["input"] for payload in embedded] == [given], "as it was sent"


@pytest.mark.anyio
async def test_a_malformed_embeddings_request_is_a_400(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession,
) -> None:
    """It was a 500: the route let the validation's own error through."""
    r = await client.post("/v1/embeddings", headers={"Authorization": f"Bearer {_token()}"}, json={"input": "a"})
    assert r.status_code == 400, r.text
    assert r.json()["error"]["message"] == "model: Field required"


# ── Several answers to one request ────────────────────────────────


def test_a_picture_is_found_in_any_message_and_in_any_shape() -> None:
    assert not picture_check.has_pictures({})
    assert not picture_check.has_pictures(_payload())
    assert picture_check.has_pictures(_payload(_picture(PNG)))
    assert picture_check.has_pictures({"messages": [
        {"role": "user", "content": {"image_url": {"url": _data(PNG)}}}, {"role": "user", "content": "And now?"},
    ]})


@pytest.mark.anyio
@pytest.mark.parametrize("pictures", [0, 2])
async def test_several_answers_about_pictures_are_asked_for_in_turn(
    pictures: int, fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every call sends all pictures: at once, the model server would open them once per answer together."""
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=WATERMARK)
    fastapi_app.state.gateway_observability = _Observability()
    running = most = asked = 0

    async def completion(self: llm_adapter.LLMAdapter, **kwargs: Any) -> llm_adapter.CompletionResult:
        nonlocal running, most, asked
        running, asked = running + 1, asked + 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        return llm_adapter.CompletionResult(status_code=200, payload={
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "a cat"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    monkeypatch.setattr(llm_adapter.LLMAdapter, "completion", completion)
    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
        "model": ALIAS, "n": 3, "messages": [{"role": "user", "content": [
            *[_picture(PNG)] * pictures, {"type": "text", "text": "What is this?"},
        ]}],
    })

    assert r.status_code == 200, r.text
    assert (len(r.json()["choices"]), asked) == (3, 3)
    assert most == (1 if pictures else 3)


@pytest.mark.anyio
async def test_the_first_answer_that_fails_ends_the_request(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None, node_metadata=WATERMARK)
    fastapi_app.state.gateway_observability = _Observability()
    asked = 0

    async def completion(self: llm_adapter.LLMAdapter, **kwargs: Any) -> llm_adapter.CompletionResult:
        nonlocal asked
        asked += 1
        return llm_adapter.CompletionResult(
            status_code=400, payload={"error": {"message": "no", "type": "invalid_request_error", "code": "x"}},
        )

    monkeypatch.setattr(llm_adapter.LLMAdapter, "completion", completion)
    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
        "model": ALIAS, "n": 3, "messages": [{"role": "user", "content": [_picture(PNG)]}],
    })

    assert r.status_code == 400, r.text
    assert asked == 1


@pytest.mark.anyio
async def test_the_agent_route_names_the_apps_own_position(
    client: AsyncClient, db_session: AsyncSession, backend: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """The agent's instructions go first: a refusal still names the place in the app's own messages (found on .172)."""
    await _seed(db_session, provider=ProviderType.REMOTE_OPENAI, pii=None)
    sent: list[dict[str, Any]] = []
    _agent_model(monkeypatch, sent)

    r = await client.post(AGENT_URL, headers=_agent_headers(), json=_agent_chat(messages=[
        {"role": "user", "content": [{"type": "text", "text": "What is this?"},
                                     {"type": "image_url", "image_url": {"url": _data(EPS)}}]},
    ]))

    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "picture_type_not_allowed"
    assert r.json()["error"]["param"] == "messages[0].content[1]"
    assert sent == []


@pytest.mark.anyio
async def test_a_good_picture_reaches_the_model_without_its_uuid_or_handle_fields(
    fastapi_app: FastAPI, client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed(db_session, provider=ProviderType.VLLM, pii=None)
    fastapi_app.state.gateway_observability = _Observability()
    sent: list[dict[str, Any]] = []
    _model_answers(monkeypatch, "a cat", sent)

    r = await client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {_token()}"}, json={
        "model": ALIAS, "features": {"kwargs_data": {"address": 1, "monotonic_id": 2}}, "mm_hashes": {"image": ["h"]},
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "What is this?"},
            {"type": "image_url", "image_url": {"url": _data(JPEG, "image/jpeg")}, "uuid": "someone-elses"},
        ]}],
    })

    assert r.status_code == 200, r.text
    assert sent, "the model was asked"
    assert picture_check.HANDLE_FIELDS.isdisjoint(sent[0])
    pictures = [p for m in sent[0]["messages"] if isinstance(m["content"], list) for p in m["content"]
                if p.get("type") == "image_url"]
    assert pictures == [{"type": "image_url", "image_url": {"url": _data(JPEG, "image/jpeg")}}]
