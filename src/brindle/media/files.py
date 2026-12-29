"""Pictures and videos a person added from their own computer.

They are kept under the brindle home, in ``media-files``, each named by the sha256 of its bytes, and a post carries
``brindle-file:<name>`` where it would carry a web address. The bytes go to the network (or to brindle's posting
service) from here. The type is read from the bytes, never taken from what the sender calls them.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
from pathlib import Path

from brindle import config, private_file
from brindle.media import networks
from brindle.media.types import Media, MediaKind, Platform

SCHEME = "brindle-file:"
TYPES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp",
         "mp4": "video/mp4", "mov": "video/quicktime"}
LIMITS = {MediaKind.IMAGE: 20 * 1024**2, MediaKind.VIDEO: 512 * 1024**2}
_IMAGE_TYPES = ("jpg", "png", "gif", "webp")
_UPLOADS = {
    Platform.X: {MediaKind.IMAGE: (5_000_000, _IMAGE_TYPES), MediaKind.VIDEO: (512_000_000, ("mp4", "mov"))},
    Platform.BLUESKY: {MediaKind.IMAGE: (2_000_000, _IMAGE_TYPES), MediaKind.VIDEO: (100_000_000, ("mp4",))},
    Platform.LINKEDIN: {MediaKind.IMAGE: (LIMITS[MediaKind.IMAGE], ("jpg", "png", "gif")),
                       MediaKind.VIDEO: (500_000_000, ("mp4",))},
}
# Said to the person when a network can only fetch from a public address and nothing here can give it one.
NEEDS_HOSTING = ("Instagram needs this picture hosted. Turn on posting from brindle's servers, "
                 "or use an address.")
# posting from brindle's servers is no help to copy that is always sent from this computer (``queue.local_only``)
NEEDS_ADDRESS = "Instagram can't take a file from this computer for a post drafted from a source. Use an address."
_NAME = re.compile(rf"[0-9a-f]{{64}}\.({'|'.join(TYPES)})")
_MP4_BRANDS = {b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"dash", b"M4V ", b"MSNV"}


def _folder() -> Path:
    return config.brindle_home() / "media-files"


def is_local(url: str) -> bool:
    return url.startswith(SCHEME)


def kind_of(url: str) -> MediaKind:
    return MediaKind.VIDEO if content_type(url).startswith("video/") else MediaKind.IMAGE


def content_type(url: str) -> str:
    match = _NAME.fullmatch(url.removeprefix(SCHEME))
    if not is_local(url) or match is None:
        raise ValueError("That is not a file added here.")
    return TYPES[match[1]]


def path_of(url: str) -> Path:
    """The kept file a reference names; a ValueError where it is not one, or is no longer here."""
    content_type(url)
    path = _folder() / url.removeprefix(SCHEME)
    if not path.is_file():
        raise ValueError("That picture or video is no longer on this computer. Add it again.")
    return path


def refusal(platform: Platform, media: tuple[Media, ...], *, hosted: bool | None = None,
            from_source: bool = False) -> tuple[str, ...]:
    """Explain file problems. When scheduling, pass the hosting mode to check whether Instagram can fetch the file."""
    if platform is Platform.INSTAGRAM and hosted is False and any(is_local(item.url) for item in media):
        return (NEEDS_ADDRESS if from_source else NEEDS_HOSTING,)
    if platform not in _UPLOADS:
        return ()
    problems = []
    for item in media:
        if not is_local(item.url):
            continue
        try:
            size = path_of(item.url).stat().st_size
            mime = content_type(item.url)
        except (ValueError, OSError):
            problems.append("That picture or video is no longer on this computer. Add it again.")
            continue
        limit, formats = _UPLOADS[platform][item.kind]
        name = networks.rules_for(platform).name
        noun = "picture" if item.kind is MediaKind.IMAGE else "video"
        if mime not in {TYPES[extension] for extension in formats}:
            labels = " or ".join("JPEG" if extension == "jpg" else extension.upper() for extension in formats)
            problems.append(f"{name} needs this {noun} as {labels}.")
        elif size > limit:
            problems.append(f"{name} needs this {noun} to be {limit // 1_000_000} MB or smaller.")
    return tuple(problems)


def upload_limit(platform: Platform, kind: MediaKind) -> int:
    return _UPLOADS[platform][kind][0]


def upload_accepts(platform: Platform, kind: MediaKind, mime: str | None) -> bool:
    return any(mime == TYPES[extension] for extension in _UPLOADS[platform][kind][1])


def _extension(head: bytes) -> str | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        if head[8:12] == b"qt  ":
            return "mov"
        if head[8:12] in _MP4_BRANDS:   # HEIC and AVIF pictures use the same box, so the brand is checked
            return "mp4"
    return None


class Upload:
    """One file arriving: written in pieces, then kept under the hash of what arrived, or dropped."""

    def __init__(self) -> None:
        folder = _folder()
        folder.mkdir(parents=True, exist_ok=True)
        fd, self._tmp = private_file.create_temp(folder, "upload-")
        self._out = os.fdopen(fd, "wb")
        self._hash = hashlib.sha256()
        self._head = b""
        self.size = 0

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > max(LIMITS.values()):
            raise OverflowError("That file is too big.")
        self._head += chunk[:max(0, 12 - len(self._head))]
        self._hash.update(chunk)
        self._out.write(chunk)

    def keep(self) -> str:
        """The reference to what arrived; a ValueError where it is no picture or video brindle posts."""
        extension = _extension(self._head)
        if extension is None:
            raise ValueError("Add a PNG, JPEG, GIF or WebP picture, or an MP4 or MOV video.")
        kind = MediaKind.VIDEO if TYPES[extension].startswith("video/") else MediaKind.IMAGE
        if self.size > LIMITS[kind]:
            raise OverflowError(f"That {'video' if kind is MediaKind.VIDEO else 'picture'} is too big. "
                                f"The limit is {LIMITS[kind] // 1024**2} MB.")
        self._out.close()
        name = f"{self._hash.hexdigest()}.{extension}"
        os.replace(self._tmp, _folder() / name)
        return f"{SCHEME}{name}"

    def drop(self) -> None:
        """Remove what arrived, if it was not kept."""
        self._out.close()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._tmp)
