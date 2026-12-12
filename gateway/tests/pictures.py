"""Small picture files for tests: each names a size in its header and holds no picture behind it."""

from __future__ import annotations

import base64


def png(width: int = 1, height: int = 1) -> bytes:
    """A PNG's signature, its header and an empty picture chunk."""
    return b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", png_size(width, height)) + png_chunk(b"IDAT", b"")


def png_size(width: int, height: int) -> bytes:
    """What a PNG header chunk holds: the size, 8 bits a channel, RGB."""
    return width.to_bytes(4) + height.to_bytes(4) + b"\x08\x02\x00\x00\x00"


def png_chunk(kind: bytes, data: bytes) -> bytes:
    """One PNG chunk; its checksum is not a real one."""
    return len(data).to_bytes(4) + kind + data + bytes(4)


def jpeg(width: int = 1, height: int = 1) -> bytes:
    """A JPEG's start, one frame header and the start of its scan."""
    return b"\xff\xd8" + jpeg_frame(width, height) + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"


def jpeg_frame(width: int, height: int, marker: int = 0xC0) -> bytes:
    """A frame header (SOF0 unless *marker* says otherwise) for a grey picture."""
    return bytes((0xFF, marker)) + b"\x00\x0b\x08" + height.to_bytes(2) + width.to_bytes(2) + b"\x01\x01\x11\x00"


def gif(width: int = 1, height: int = 1, *, frame: tuple[int, int, int, int] | None = None) -> bytes:
    """A GIF with one frame: as large as the screen, or *frame* (left, top, width, height)."""
    left, top, across, down = frame or (0, 0, width, height)
    screen = b"".join(n.to_bytes(2, "little") for n in (width, height))
    place = b"".join(n.to_bytes(2, "little") for n in (left, top, across, down))
    return b"GIF89a" + screen + b"\x00\x00\x00" + b"," + place + b"\x00\x02\x00;"


def gif_text(blocks: int, *, size: int = 80) -> bytes:
    """A GIF comment whose text is in *blocks* parts of *size* bytes."""
    return b"!\xfe" + (bytes((size,)) + b"a" * size) * blocks + b"\x00"


def with_texts(raw: bytes, *texts: bytes) -> bytes:
    """The GIF *raw* with *texts* before its first frame."""
    return raw[:13] + b"".join(texts) + raw[13:]


def webp(width: int = 1, height: int = 1, *, canvas: tuple[int, int] | None = None) -> bytes:
    """A lossy WebP frame; with *canvas*, the extended format that names that canvas first."""
    size = b"".join(n.to_bytes(2, "little") for n in (width, height))
    chunks = _riff(b"VP8 ", b"\x00\x00\x00\x9d\x01\x2a" + size)
    if canvas is not None:
        edges = b"".join((n - 1).to_bytes(3, "little") for n in canvas)
        chunks = _riff(b"VP8X", bytes(4) + edges) + chunks
    return _riff(b"RIFF", b"WEBP" + chunks)


def _riff(kind: bytes, data: bytes) -> bytes:
    return kind + len(data).to_bytes(4, "little") + data


def data_url(raw: bytes, label: str = "image/png") -> str:
    """*raw* as a ``data:`` URL."""
    return f"data:{label};base64," + base64.b64encode(raw).decode()
