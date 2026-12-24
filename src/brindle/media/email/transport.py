"""The real HTTPS calls to an email tool. Providers never import this: they are given a transport, and tests give them
a fake one (``tests/media/email_contract.py``).

It sends only to hosts the provider says are its own, over HTTPS to a public address, never follows a redirect, and
reads at most a bounded body. Non-2xx answers come back with their JSON body (the tool's own explanation) so the
provider can say why; nothing here logs a request, a header or a body.
"""

from __future__ import annotations

import http.client
from collections.abc import Callable
from contextlib import closing
from json import dumps, loads
from typing import Any
from urllib.parse import urlsplit

from brindle import airgap
from brindle.media.adapters import HttpResponse
from brindle.media.sources.transport import _IO_SECONDS, _MAX_BYTES, _connect_public


class HttpsTransport:
    def __init__(self, host_ok: Callable[[str], bool]) -> None:
        self._host_ok = host_ok

    def request(self, method: str, url: str, *, headers: dict[str, str],
                json: dict[str, Any] | None) -> HttpResponse:
        airgap.guard(url, "email tool request")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or not self._host_ok(parsed.hostname):
            raise ValueError("Email requests go only to the tool's own address")
        body = dumps(json).encode() if json is not None else None
        target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        port = parsed.port if parsed.port is not None else http.client.HTTPS_PORT
        with closing(http.client.HTTPSConnection(parsed.hostname, port, timeout=_IO_SECONDS)) as client:
            client._create_connection = _connect_public
            client.request(method, target, body, {**headers, "Accept-Encoding": "identity"})
            with client.getresponse() as response:
                data = response.read(_MAX_BYTES + 1)
                if len(data) > _MAX_BYTES:
                    raise ValueError("The answer was too large")
                try:
                    payload = loads(data) if data else {}
                except ValueError:
                    payload = {}
                items = payload if isinstance(payload, list) else None
                # GetResponse reads the mapping while Elastic Email reads the bare collection.
                if items is not None:
                    payload = {"items": items}
                return HttpResponse(response.status, payload if isinstance(payload, dict) else {},
                                    dict(response.getheaders()), items=items)
