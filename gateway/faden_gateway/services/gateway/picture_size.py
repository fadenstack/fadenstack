"""How large a picture is once it is opened, read from its header; the picture itself is never decoded.

A few bytes can stand for hundreds of megabytes: the size in memory follows the width and the height a file
names, not the size of the file. So both are read here, before a model server opens the file.

What counts is the size the model server will find. Its library (Pillow) does not always take the first one a
file names: the last of two PNG headers counts, and a GIF grows to its first frame. The readers below follow
the same path. Where a file is built so that two readers could disagree (two headers, a block where none
belongs), they give no size at all, and the caller refuses the picture.

Works on a *read* function (``read(offset, count)``), so a picture in base64 is decoded only where it is read.

A file is read block by block, and it decides itself how many blocks it has. :class:`Steps` counts them, with
one count for every loop here and for every picture of a request: what a request costs does not follow what
its files hold (ASVS 5.0 V15.2.2).
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
from dataclasses import dataclass

#: ``read(offset, count)``: at most *count* bytes from *offset*; fewer at the end of the file.
Read = Callable[[int, int], bytes]

#: Blocks looked at for one request before giving up. A photo has some dozens before its picture starts, a GIF
#: with a long text about a thousand.
MAX_STEPS = 16_384
#: Groups of four base64 characters decoded at a time (three bytes each).
_WINDOW = 1024

#: JPEG markers that name the size: the frame headers, and DHP, which Pillow reads the same way.
_JPEG_SIZE = frozenset({0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF, 0xDE})
#: JPEG markers of segments to skip, by their length: tables, APPn (EXIF with its preview) and comments.
_JPEG_SKIP = frozenset({0xC4, 0xCC, 0xDB, 0xDC, 0xDD, 0xDF, 0xFE, *range(0xE0, 0xF0)})
_JPEG_SCAN = 0xDA


@dataclass(slots=True)
class Steps:
    """The blocks that may still be looked at."""

    left: int = MAX_STEPS

    def take(self) -> bool:
        """One more block; ``False`` when none is left."""
        if self.left < 1:
            return False
        self.left -= 1
        return True


def bytes_reader(data: bytes) -> Read:
    """*data* as a *read* function."""
    return lambda offset, count: data[offset : offset + count]


def base64_reader(text: str) -> Read:
    """The bytes *text* stands for, decoded where they are read; nothing for text that is not base64."""
    if any(space in text for space in " \t\r\n"):
        text = "".join(text.split())
    if text.find("=", 0, max(len(text) - 2, 0)) != -1:
        text = ""  # padding inside: where one reader stops, another goes on
    window, start = b"", 0

    def read(offset: int, count: int) -> bytes:
        nonlocal window, start
        if not start <= offset <= offset + count <= start + len(window):
            start = offset - offset % 3
            first = start // 3 * 4
            window = _decoded(text[first : first + _WINDOW * 4])
        return window[offset - start : offset - start + count]

    return read


def _decoded(chunk: str) -> bytes:
    try:
        return base64.b64decode(chunk[: len(chunk) - len(chunk) % 4], validate=True)
    except (binascii.Error, ValueError):
        return b""


def pixels(kind: str, read: Read, steps: Steps | None = None) -> int | None:
    """Width times height of a picture of *kind* (``picture_check.kind_of``); ``None``: not readable.

    *steps*: what the pictures of the request may still take, less what this one takes; a whole count when not
    given.
    """
    reader = {"PNG": _png, "JPEG": _jpeg, "WebP": _webp, "GIF": _gif}.get(kind)
    size = reader(read, Steps() if steps is None else steps) if reader is not None else None
    if size is None or size[0] < 1 or size[1] < 1:
        return None
    return size[0] * size[1]


def _png(read: Read, steps: Steps) -> tuple[int, int] | None:
    """IHDR, which must come first and once: Pillow takes the last one before the picture's data."""
    head = read(8, 16)
    if len(head) < 16 or head[4:8] != b"IHDR":
        return None
    size = int.from_bytes(head[8:12]), int.from_bytes(head[12:16])
    at = 8
    while steps.take():
        chunk = read(at, 8)
        if len(chunk) < 8 or chunk[4:] == b"IEND":
            return None
        if chunk[4:] in (b"IDAT", b"fdAT"):
            return size
        if chunk[4:] == b"IHDR" and at != 8:
            return None
        at += 12 + int.from_bytes(chunk[:4])  # length, type and checksum around the data
    return None


def _jpeg(read: Read, steps: Steps) -> tuple[int, int] | None:
    """The one frame header before the first scan; other segments are skipped, with the previews they hold."""
    at, size = 2, None
    while steps.take():
        marker = read(at, 4)
        if len(marker) < 4:
            return None
        if marker[0] != 0xFF or marker[1] == 0xFF:
            at += 1  # bytes between segments, and fill bytes before a marker: passed over, as Pillow does
            continue
        if marker[1] == 0x00:
            at += 2
            continue
        if marker[1] == _JPEG_SCAN:
            return size
        length = int.from_bytes(marker[2:])
        if length < 2:
            return None
        if marker[1] in _JPEG_SIZE:
            frame = read(at + 4, 5)
            if size is not None or length < 8 or len(frame) < 5:
                return None
            size = int.from_bytes(frame[3:5]), int.from_bytes(frame[1:3])
        elif marker[1] not in _JPEG_SKIP:
            return None
        at += 2 + length
    return None


def _gif(read: Read, steps: Steps) -> tuple[int, int] | None:
    """The screen, grown to hold the first frame where that reaches further."""
    head = read(0, 13)
    if len(head) < 13:
        return None
    width, height = int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")
    at = 13 + _gif_palette(head[10])
    while steps.take():
        block = read(at, 10)
        if block[:1] == b",":
            if len(block) < 10:
                return None
            left, top, across, down = (int.from_bytes(block[i : i + 2], "little") for i in (1, 3, 5, 7))
            return max(width, left + across), max(height, top + down)
        if block[:1] != b"!" or len(block) < 3:
            return None
        at = _gif_after_extension(read, at, steps)
        if at is None:
            return None
    return None


def _gif_palette(flags: int) -> int:
    return 3 << ((flags & 7) + 1) if flags & 0x80 else 0


def _gif_after_extension(read: Read, at: int, steps: Steps) -> int | None:
    """Where the block after the extension at *at* starts.

    An extension whose data ends where Pillow still expects some (an empty one, a loop extension without its
    count) is refused: Pillow reads on past its end, and finds another first frame than a reader that stops.
    """
    label = read(at + 1, 1)
    at += 2
    if label == b"\xfe":
        expected = 0  # a comment may be empty
    elif label == b"\xff" and read(at + 1, 11) == b"NETSCAPE2.0":
        expected = 2
    else:
        expected = 1
    found = 0
    while steps.take():
        size = read(at, 1)
        if not size:
            return None
        if size == b"\x00":
            return at + 1 if found >= expected else None
        at += 1 + size[0]
        found += 1
    return None


def _webp(read: Read, steps: Steps) -> tuple[int, int] | None:
    """The canvas, or the first frame where that is larger; a simple file has only its frame."""
    kind = read(12, 4)
    if kind in (b"VP8 ", b"VP8L"):
        return _webp_frame(read, 12)
    canvas = read(24, 6)
    if kind != b"VP8X" or len(canvas) < 6:
        return None
    width, height = _uint24(canvas) + 1, _uint24(canvas[3:]) + 1
    at = 12
    while steps.take():
        chunk = read(at, 8)
        if len(chunk) < 8 or (chunk[:4] == b"VP8X" and at != 12):
            return None
        if chunk[:4] in (b"VP8 ", b"VP8L", b"ANMF"):
            frame = _webp_frame(read, at)
            return (max(width, frame[0]), max(height, frame[1])) if frame is not None else None
        length = int.from_bytes(chunk[4:], "little")
        at += 8 + length + length % 2
    return None


def _webp_frame(read: Read, at: int) -> tuple[int, int] | None:
    """The size the frame chunk at *at* names, with its place on the canvas for an animation's."""
    kind, data = read(at, 4), read(at + 8, 12)
    if kind == b"VP8 " and data[3:6] == b"\x9d\x01\x2a" and len(data) >= 10:
        return int.from_bytes(data[6:8], "little") & 0x3FFF, int.from_bytes(data[8:10], "little") & 0x3FFF
    if kind == b"VP8L" and data[:1] == b"\x2f" and len(data) >= 5:
        bits = int.from_bytes(data[1:5], "little")
        return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
    if kind == b"ANMF" and len(data) >= 12:
        left, top, across, down = (_uint24(data[i:]) for i in (0, 3, 6, 9))
        return left * 2 + across + 1, top * 2 + down + 1
    return None


def _uint24(data: bytes) -> int:
    return int.from_bytes(data[:3], "little")
