"""Bounded GETs for the local Media runner."""

import http.client
import re
import socket
from contextlib import closing
from ipaddress import ip_address
from urllib.parse import urlsplit

from brindle import airgap
from brindle.media.sources import SourceError
from brindle.media.sources.website import public_web_url

_IO_SECONDS = 10.0
_MAX_BYTES = 2_000_000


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


def get_source(url: str, *, token_ref: str | None = None) -> tuple[int, bytes]:
    url = public_web_url(url)
    airgap.guard(url, "Media source")
    parsed = urlsplit(url)
    headers = {"User-Agent": "brindle-media", "Accept-Encoding": "identity"}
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

    connection = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    with closing(connection(parsed.hostname, parsed.port, timeout=_IO_SECONDS)) as client:
        client._create_connection = _connect_public
        target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        client.request("GET", target, headers=headers)
        with client.getresponse() as response:
            # Only read successful responses and never follow a redirect.
            return response.status, response.read(_MAX_BYTES + 1) if response.status == 200 else b""
