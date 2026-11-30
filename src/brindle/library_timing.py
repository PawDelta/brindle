"""Opt-in, local timings for Library reads. Only fixed labels reach stderr."""

import os
import re
import sys
from contextlib import suppress
from time import perf_counter, time

_DOCS = r"/analysis-docs/[^/]+"
_DESIGN = r"/library/designs/[^/]+"
_DAEMON = (
    (r"/analysis-docs", "library-list"),
    (r"/analysis-docs/scopes", "library-scopes"),
    (r"/analysis-docs/results", "library-results"),
    (_DOCS, "doc"),
    (r"/plans/[^/]+", "plan-record"),
    (r"/plans/[^/]+/access", "plan-access"),
    (_DESIGN + r"/plan", "design-owner"),
    (r"/shared-designs/[^/]+", "shared-design"),
    (r"/shared-designs/[^/]+/history", "design-history"),
    (r"/shared-designs/[^/]+/revisions/[^/]+/changes", "design-revision"),
    (_DESIGN + r"/work-items", "design-work"),
    (r"/library/folders", "library-folders"),
    (r"/library/people", "library-people"),
    (r"/library/work-items", "library-work"),
)
_DAEMON_POST = (
    (r"/plans/[^/]+/sync", "plan-sync"),
    (r"/shared-designs/[^/]+/receipts", "design-receipts"),
)
_PRO = (
    (r"/token/refresh", "token-refresh"),
    (r"/entitlement", "entitlement"),
    (r"/analysis-docs", "library-list"),
    (r"/analysis-docs/scopes", "library-scopes"),
    (r"/analysis-folders", "library-folders"),
    (r"/orgs/[^/]+/members", "library-people"),
    (r"/orgs/[^/]+" + _DOCS + r"/work-items", "design-work"),
    (_DOCS, "doc"),
    (_DOCS + r"/design", "design"),
    (_DOCS + r"/design/people", "design-people"),
    (_DOCS + r"/design/revisions/[^/]+", "design-revision"),
    (_DOCS + r"/design/(?:edits|comments|suggestions|votes|threads/[^/]+|sign-offs)", "design-outbox"),
)


def enabled() -> bool:
    return os.environ.get("BRINDLE_TIMING") == "1"


def _match(path, routes):
    return next((label for pattern, label in routes if re.fullmatch(pattern, path)), None)


def start():
    return time() * 1000, perf_counter()


def finish(layer, label, began, status):
    unix_ms, monotonic = began
    elapsed_ms = (perf_counter() - monotonic) * 1000
    with suppress(OSError):
        print(f"brindle-library-timing {layer} {label} start={unix_ms:.0f} ms={elapsed_ms:.2f} status={status}",
              file=sys.stderr, flush=True)


def pro_label(path):
    return _match(path.split("?", 1)[0], _PRO) if enabled() else None


class DaemonTiming:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        label = None
        if scope["type"] == "http":
            routes = {"GET": _DAEMON, "POST": _DAEMON_POST}.get(scope["method"], ())
            label = _match(scope["path"].removeprefix("/v1"), routes)
        if label is None:
            await self.app(scope, receive, send)
            return

        began = start()
        status = 0

        async def capture(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            finish("daemon", label, began, status)
