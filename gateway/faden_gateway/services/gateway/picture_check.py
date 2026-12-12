"""What a chat request may carry besides text: pictures, by kind and by number; nothing held elsewhere.

**Formats.** vLLM 0.31.0 opens a picture with Pillow's format detection. That goes by the file's own first
bytes, not by the label of its ``data:`` URL: an EPS file labelled ``image/png`` is opened as EPS, which
Pillow hands to Ghostscript where the image has it (GHSA-h3rc-j82p-2c3h, fixed in vLLM 0.32.0). The runtime
images hold no Ghostscript. The gateway still lets through only the four picture formats every model server
and provider takes, by their first bytes: PNG, JPEG, WebP and GIF. Anything else in a picture part is refused
with a 400 before the model is asked (release plan §12.3).

**Number and size.** A model server opens every picture of a request, and a picture takes memory by its width
and height, whatever its file weighs. So one request carries at most ``media_max_pictures`` pictures, and
their pixels together come to at most ``media_max_picture_pixels`` (``picture_size`` reads the size from the
header). More is a 400. A picture whose size cannot be read is refused too, also when reading it would take
more steps than one request gets (``picture_size.Steps``). ASVS 5.0 V5.2.1, V5.2.6, V15.2.2.
A request asked for several answers one by one (``answer_variety``) sends its pictures once per answer: with
pictures, each call waits for the one before it (:func:`has_pictures`).

**Sound and video** are refused: nothing here can say how much one unpacks to, and a video part can hold
pictures that this module would never see. Also where a file part declares one (LiteLLM turns a video file
into a video part for some providers).

**Handles.** vLLM lets a request name a multimodal item instead of sending it: a part's ``uuid`` names an
entry of its processor cache, and the routes of its token-in mode take items by shared-memory handle
(``features``, ``kwargs_data``, ``mm_hashes``; GHSA-6757-hggm-hp2w, a forged handle reaches ``pickle.loads``
on a worker). The gateway serves none of those routes; what a client sends it names no cache entry either: a
part's ``uuid`` and those fields are dropped, and a picture part without data is refused. Parts that carry
serialized embeddings or an object of the server's own are refused: they are not content.

Runs on what leaves, after ``media_fetch.inline``: then every picture the gateway fetched, and every one the
chat adds, is a ``data:`` URL. With ``media_url_check`` off, a picture URL goes on as it is and the model
server fetches it; that one counts, but its format and its size cannot be checked here.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import unquote_to_bytes

from faden_gateway.services.gateway import media_urls, picture_size
from faden_gateway.services.gateway.errors import GatewayError
from faden_gateway.settings import settings

#: The formats a picture may be, by their first bytes.
ALLOWED = ("PNG", "JPEG", "WebP", "GIF")
#: Top-level request fields that name multimodal items held elsewhere (vLLM's token-in routes).
HANDLE_FIELDS = frozenset({"features", "kwargs_data", "mm_hashes", "multi_modal_uuids", "multi_modal_data"})
#: Part keys that name a cached multimodal item instead of carrying it.
_PART_HANDLES = frozenset({"uuid"})
#: Part types that carry serialized tensors, or an object only a caller inside the model server can hold.
_NOT_CONTENT = frozenset({"image_embeds", "audio_embeds", "video_embeds", "prompt_embeds", "image_pil"})
#: The kinds of media no request may carry.
_REFUSED_KINDS = frozenset({"audio", "video"})
#: Where a file part says what it holds, beside the label of its ``data:`` URL.
_DECLARING = frozenset({"format", "media_type", "mime_type"})
#: How much of a picture is read to tell its format: enough for every signature below.
_HEAD = 16


def kind_of(head: bytes) -> str | None:
    """The allowed format *head* starts with, or ``None``."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if head.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "WebP"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "GIF"
    return None


def pixels_of(data: bytes, steps: picture_size.Steps | None = None) -> int | None:
    """The pixels of the picture in *data* once opened; ``None``: another format, or not readable."""
    read = picture_size.bytes_reader(data)
    kind = kind_of(read(0, _HEAD))
    return picture_size.pixels(kind, read, steps) if kind is not None else None


@dataclass(slots=True)
class Room:
    """What one request's pictures may still take: number, pixels together, and steps to read their sizes."""

    pictures: int
    pixels: int
    steps: picture_size.Steps = field(default_factory=picture_size.Steps)

    @classmethod
    def for_request(cls) -> Room:
        """The room of a request without a picture."""
        return cls(pictures=settings.media_max_pictures, pixels=settings.media_max_picture_pixels)

    def copy(self) -> Room:
        """The same room, used up on its own."""
        return replace(self, steps=replace(self.steps))

    def take(self, pixels: int) -> bool:
        """Room for one more picture of *pixels*; ``False``, and nothing taken, when it does not fit."""
        if self.pictures < 1 or pixels > self.pixels:
            return False
        self.pictures -= 1
        self.pixels -= pixels
        return True


def _named(head: bytes) -> str:
    """What a refused picture looks like, for the message."""
    known = (
        ((b"%!PS", b"\xc5\xd0\xd3\xc6"), "PostScript (EPS)"), ((b"%PDF",), "PDF"), ((b"BM",), "BMP"),
        ((b"II*\x00", b"MM\x00*"), "TIFF"), ((b"<svg", b"<?xml"), "SVG or XML"),
    )
    stripped = head.lstrip()
    for signatures, name in known:
        if any(stripped.startswith(s) for s in signatures):
            return name
    return "not a picture of these formats"


def _reader(value: str) -> picture_size.Read | None:
    """The bytes of a picture given as a ``data:`` URL or bare base64; ``None`` for a URL to fetch.

    No bytes for data with a comma in it: LiteLLM takes what follows the last one for some providers, so the
    picture read here would not be the one sent.
    """
    meta, data = ";base64", value
    if value[:5].lower() == "data:":
        meta, _sep, data = value[5:].partition(",")
    elif media_urls._is_source(value):  # noqa: SLF001 -- the same test media_urls uses for a URL
        return None
    if "," in data:
        return picture_size.bytes_reader(b"")
    if meta.lower().endswith(";base64"):
        return picture_size.base64_reader(data)
    return picture_size.bytes_reader(unquote_to_bytes(data))


def _parts(messages: Any) -> Iterator[tuple[int, int, dict[str, Any]]]:
    if not isinstance(messages, list):
        return
    for m, message in enumerate(messages):
        content = message.get("content") if isinstance(message, dict) else None
        parts = [content] if isinstance(content, dict) else content
        if isinstance(parts, list):
            for p, part in enumerate(parts):
                if isinstance(part, dict):
                    yield m, p, part


def _declared(value: Any) -> Iterator[str]:
    """Every media type a file part names: the label of a ``data:`` URL, and the fields beside it."""
    if isinstance(value, str):
        start = value[:256].lstrip().lower()
        if start.startswith("data:"):
            yield start[5:]
    elif isinstance(value, dict):
        for key, inner in value.items():
            if key in _DECLARING and isinstance(inner, str):
                yield inner.strip().lower()
            else:
                yield from _declared(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _declared(inner)


def _kind(part: dict[str, Any]) -> str | None:
    """What *part* carries, by its type, by every media key in it and, for a file, by what it declares.

    The kinds no request may carry come first, so that no other key in the part hides one. ``None``: no media.
    """
    kinds = media_urls.part_kinds(part)
    if "file" in kinds:
        kinds |= {declared.partition("/")[0] for declared in _declared(part)}
    return next((kind for kind in ("video", "audio", "image", "file") if kind in kinds), None)


def _refused(where: str, message: str, code: str) -> GatewayError:
    return GatewayError(
        status_code=400, message=f"{where}: {message}", error_type="invalid_request_error", code=code,
        param=where,
    )


def _check_picture(where: str, part: dict[str, Any], room: Room) -> None:
    # The walk media_urls makes through a part, without what names a cached item (a uuid is not data).
    found = media_urls._strings(_without_handles(part), where)  # noqa: SLF001
    readers = [_reader(text.strip()) for _path, text in found if text.strip()]
    if not readers:
        raise _refused(where, "a picture part carries no picture.", "picture_missing")
    for read in readers:
        # None: a URL the model server fetches (media_url_check off). It counts; its size is not known.
        pixels = _pixels(where, read, room.steps) if read is not None else 0
        if room.pictures < 1:
            why = f"a request takes at most {settings.media_max_pictures} pictures. Send fewer."
            raise _refused(where, why, "too_many_pictures")
        if not room.take(pixels):
            why = (
                f"the pictures of a request may have {settings.media_max_picture_pixels:,} pixels together "
                "(width times height). Send fewer pictures, or smaller ones."
            )
            raise _refused(where, why, "pictures_too_large")


def _pixels(where: str, read: picture_size.Read, steps: picture_size.Steps) -> int:
    """The pixels of the picture *read* gives; a 400 for another format, and for a size not readable."""
    head = read(0, _HEAD)
    kind = kind_of(head)
    if kind is None:
        formats = f"{', '.join(ALLOWED[:-1])} and {ALLOWED[-1]}"
        why = f"only {formats} pictures are taken; this one is {_named(head)}."
        raise _refused(where, why, "picture_type_not_allowed")
    pixels = picture_size.pixels(kind, read, steps)
    if pixels is None:
        why = f"the size of this {kind} picture cannot be read. Save the picture again and send the new file."
        raise _refused(where, why, "picture_unreadable")
    return pixels


def has_pictures(payload: dict[str, Any]) -> bool:
    """Whether a message of *payload* carries a picture."""
    return any(_kind(part) == "image" for _m, _p, part in _parts(payload.get("messages")))


def _without_handles(part: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in part.items() if key not in _PART_HANDLES}


def checked(payload: dict[str, Any], room: Room | None = None) -> dict[str, Any]:
    """*payload* with no multimodal handle in it; :class:`GatewayError` (400) for what it may not carry.

    *room*: what its pictures may take, less what they take afterwards; a request's whole room when not given.
    Copied where something is dropped, never changed in place; *payload* itself when nothing is.
    """
    room = Room.for_request() if room is None else room
    messages = payload.get("messages")
    out_messages: list[Any] | None = None
    for m, p, part in _parts(messages):
        where = f"messages[{m}].content[{p}]"
        if str(part.get("type")) in _NOT_CONTENT or not _NOT_CONTENT.isdisjoint(part):
            why = "embeddings are not taken as input; send the content itself."
            raise _refused(where, why, "embeds_not_allowed")
        kind = _kind(part)
        if kind in _REFUSED_KINDS:
            why = f"{kind} is not taken as input; text and pictures are."
            raise _refused(where, why, f"{kind}_not_allowed")
        if kind == "image":
            _check_picture(where, part, room)
        if _PART_HANDLES.isdisjoint(part):
            continue
        out_messages = list(messages) if out_messages is None else out_messages
        message = dict(out_messages[m])
        content = message["content"]
        if isinstance(content, dict):
            message["content"] = _without_handles(content)
        else:
            content = list(content)
            content[p] = _without_handles(part)
            message["content"] = content
        out_messages[m] = message
    dropped = HANDLE_FIELDS.intersection(payload)
    if out_messages is None and not dropped:
        return payload
    out = {key: value for key, value in payload.items() if key not in HANDLE_FIELDS}
    if out_messages is not None:
        out["messages"] = out_messages
    return out
