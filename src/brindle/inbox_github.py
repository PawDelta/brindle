"""The Inbox's pull requests waiting on the person's review on GitHub.

Read on this computer with the person's own GitHub sign-in (brindle's connection,
brindle.github_connect, else the GitHub CLI's), for the repositories open in
brindle here. Nothing about them goes to brindle's server. The daemon's Inbox
sweep refreshes them (``refresh``); an Inbox read only uses what was kept
(``items``), and shows none of it to another GitHub account than the one it
was read for. A read that fails keeps the last known rows."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from brindle import airgap, bus, git, github_connect, paths, spawn, status_cache
from brindle.db import DB
from brindle.service.dto import InboxItemDTO

log = logging.getLogger(__name__)

KIND = "github_review"
GH_SECONDS = 20.0
# Direct requests only (not a team's), in the repositories open here: one page of the newest 100.
SEARCH = "is:pr is:open draft:false archived:false user-review-requested:@me sort:updated-desc"
QUERY = """query { viewer { login } search(type: ISSUE, first: 100, query: %s) {
  pageInfo { hasNextPage }
  nodes { ... on PullRequest { id url title isDraft state repository { nameWithOwner }
    timelineItems(itemTypes: [REVIEW_REQUESTED_EVENT], last: 100) { nodes { ... on ReviewRequestedEvent {
      id createdAt actor { login } requestedReviewer { ... on User { login } } } } } } } } }"""
_GITHUB_ORIGIN = re.compile(r"(?:(?:https?|ssh|git)://(?:[^@/]+@)?(?:ssh\.)?github\.com(?::\d+)?/|(?:[^@/]+@)?github\.com:)"
                            r"([^/]+/[^/]+?)(?:\.git)?/?", re.IGNORECASE)


@dataclass
class Reading:
    """One answer from GitHub: whose it is, and the requests in it. ``partial``: it left
    some out (past the page, or an organization's single sign-on), so it can't settle what's gone."""

    login: str
    rows: list[dict]
    partial: bool = False


def parse(body: dict) -> Reading | None:
    """``QUERY``'s answer, or None when it isn't one."""
    try:
        login = body["data"]["viewer"]["login"]
        rows = []
        more = (body["data"]["search"].get("pageInfo") or {}).get("hasNextPage")
        for pr in body["data"]["search"]["nodes"]:
            if not pr or pr["isDraft"] or pr["state"] != "OPEN":
                continue
            asked = [e for e in pr["timelineItems"]["nodes"]
                     if e and ((e.get("requestedReviewer") or {}).get("login") or "").casefold() == login.casefold()]
            event = asked[-1] if asked else {}
            at = event.get("createdAt")
            rows.append({
                # The request's own id, so a dismissal hides this request and not a later one.
                "request_id": event.get("id") or pr["id"], "url": pr["url"], "title": pr["title"],
                "repository": pr["repository"]["nameWithOwner"],
                "asked_by": (event.get("actor") or {}).get("login"),
                "asked_at": int(datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()) if at else None,
            })
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return Reading(login, rows, partial=bool(body.get("errors") or more))


def read_github(repos: list[str]) -> Reading | None:
    """Ask GitHub about ``repos``; None when it couldn't be asked or didn't answer (offline, signed out)."""
    query = QUERY % json.dumps(" ".join([SEARCH, *(f"repo:{name}" for name in repos)]))
    try:
        airgap.guard(f"{github_connect.API}/graphql", "GitHub review requests")
        if github_connect.connected():
            # Never gh's in its place: that could be another account.
            body = github_connect.graphql(query)
        else:
            exe = shutil.which("gh")
            if exe is None:
                return None
            # gh's stored sign-in, the one local_account names, not a token from this process's environment.
            env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
            out = spawn.read([exe, "api", "graphql", "--hostname", "github.com", "-f", f"query={query}"],
                             env=env, timeout=GH_SECONDS)
            body = json.loads(out.stdout)    # gh exits 1 on a partial answer and still prints it
    except (airgap.AirGapError, github_connect.ConnectError, OSError, subprocess.SubprocessError, spawn.Busy,
            ValueError):
        log.debug("brindle: couldn't read GitHub review requests", exc_info=True)
        return None
    return parse(body) if body else None


def local_account() -> str | None:
    """The GitHub login this computer is signed in as, from local files only."""
    return github_connect.login() or git.gh_login()


def open_repos(db: DB) -> dict[str, list[str]]:
    """The repositories open in brindle that are on github.com: {owner/name, lowercased: roots}."""
    from brindle.demo import is_demo_repo

    out: dict[str, list[str]] = {}
    for root in db.repo_activity():
        if is_demo_repo(root) or not (Path(root) / ".git").exists():
            continue
        try:
            url = status_cache.local_origin(Path(root))
            if url is None:    # an origin only git can resolve (includes and the like)
                url = git.run(["remote", "get-url", "origin"], root, check=False).stdout.strip()
        except (git.GitError, OSError, ValueError):
            continue
        if found := _GITHUB_ORIGIN.fullmatch(url):
            out.setdefault(found[1].lower(), []).append(root)
    return out


def _load(db: DB) -> dict:
    row = db.conn.execute("SELECT state FROM inbox_github_reviews WHERE id = 1").fetchone()
    return json.loads(row["state"]) if row else {}


def _visible(state: dict, account: str | None) -> list[dict]:
    """The kept rows, unless the computer is now signed in as someone else."""
    owner = state.get("account")
    if account and owner and account.casefold() != owner.casefold():
        return []
    return state.get("rows", [])


def refresh(db: DB, *, reader: Callable[[list[str]], Reading | None] = read_github) -> None:
    """Read GitHub once for every open repository and keep the answer; publishes
    ``inbox.changed`` when the rows the Inbox shows changed."""
    state = _load(db)
    repos = open_repos(db)
    if not repos and not state:
        return
    reading = reader(sorted(repos)) if repos else None
    account = local_account()
    if reading and (account or "").casefold() != reading.login.casefold():
        reading = None      # not the account this computer says it is signed in as (or switched mid-read)

    def still_open(rows: list[dict]) -> list[dict]:
        return [{**r, "roots": repos[r["repository"].lower()]} for r in rows if r["repository"].lower() in repos]

    # A repository closed here leaves with its rows, whether or not GitHub answers.
    new = {**state, "rows": still_open(state.get("rows", []))}
    if reading:
        known = {r["url"]: r for r in new["rows"]} \
            if (state.get("account") or "").casefold() == reading.login.casefold() else {}
        rows = still_open(reading.rows)
        for r in rows:
            # The request's event is further back than the timeline read: it is still the one known.
            if r["asked_at"] is None and (before := known.get(r["url"])):
                r.update({k: before[k] for k in ("request_id", "asked_by", "asked_at")})
        if reading.partial:
            seen = {r["url"] for r in rows}
            rows += [r for url, r in known.items() if url not in seen]
        new.update(account=reading.login, rows=rows)
    shown = json.dumps(_visible(new, account), sort_keys=True)
    changed = shown != state.get("shown", "[]")
    new["shown"] = shown
    if new != state:
        with db.tx() as c:
            c.execute("INSERT OR REPLACE INTO inbox_github_reviews (id, state) VALUES (1, ?)", (json.dumps(new),))
    if changed:
        bus.publish(db, "inbox.changed")


def items(db: DB, repo_root: str | None) -> list[InboxItemDTO]:
    """The kept requests as Inbox rows. No process and no network."""
    state = _load(db)
    if not state:
        return []
    return [InboxItemDTO(kind=KIND, reason="Review requested", detail=r["title"], url=r["url"],
                         repository=r["repository"], from_name=r["asked_by"], request_id=r["request_id"],
                         created_at=r["asked_at"])
            for r in _visible(state, local_account())
            if repo_root is None or any(paths.same(root, repo_root) for root in r["roots"])]
