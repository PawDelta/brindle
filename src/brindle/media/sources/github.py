"""GitHub repos: published releases and merged pull requests.

Public and private repos are both first class. A private repo is read with a
read-only token (a GitHub App installation token or a repo-scoped fine-grained
token), fetched from the keystore by ``token_ref`` and never logged, put in a
prompt, a URL or an error. Its items are ``Visibility.PRIVATE``; what may be
quoted from them is the source's rule (``rules.py``), and code, secrets, file
paths, customer names and internal links never are.

A published release also records a ``rules.EventKind.RELEASE_PUBLISHED``
event, which unlocks drafts waiting on "once 2.15 ships" rules.
"""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from brindle.media.sources import HttpGet
from brindle.media.types import SourceItem, Visibility


class GitHubConnector:
    kind: ClassVar[str] = "github"

    def __init__(self, source_id: str, repo: str, http_get: HttpGet,
                 visibility: Visibility = Visibility.PUBLIC, token_ref: str | None = None,
                 branches: tuple[str, ...] = ()) -> None:
        self.source_id = source_id
        self.repo = repo                  # "owner/name"
        self.http_get = http_get
        self.visibility = visibility
        self.token_ref = token_ref        # a keystore reference, never the token
        self.branches = branches          # allowlist for merged-PR reads; empty: the default branch

    def fetch(self, since: datetime | None) -> list[SourceItem]:
        """Releases (kind "release", external id the tag) and merged pull
        requests (kind "pull_request", external id "pr-<number>") since ``since``."""
        raise NotImplementedError("GitHubConnector.fetch: worker 1")
