"""Sources: connectors that read what the team ships and says.

Built-ins here: GitHub (public and private repos, read-only), RSS/Atom
(including YouTube and podcast feeds) and a website/docs URL. MCP, webhook,
forwarding email and drop-in connectors come in rollout step 3 and implement
the same ``Connector`` interface.

A connector never reaches the network itself: it is given an ``HttpGet``, so
tests pass a fake and the hosted runner can pass its own. Tokens are never
stored in ``media_sources.config_json``; a connector gets one from the keystore
by reference. Untrusted content a connector reads never triggers a publish
directly: it only becomes ``SourceItem`` rows that drafting reads.
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable, ClassVar, Protocol

from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import SourceItem

# A GET: url -> (HTTP status, body). Injected so nothing here opens a socket.
HttpGet = Callable[[str], tuple[int, bytes]]


class SourceError(Exception):
    """A connector couldn't read its source (bad status, unparsable body). The
    message is shown to the person; it never carries a token or a private URL."""


class Connector(Protocol):
    kind: ClassVar[str]        # "github", "rss", "website", ...
    source_id: str

    def fetch(self, since: datetime | None) -> list[SourceItem]:
        """The source's items published after ``since`` (all of them for None),
        oldest first."""


def collect(store: MediaStore, connectors: list[Connector], clock: Clock) -> list[SourceItem]:
    """Fetch every unpaused connector and save the items not seen before
    (``media_source_items``, unique on source and external id). Returns the
    new items only, so a second pass over the same feed returns none."""
    raise NotImplementedError("sources.collect: worker 1")
