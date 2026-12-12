"""The size a picture has once it is opened, from its header alone (``picture_size``).

A picture takes memory by its width and height, so the gateway reads both before a model server opens the file.
The server's library is Pillow, and it does not always take the first size a file names. So most checks here
compare with Pillow itself: the gateway may refuse a file Pillow opens, but it never takes one for smaller.
"""

from __future__ import annotations

import base64
import io
import random
import warnings
from typing import Any

import pytest
from PIL import Image

from faden_gateway.services.gateway import picture_check, picture_size
from tests.pictures import gif, gif_text, jpeg, jpeg_frame, png, png_chunk, png_size, webp, with_texts


def _ours(raw: bytes) -> int | None:
    return picture_check.pixels_of(raw)


def _pillows(raw: bytes) -> int | None:
    """The pixels Pillow finds when it opens *raw*; ``None`` when it does not."""
    try:
        with warnings.catch_warnings(), Image.open(io.BytesIO(raw)) as picture:
            return picture.width * picture.height
    except Exception:  # noqa: BLE001 -- whatever Pillow raises, it did not open the file
        return None


@pytest.fixture(autouse=True)
def _any_size(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pillow opens whatever size a file names: its own limit is not what is checked here."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", None)


def _saved(mode: str, kind: str, size: tuple[int, int] = (37, 23), **how: Any) -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, 1 if mode in ("1", "L", "P") else (9, 80, 200, 255)[: len(mode)]).save(out, kind, **how)
    return out.getvalue()


def _with_preview() -> bytes:
    """A JPEG whose EXIF block holds a whole second JPEG, as a camera writes it."""
    preview = _saved("RGB", "JPEG", (160, 120))
    empty_table = b"MM\x00*\x00\x00\x00\x08" + bytes(6)
    inside = b"Exif\x00\x00" + empty_table + preview
    photo = _saved("RGB", "JPEG", (400, 300))
    return photo[:2] + b"\xff\xe1" + (len(inside) + 2).to_bytes(2) + inside + photo[2:]


def _frames(size: tuple[int, int] = (37, 23)) -> list[Image.Image]:
    return [Image.new("RGB", size, colour) for colour in ("red", "green", "blue")]


REAL = {
    "png": _saved("RGB", "PNG"),
    "png-palette": _saved("P", "PNG"),
    "png-1-bit": _saved("1", "PNG"),
    "png-alpha-dpi": _saved("RGBA", "PNG", dpi=(300, 300)),
    "png-animated": _saved("RGB", "PNG", save_all=True, append_images=_frames()),
    "jpeg": _saved("RGB", "JPEG"),
    "jpeg-grey": _saved("L", "JPEG"),
    "jpeg-cmyk": _saved("CMYK", "JPEG"),
    "jpeg-progressive": _saved("RGB", "JPEG", progressive=True, quality=95),
    "jpeg-comment-profile": _saved("RGB", "JPEG", comment=b"a photo", icc_profile=b"p" * 90_000),
    "jpeg-restarts": _saved("RGB", "JPEG", (640, 480), restart_marker_rows=1),
    "jpeg-preview": _with_preview(),
    "gif": _saved("P", "GIF"),
    "gif-comment": _saved("P", "GIF", comment=b"a drawing" * 60),
    "gif-animated": _saved("RGB", "GIF", save_all=True, append_images=_frames(), loop=0, duration=80),
    "webp": _saved("RGB", "WEBP"),
    "webp-lossless": _saved("RGB", "WEBP", lossless=True),
    "webp-alpha-profile": _saved("RGBA", "WEBP", icc_profile=b"p" * 301),
    "webp-animated": _saved("RGB", "WEBP", save_all=True, append_images=_frames(), duration=80),
}


@pytest.mark.parametrize("name", REAL)
def test_a_real_files_size_is_the_one_pillow_finds(name: str) -> None:
    raw = REAL[name]
    assert _ours(raw) == _pillows(raw) is not None


@pytest.mark.parametrize("name", REAL)
def test_base64_gives_the_same_size_as_the_bytes(name: str) -> None:
    raw = REAL[name]
    kind = picture_check.kind_of(raw)
    assert kind is not None
    for text in (base64.b64encode(raw).decode(), base64.encodebytes(raw).decode()):
        assert picture_size.pixels(kind, picture_size.base64_reader(text)) == _ours(raw)


def test_base64_is_read_where_it_is_asked_for() -> None:
    raw = bytes(range(256)) * 40
    read = picture_size.base64_reader(base64.b64encode(raw).decode())
    for offset, count in ((0, 16), (3071, 4), (3072, 16), (5, 9), (9_000, 100), (10_239, 8), (10_240, 8), (20_000, 8)):
        assert read(offset, count) == raw[offset : offset + count]


def test_text_that_is_not_base64_holds_no_picture() -> None:
    good = base64.b64encode(png(50, 40)).decode()
    for text in ("", "A", "not base64 at all!", "=" * 40, good[:20] + "=" + good[20:], good[:8] + "#" + good[9:]):
        assert picture_size.pixels("PNG", picture_size.base64_reader(text)) is None


# ── Files built to show one size and open with another ───────────────


@pytest.mark.parametrize(("raw", "size"), [
    (png(50, 40), 2_000), (jpeg(50, 40), 2_000), (gif(50, 40), 2_000), (webp(50, 40), 2_000),
    (webp(50, 40, canvas=(60, 50)), 3_000),
    (png(30_000, 30_000), 900_000_000), (jpeg(65_535, 65_535), 65_535**2),
], ids=["png", "jpeg", "gif", "webp", "webp-canvas", "png-large", "jpeg-large"])
def test_the_size_a_header_names(raw: bytes, size: int) -> None:
    assert _ours(raw) == size


def test_a_gif_is_as_large_as_its_first_frame_reaches() -> None:
    raw = gif(10, 10, frame=(100, 200, 3_000, 2_000))
    assert _ours(raw) == 3_100 * 2_200 == _pillows(raw)


def test_a_webp_frame_larger_than_its_canvas_counts() -> None:
    assert _ours(webp(4_000, 3_000, canvas=(10, 10))) == 12_000_000


_SIGNATURE = png()[:8]
_SMALL, _LARGE = png_chunk(b"IHDR", png_size(1, 1)), png_chunk(b"IHDR", png_size(30_000, 30_000))
_DATA = png_chunk(b"IDAT", b"")


@pytest.mark.parametrize("raw", [
    _SIGNATURE + _SMALL + _LARGE + _DATA,
    _SIGNATURE + png_chunk(b"tEXt", b"a\x00b") + _LARGE + _DATA,
    _SIGNATURE + _SMALL,
    _SIGNATURE + _SMALL + png_chunk(b"IEND", b""),
    png(0, 10),
    jpeg()[:2] + jpeg_frame(1, 1) + jpeg_frame(60_000, 60_000) + jpeg()[-10:],
    jpeg()[:2] + jpeg_frame(1, 1) + jpeg_frame(60_000, 60_000, 0xDE) + jpeg()[-10:],
    jpeg()[:2] + jpeg()[-10:],
    jpeg()[:-10],
    jpeg()[:2] + b"\xff\xe0\x00\x01" + jpeg()[2:],
    gif()[:13],
    gif()[:13] + b"!\xf9\x00" + gif(1, 1, frame=(0, 0, 60_000, 60_000))[13:],
    webp(10, 10, canvas=(10, 10)).replace(b"VP8 ", b"JUNK"),
    webp(10, 10).replace(b"\x9d\x01\x2a", b"\x00\x00\x00"),
    b"\x89PNG\r\n\x1a\n",
    b"",
], ids=[
    "png-two-headers", "png-header-not-first", "png-no-data", "png-ends-first", "png-no-width", "jpeg-two-frames",
    "jpeg-hierarchical", "jpeg-no-frame", "jpeg-no-scan", "jpeg-short-segment", "gif-no-frame",
    "gif-empty-extension", "webp-no-frame", "webp-no-start-code", "png-signature-only", "empty",
])
def test_a_file_whose_size_is_not_certain_has_none(raw: bytes) -> None:
    assert _ours(raw) is None


def test_an_endless_row_of_blocks_is_given_up() -> None:
    blocks = 20_000
    assert _ours(_SIGNATURE + _SMALL + png_chunk(b"tEXt", b"") * blocks + _DATA) is None
    assert _ours(gif()[:13] + b"!\xfe\x00" * blocks + gif()[13:]) is None
    assert _ours(b"\xff\xd8" + b"\xff\xfe\x00\x02" * blocks + jpeg()[2:]) is None


def test_a_gif_with_a_long_text_is_read() -> None:
    """An editor's description of a picture: 100 KB in parts of 80 bytes."""
    raw = with_texts(gif(50, 40), gif_text(1_250))
    assert _ours(raw) == 2_000 == _pillows(raw)


def test_the_parts_of_a_block_count_like_the_blocks() -> None:
    """200 texts of 200 parts each: neither number is large, their product is."""
    raw = with_texts(gif(), *[gif_text(200, size=1)] * 200)
    read: list[int] = []

    def counting(offset: int, count: int) -> bytes:
        read.append(offset)
        return raw[offset : offset + count]

    assert picture_size.pixels("GIF", counting) is None
    assert len(read) <= picture_size.MAX_STEPS * 2, "a step reads once or twice"


def test_pictures_that_share_their_steps_use_them_up_together() -> None:
    raw = with_texts(gif(50, 40), gif_text(8))
    steps = picture_size.Steps(25)
    sizes = [picture_check.pixels_of(raw, steps) for _ in range(4)]
    assert sizes == [2_000, 2_000, None, None], "eleven steps each: two blocks, eight parts and their end"
    assert steps.left == 0


@pytest.mark.parametrize("name", REAL)
def test_a_damaged_file_is_never_taken_for_smaller_than_pillow_opens_it(name: str) -> None:
    """Bytes changed, removed, doubled and added in the first part of a real file, the same ones on every run."""
    raw = REAL[name]
    chance = random.Random(name)  # noqa: S311 -- test data, not a secret
    for _ in range(400):
        damaged = bytearray(raw)
        for _ in range(chance.randint(1, 4)):
            at = chance.randrange(8, min(len(damaged), chance.choice((40, 200, 4_000))))
            end = at + chance.randint(1, 24)
            change = chance.randrange(4)
            if change == 0:
                damaged[at] = chance.choice((0x00, 0x01, 0x7F, 0xFF, chance.randrange(256)))
            elif change == 1:
                del damaged[at:end]
            elif change == 2:
                damaged[at:at] = damaged[at:end]
            else:
                damaged[at:at] = chance.choice((b"\xff", b"\xff\x00", b"\x00", b"!\xfe\x00", b",", _LARGE, _DATA))
        ours = _ours(bytes(damaged))
        if ours is None or (name.startswith("webp") and ours > 50_000_000):
            continue  # refused; or a canvas Pillow would make room for at once
        pillows = _pillows(bytes(damaged))
        assert pillows is None or pillows <= ours, bytes(damaged[:200]).hex()
