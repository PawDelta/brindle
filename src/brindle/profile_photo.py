"""The person's profile photo: one small image the app shows on their avatar.

The app crops and resizes it to 256px before sending, so this only keeps what
it is given, after checking it really is a whole PNG, JPEG or WebP (its
structure, not what the sender calls it: a cut-off or made-up file is refused)
no bigger than ``MAX_BYTES`` and ``MAX_SIDE`` px across. It is one file in the
brindle home, ``profile-photo``, holding the image's own bytes (its type is
read from them), so a save is a single atomic replace and two saves at once
leave the later one whole, never none.

The checks are structural, not a decode: brindle's public package takes no image
library for an avatar (supervisor's decision), and the app is the only client,
sending a JPEG it drew itself; a photo that still won't open is cleared with Remove.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import os
import re
import struct
import zlib

from brindle import config, private_file
from brindle.service.errors import ServiceError

MAX_BYTES = 512 * 1024      # a 256px photo is a few tens of KB; this leaves room for a busy PNG
MAX_SIDE = 4096             # far over what the app sends; bounds what a decoder would have to hold

_DATA_URL = re.compile(r"^data:([\w/+.-]+);base64,(.*)$", re.DOTALL)
_PNG = b"\x89PNG\r\n\x1a\n"
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_ADAM7 = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))


def request_limit() -> int:
    """The most a PUT body may hold: the base64 of a full-size photo and its JSON envelope."""
    return 4 * ((MAX_BYTES + 2) // 3) + 256


def _bad(why: str) -> ServiceError:
    return ServiceError("invalid", f"the photo must be a whole PNG, JPEG or WebP image ({why})", 415)


def _check_png(raw: bytes) -> None:
    pos, header, idat, ended = len(_PNG), None, [], False
    while pos + 12 <= len(raw) and not ended:
        (length,) = struct.unpack(">I", raw[pos:pos + 4])
        kind, body = raw[pos + 4:pos + 8], raw[pos + 8:pos + 8 + length]
        if len(body) != length or raw[pos + 8 + length:pos + 12 + length] != struct.pack(">I", zlib.crc32(kind + body)):
            raise _bad("a damaged PNG chunk")
        if header is None:
            if kind != b"IHDR" or length != 13:
                raise _bad("no PNG header")
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            ended = True
        pos += 12 + length
    if header is None or not ended or not idat or pos != len(raw):
        raise _bad("a cut-off PNG")
    width, height, depth, color, _, _, interlace = header
    if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE) or color not in _PNG_CHANNELS or depth not in (1, 2, 4, 8, 16):
        raise _bad("a PNG of a size or kind not kept")
    if interlace not in (0, 1):
        raise _bad("a PNG of a kind not kept")
    # Each pass is rows of one filter byte and their pixels; the pixels must unpack to exactly that.
    rows = []       # (bytes in a row of the pass including its filter byte, rows)
    for x0, y0, dx, dy in (_ADAM7 if interlace else ((0, 0, 1, 1),)):
        across, down = -(-(width - x0) // dx), -(-(height - y0) // dy)
        if across > 0 and down > 0:
            rows.append(((across * _PNG_CHANNELS[color] * depth + 7) // 8 + 1, down))
    expected = sum(size * count for size, count in rows)
    inflater = zlib.decompressobj()
    try:
        data = inflater.decompress(b"".join(idat), expected + 1)
    except zlib.error:
        raise _bad("PNG pixels that don't unpack") from None
    if not inflater.eof or inflater.unconsumed_tail or len(data) != expected:
        raise _bad("PNG pixels that don't unpack")
    pos = 0
    for size, count in rows:
        for _ in range(count):
            if data[pos] > 4:       # not one of the five scanline filters
                raise _bad("PNG pixels that don't unpack")
            pos += size


def _check_jpeg(raw: bytes) -> None:
    if not raw.endswith(b"\xff\xd9"):
        raise _bad("a cut-off JPEG")
    pos, framed, tables = 2, False, set()
    while pos + 4 <= len(raw):
        if raw[pos] != 0xFF:
            raise _bad("a damaged JPEG")
        marker = raw[pos + 1]
        if marker == 0xFF:
            pos += 1
            continue
        (length,) = struct.unpack(">H", raw[pos + 2:pos + 4])
        segment = raw[pos + 4:pos + 2 + length]
        if length < 2 or len(segment) != length - 2:
            raise _bad("a cut-off JPEG")
        if marker in range(0xC0, 0xD0) and marker not in (0xC4, 0xC8, 0xCC):
            if length < 8:
                raise _bad("a damaged JPEG")
            _, height, width = struct.unpack(">BHH", segment[:5])
            if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
                raise _bad("a JPEG of a size not kept")
            framed = True
        elif marker in (0xC4, 0xDB):
            tables.add(marker)
        elif marker == 0xDA:
            if not framed or tables != {0xC4, 0xDB}:
                raise _bad("a JPEG with no frame or tables")
            if len(raw) - 2 <= pos + 2 + length:      # the closing marker is all that follows: no picture data
                raise _bad("a JPEG with an empty scan")
            return      # the scan runs on to the closing marker checked above
        pos += 2 + length
    raise _bad("a cut-off JPEG")


def _webp_frame(kind: bytes, body: bytes) -> tuple[int, int] | None:
    """The width and height a lossy (VP8 ) or lossless (VP8L) frame says, or None if it isn't a whole frame:
    its header, then the picture data the header says follows."""
    if kind == b"VP8 " and len(body) >= 10 and body[0] & 1 == 0 and body[3:6] == b"\x9d\x01\x2a":
        first_part = (int.from_bytes(body[:3], "little") >> 5) & 0x7FFFF     # the frame tag's size of the first partition
        if first_part == 0 or len(body) < 10 + first_part:
            return None
        width, height = struct.unpack("<HH", body[6:10])
        return width & 0x3FFF, height & 0x3FFF
    if kind == b"VP8L" and len(body) > 5 and body[0] == 0x2F:
        bits = struct.unpack("<I", body[1:5])[0]
        if bits >> 29:      # a version this reader doesn't know
            return None
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return None


def _webp_chunks(data: bytes):
    """``(fourcc, body)`` of each chunk in ``data``; a ServiceError when one runs past the end."""
    pos = 0
    while pos + 8 <= len(data):
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        body = data[pos + 8:pos + 8 + size]
        if len(body) != size:
            raise _bad("a cut-off WebP")
        yield data[pos:pos + 4], body
        pos += 8 + size + (size & 1)


def _check_webp(raw: bytes) -> None:
    if len(raw) < 20 or struct.unpack("<I", raw[4:8])[0] != len(raw) - 8:
        raise _bad("a cut-off WebP")
    canvas, first, frames = None, True, 0
    for kind, body in _webp_chunks(raw[12:]):
        if kind == b"VP8X" and first and len(body) >= 10:
            canvas = (int.from_bytes(body[4:7], "little") + 1, int.from_bytes(body[7:10], "little") + 1)
        elif kind in (b"VP8 ", b"VP8L"):
            frame = _webp_frame(kind, body)
            if frame is None or (canvas is not None and frame != canvas):
                raise _bad("a WebP picture that doesn't open")
            if not (0 < frame[0] <= MAX_SIDE and 0 < frame[1] <= MAX_SIDE):
                raise _bad("a WebP of a size not kept")
            return
        elif kind == b"ANMF" and canvas is not None and max(canvas) <= MAX_SIDE:
            # an animation frame: 16 bytes of placement (offsets in 2px, size less one, duration, flags), then
            # its own (alpha and) picture chunks; the picture is the size the placement says, inside the canvas
            x, y = 2 * int.from_bytes(body[0:3], "little"), 2 * int.from_bytes(body[3:6], "little")
            size = (int.from_bytes(body[6:9], "little") + 1, int.from_bytes(body[9:12], "little") + 1)
            pictures = [_webp_frame(k, b) for k, b in _webp_chunks(body[16:]) if k in (b"VP8 ", b"VP8L")]
            if len(body) <= 16 or size not in pictures or x + size[0] > canvas[0] or y + size[1] > canvas[1]:
                raise _bad("a WebP animation frame with no picture that fits")
            frames += 1
        elif canvas is None:      # a plain file is its one frame; an extended one may carry alpha, a profile, metadata first
            raise _bad("a WebP of a kind not kept")
        first = False
    if not frames:
        raise _bad("a WebP with no picture")


def _kind(raw: bytes) -> str | None:
    """The image type ``raw`` starts as, if it is one we keep."""
    if raw.startswith(_PNG):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _validated(raw: bytes) -> str:
    """The image type of ``raw`` once its whole structure checks out, else a ServiceError."""
    kind = _kind(raw)
    if kind is None:
        raise ServiceError("invalid", "the photo must be a PNG, JPEG or WebP image", 415)
    {"image/png": _check_png, "image/jpeg": _check_jpeg, "image/webp": _check_webp}[kind](raw)
    return kind


def decode(image: object) -> tuple[str, bytes]:
    """``(mime type, bytes)`` of a ``data:image/...;base64,...`` URL, or a ServiceError."""
    if not isinstance(image, str):
        raise ServiceError("invalid", "image must be a data URL")
    match = _DATA_URL.match(image.strip())
    if not match:
        raise ServiceError("invalid", "image must be a base64 data URL")
    if len(match.group(2)) > MAX_BYTES * 4 // 3 + 8:
        raise ServiceError("too_large", "the photo is too big", 413)
    try:
        raw = base64.b64decode(match.group(2), validate=True)
    except (binascii.Error, ValueError):
        raise ServiceError("invalid", "image is not valid base64") from None
    if len(raw) > MAX_BYTES:
        raise ServiceError("too_large", "the photo is too big", 413)
    return _validated(raw), raw


def _path():
    return config.brindle_home() / "profile-photo"


def _data_url(kind: str, raw: bytes) -> str:
    return f"data:{kind};base64,{base64.b64encode(raw).decode('ascii')}"


def from_bytes(raw: bytes) -> str | None:
    """A teammate's photo, after the same checks we use for a local upload."""
    if len(raw) > MAX_BYTES:
        return None
    try:
        return _data_url(_validated(raw), raw)
    except ServiceError:
        return None


def load() -> str | None:
    """The kept photo as a data URL, or None."""
    try:
        raw = _path().read_bytes()
    except FileNotFoundError:
        return None
    kind = _kind(raw)
    return _data_url(kind, raw) if kind else None


def save(image: object) -> str:
    """Keep ``image`` (a data URL) as the photo, replacing any in one step; the data URL kept."""
    kind, raw = decode(image)
    target = _path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = private_file.create_temp(target.parent, "profile-photo-")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return _data_url(kind, raw)


def remove() -> None:
    """Take the photo away (none kept is fine); a file that can't be removed is an error."""
    with contextlib.suppress(FileNotFoundError):
        _path().unlink()
