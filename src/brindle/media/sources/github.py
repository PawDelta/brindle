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

import json
import re
from datetime import datetime
from typing import ClassVar, Protocol, cast
from urllib.parse import urlencode

from brindle.media.sources import HttpGet, SourceError, iso_time, published_since, read_body
from brindle.media.types import SourceItem, Visibility


class GitHubHttpGet(Protocol):
    def __call__(self, url: str, *, token_ref: str) -> tuple[int, bytes]:
        """Resolve the keystore reference and send the token only to GitHub's API."""


class GitHubConnector:
    kind: ClassVar[str] = "github"

    def __init__(self, source_id: str, repo: str, http_get: HttpGet | GitHubHttpGet,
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
        root, repo, visibility = self._repository()
        branches = self.branches
        if not branches:
            default_branch = repo.get("default_branch")
            if not isinstance(default_branch, str) or not default_branch:
                raise SourceError("GitHub did not report a default branch.")
            branches = (default_branch,)

        items = self._releases(root, visibility)
        for branch in dict.fromkeys(branches):
            for pull in self._pages(f"{root}/pulls", state="closed", base=branch):
                number = pull.get("number")
                if type(number) is not int or number <= 0:
                    raise SourceError("GitHub returned an invalid pull request.")
                if "merged_at" not in pull:
                    pull = self._json(f"{root}/pulls/{number}")
                    if not isinstance(pull, dict):
                        raise SourceError("GitHub returned an invalid pull request.")
                merged = iso_time(_string(pull, "merged_at"))
                if merged:
                    items.append(self._item(pull, f"pr-{number}", "pull_request", merged, visibility, f"#{number}"))
        return published_since(items, since)

    def fetch_public_releases(self) -> list[SourceItem]:
        root, _, visibility = self._repository()
        if visibility is not Visibility.PUBLIC:
            return []
        return self._releases(root, visibility)

    def _repository(self) -> tuple[str, dict, Visibility]:
        if not valid_repo(self.repo):
            raise SourceError("Expected a GitHub repository in owner/name form.")
        root = f"https://api.github.com/repos/{self.repo}"
        repo = self._json(root)
        if not isinstance(repo, dict) or not isinstance(repo.get("private"), bool):
            raise SourceError("GitHub returned invalid repository metadata.")
        restricted = repo["private"] or repo.get("visibility", "public") != "public"
        return root, repo, Visibility.PRIVATE if restricted else self.visibility

    def _releases(self, root: str, visibility: Visibility) -> list[SourceItem]:
        items = []
        for release in self._pages(f"{root}/releases"):
            tag = release.get("tag_name")
            published = iso_time(_string(release, "published_at"))
            if isinstance(tag, str) and tag and published and release.get("draft") is False:
                items.append(self._item(release, tag, "release", published, visibility, tag))
        return items

    def _item(self, row: dict, external_id: str, kind: str, published_at: datetime,
              visibility: Visibility, fallback_title: str) -> SourceItem:
        user = row.get("author" if kind == "release" else "user")
        return SourceItem(
            source_id=self.source_id, external_id=external_id,
            title=_string(row, "name" if kind == "release" else "title") or fallback_title,
            text=_string(row, "body") or "", link=_string(row, "html_url"),
            published_at=published_at, author=_string(user, "login") if isinstance(user, dict) else None,
            kind=kind, visibility=visibility,
        )

    def _json(self, url: str):
        if self.token_ref is not None:
            ref = self.token_ref
            authenticated_get = cast(GitHubHttpGet, self.http_get)
            body = read_body(lambda target: authenticated_get(target, token_ref=ref), url)
        else:
            body = read_body(cast(HttpGet, self.http_get), url)
        try:
            return json.loads(body)
        except (ValueError, RecursionError):
            raise SourceError("GitHub returned invalid JSON.") from None

    def _pages(self, url: str, **parameters: str):
        page = 1
        while True:
            query = urlencode({**parameters, "per_page": 100, "page": page})
            rows = self._json(f"{url}?{query}")
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise SourceError("GitHub returned an invalid list.")
            yield from rows
            if len(rows) < 100:
                return
            page += 1


def valid_repo(repo: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repo)) and not repo.endswith(("/.", "/.."))


def _string(row: dict, key: str) -> str | None:
    value = row.get(key)
    return value if isinstance(value, str) else None
