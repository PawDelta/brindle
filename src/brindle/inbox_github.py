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
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from brindle import airgap, bus, git, github_connect, paths, spawn, status_cache
from brindle.db import DB
from brindle.service.dto import InboxItemDTO

log = logging.getLogger(__name__)

KIND = "github_review"
GH_SECONDS = 20.0
# Direct requests only (not a team's), in the repositories open here.
# Creation order keeps a PR on the same side of the cursor when it gets an update.
SEARCH = "is:pr is:open draft:false archived:false user-review-requested:@me sort:created-desc"
SEARCH_PAGE_SIZE = 100
SEARCH_LIMIT = 1000
# A pull request's review requests, newest page first; %s: ", before: <cursor>" for an earlier one.
TIMELINE = """timelineItems(itemTypes: [REVIEW_REQUESTED_EVENT], last: 100%s) {
  pageInfo { hasPreviousPage startCursor }
  nodes { ... on ReviewRequestedEvent { id createdAt actor { login } requestedReviewer { ... on User { login } } } } }"""
QUERY = """query { viewer { login } search(type: ISSUE, first: %d, query: %s%s) {
  issueCount
  pageInfo { hasNextPage endCursor }
  nodes { ... on PullRequest { id url title isDraft state repository { nameWithOwner } """ + TIMELINE % "" + "} } } }"
EARLIER_PAGES = 10    # how far back through the timelines one read looks, one query per page for all of them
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
        search = body["data"]["search"]
        nodes = search["nodes"]
        if not isinstance(login, str) or not login or not isinstance(nodes, list):
            return None
        rows = []
        more = (search.get("pageInfo") or {}).get("hasNextPage")
        for pr in nodes:
            if not pr or pr["isDraft"] or pr["state"] != "OPEN":
                continue
            row = {"url": pr["url"], "title": pr["title"], "repository": pr["repository"]["nameWithOwner"]}
            events = pr["timelineItems"]["nodes"]
            # A row with no request_id is unresolved: its request wasn't in what was read.
            if event := _request(events, login):
                row.update(_asked(event))
            elif cursor := _cursor(pr["timelineItems"]):
                row["earlier"] = (pr["id"], cursor)
            rows.append(row)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return Reading(login, rows, partial=bool(body.get("errors") or more))


def _request(events: list, login: str) -> dict | None:
    """The newest of ``events`` that asks ``login``."""
    return next((e for e in reversed(events) if e and
                 ((e.get("requestedReviewer") or {}).get("login") or "").casefold() == login.casefold()), None)


def _asked(event: dict) -> dict:
    """A row's part that comes from the request itself. Its id, so a dismissal hides it and not a later one."""
    return {"request_id": event["id"], "asked_by": (event.get("actor") or {}).get("login"),
            "asked_at": int(datetime.fromisoformat(event["createdAt"].replace("Z", "+00:00")).timestamp())}


def _cursor(timeline: dict) -> str | None:
    """Where the page before ``timeline``'s starts, when there is one."""
    page = timeline.get("pageInfo") or {}
    return page.get("startCursor") if page.get("hasPreviousPage") else None


def _ask(query: str) -> dict | None:
    """GitHub's answer to ``query``; None when it couldn't be asked or didn't answer."""
    try:
        airgap.guard(f"{github_connect.API}/graphql", "GitHub review requests")
        if github_connect.connected():
            return github_connect.graphql(query)    # never gh's in its place: that could be another account
        # Nobody asked for this poll: on macOS gh mustn't raise a keychain dialog (see git.py).
        if sys.platform == "darwin":
            gh = git.sandboxed_gh()
        else:
            gh = [exe] if (exe := shutil.which("gh")) else None
        if gh is None:
            return None
        # gh's stored sign-in, the one local_account names, not a token from this process's environment.
        env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
        out = spawn.read([*gh, "api", "graphql", "--hostname", "github.com", "-f", f"query={query}"],
                         env=env, timeout=GH_SECONDS)
        return json.loads(out.stdout)    # gh exits 1 on a partial answer and still prints it
    except (airgap.AirGapError, github_connect.ConnectError, OSError, subprocess.SubprocessError, spawn.Busy,
            ValueError):
        log.debug("brindle: couldn't read GitHub review requests", exc_info=True)
        return None


def read_github(repos: list[str], *, ask: Callable[[str], dict | None] = _ask) -> Reading | None:
    """Ask GitHub about ``repos``; None when it couldn't be asked or didn't answer (offline, signed out)."""
    login = local_account()
    if not login:
        return None

    def checked_ask(query: str) -> dict | None:
        if (local_account() or "").casefold() != login.casefold():
            return None
        body = ask(query)
        try:
            if body["data"]["viewer"]["login"].casefold() == login.casefold():
                return body
        except (AttributeError, KeyError, TypeError):
            pass
        return None

    query = json.dumps(" ".join([SEARCH, *(f"repo:{name}" for name in repos)]))
    rows = {}
    cursors = set()
    after = ""
    partial = False
    for _ in range(SEARCH_LIMIT // SEARCH_PAGE_SIZE):
        body = checked_ask(QUERY % (SEARCH_PAGE_SIZE, query, after))
        page = parse(body) if body else None
        if page is None:
            return None
        search = body["data"]["search"]
        info = search.get("pageInfo") or {}
        more = info.get("hasNextPage")
        count = search.get("issueCount", 0)
        if not isinstance(more, bool) or type(count) is not int:
            return None
        # Keep known requests outside GitHub's searchable window provisional.
        partial |= bool(body.get("errors")) or count > SEARCH_LIMIT
        timeline_partial = _read_timelines(page, checked_ask)
        if timeline_partial is None:
            return None
        partial |= timeline_partial
        for row in page.rows:
            old = rows.get(row["url"])
            if old is None or ("request_id" not in old and "request_id" in row):
                rows[row["url"]] = row
        if not more:
            break
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            return None
        cursors.add(cursor)
        after = f", after: {json.dumps(cursor)}"
    return Reading(login, list(rows.values()), partial=partial or more)


def _read_timelines(reading: Reading, ask: Callable[[str], dict | None]) -> bool | None:
    """Fill in buried requests for one search page, or return None if a lookup failed."""
    # A request further back than the first page: look back for it, for every such pull request at once.
    partial = False
    for _ in range(EARLIER_PAGES):
        pending = [row for row in reading.rows if "earlier" in row]
        if not pending:
            break
        body = ask("query { viewer { login } %s }" % " ".join(
            f"p{i}: node(id: {json.dumps(pr)}) {{ ... on PullRequest {{ {TIMELINE % f', before: {json.dumps(before)}'} }} }}"
            for i, (pr, before) in enumerate(row["earlier"] for row in pending)))
        try:
            data = body["data"]
            partial |= bool(body.get("errors"))
            for i, row in enumerate(pending):
                pr, _before = row.pop("earlier")
                if not (timeline := (data[f"p{i}"] or {}).get("timelineItems")):
                    continue
                if event := _request(timeline["nodes"], reading.login):
                    row.update(_asked(event))
                elif cursor := _cursor(timeline):
                    row["earlier"] = (pr, cursor)
        except (KeyError, TypeError, ValueError, AttributeError):
            return None     # a failed read: the last rows stay as they are
    for row in reading.rows:
        row.pop("earlier", None)
    return partial


def local_account() -> str | None:
    """The GitHub login this computer is signed in as, from local files only."""
    return github_connect.login() or git.gh_login()


def open_repos(roots: Iterable[str]) -> dict[str, list[str]]:
    """The repositories open in brindle that are on github.com: {owner/name, lowercased: roots}."""
    from brindle.demo import is_demo_repo

    out: dict[str, list[str]] = {}
    for root in roots:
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
    """The kept rows are visible only to their signed-in owner."""
    owner = state.get("account")
    if not account or not owner or account.casefold() != owner.casefold():
        return []
    return state.get("rows", [])


def refresh(db: DB, *, listed_repos: Callable[[DB], dict[str, float]],
            reader: Callable[[list[str]], Reading | None] = read_github) -> None:
    """Read GitHub once for every open repository and keep the answer; publishes
    ``inbox.changed`` when the rows the Inbox shows changed."""
    state = _load(db)
    repos = open_repos(listed_repos(db))
    if not repos and not state:
        return
    reading = reader(sorted(repos)) if repos else None
    account = local_account()
    if reading and (account or "").casefold() != reading.login.casefold():
        reading = None      # not the account this computer says it is signed in as (or switched mid-read)

    if repos:
        # A chat can close or a listed folder can change origin during the read.
        current = open_repos(listed_repos(db))
        repos = {name: remaining for name, roots in repos.items()
                 if (remaining := [root for root in roots if root in current.get(name, ())])}

    def still_open(rows: list[dict]) -> list[dict]:
        return [{**r, "roots": repos[r["repository"].lower()]} for r in rows if r["repository"].lower() in repos]

    # A repository closed here leaves with its rows, whether or not GitHub answers.
    new = {**state, "rows": still_open(state.get("rows", []))}
    if reading:
        known = {r["url"]: r for r in new["rows"]} \
            if (state.get("account") or "").casefold() == reading.login.casefold() else {}
        # An unresolved request leaves its row as it was; it becomes a new one only once found.
        answered = (r if "request_id" in r else known.get(r["url"]) for r in reading.rows)
        rows = still_open([r for r in answered if r])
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
