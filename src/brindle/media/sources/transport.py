"""Bounded GETs for the local Media runner."""

import http.client
import re
import socket
from contextlib import closing
from email.utils import parsedate_to_datetime
from ipaddress import ip_address
from threading import Lock
from time import time
from urllib.parse import SplitResult, urlsplit

from brindle import __version__, airgap
from brindle.media.sources import SourceError
from brindle.media.sources.website import public_web_url

_IO_SECONDS = 10.0
_MAX_BYTES = 2_000_000
_wikimedia_lock = Lock()
_wikimedia_allowed_at = 0.0


def _connect_public(address, seconds, _source_address):
    # Dial the checked socket address directly. HTTPSConnection still uses
    # the original hostname for SNI and certificate verification.
    peers = socket.getaddrinfo(*address, type=socket.SOCK_STREAM)
    for family, kind, proto, _, peer in peers:
        ip = ip_address(peer[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            continue
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(seconds)
            sock.connect(peer)
        except OSError:
            sock.close()
            continue
        return sock
    raise SourceError("No public peer could be reached.")


def get_source(url: str, *, token_ref: str | None = None,
               x_bearer_token: str | None = None) -> tuple[int, bytes]:
    url = public_web_url(url)
    airgap.guard(url, "Media source")
    parsed = urlsplit(url)
    headers = {"User-Agent": "brindle-media", "Accept-Encoding": "identity"}
    if x_bearer_token is not None:
        if (parsed.scheme != "https" or parsed.netloc != "api.x.com"
                or not re.fullmatch(r"/2/trends/by/woeid/[0-9]+", parsed.path)):
            raise SourceError("An X trends token requires the X trends endpoint.")
        headers["Authorization"] = f"Bearer {x_bearer_token}"
    if token_ref is not None:
        if parsed.scheme != "https" or parsed.netloc != "api.github.com":
            raise SourceError("A GitHub token requires the GitHub API.")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", token_ref):
            raise SourceError("The GitHub token reference is invalid.")
        from brindle import keystore

        record = keystore.default_store("brindle-media-github", token_ref, label="brindle Media GitHub").load()
        token = (record or {}).get("value")
        if not isinstance(token, str) or not token:
            raise SourceError("The GitHub token is unavailable.")
        headers["Authorization"] = f"Bearer {token}"

    if parsed.netloc == "wikimedia.org":
        headers["User-Agent"] = f"brindle-media/{__version__} (https://github.com/PawDelta/brindle)"
        with _wikimedia_lock:
            if time() < _wikimedia_allowed_at:
                return 429, b""
            return _request(parsed, headers)
    return _request(parsed, headers)


def _request(parsed: SplitResult, headers: dict[str, str]) -> tuple[int, bytes]:
    connection = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    with closing(connection(parsed.hostname, parsed.port, timeout=_IO_SECONDS)) as client:
        client._create_connection = _connect_public
        target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        client.request("GET", target, headers=headers)
        with client.getresponse() as response:
            if parsed.netloc == "wikimedia.org" and response.status in (429, 503):
                _defer_wikimedia(response.getheader("Retry-After"))
            # Only read successful responses and never follow a redirect.
            return response.status, response.read(_MAX_BYTES + 1) if response.status == 200 else b""


def _defer_wikimedia(value: str | None) -> None:
    global _wikimedia_allowed_at
    now = time()
    allowed_at = now
    try:
        if value:
            allowed_at = now + int(value) if value.isdecimal() else parsedate_to_datetime(value).timestamp()
    except (ValueError, OverflowError, OSError):
        pass
    _wikimedia_allowed_at = max(allowed_at, now + 5)
