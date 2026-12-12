#!/usr/bin/env python3
"""Team chat in a real browser over real daemons: the journey's screens, two people at once, no fake daemon.

scripts/team_chat_e2e.py runs two brindle daemons against the server repository's code without the app;
app/e2e/chat.e2e.ts drives the app's screens over the fake daemon. This joins them: for each browser engine
it starts the server's local backend and two daemons exactly as team_chat_e2e.py does (its ``Run``), serves
the app with Vite once per daemon (app/e2e/real/vite.config.ts), and runs the Playwright journey in
app/e2e/real/ (app/playwright.real.config.ts, separate from the fake daemon's suite). The owner and the member
each have a browser context on their own daemon, and every step is checked on the other person's screen.

    BRINDLE_SERVER_REPO=<the server repository> uv run python scripts/team_chat_browser_journey.py
    ... --browser chromium          # one engine (default: chromium and webkit)
    ... --journey settings-off      # that journey's spec (app/e2e/real/journeys.json), not team-chat.real.ts
    ... --all                       # every spec in app/e2e/real/, and the coverage check
    ... --allow-known-findings      # a step marked with an open finding's id that fails is KNOWN
    ... --list                      # run nothing: each mock-screen use case, its journey, spec and steps
    ... --write-report              # also write its section into docs/design/team-chat/e2e-report.md
    ... --keep                      # keep the run's folder: server and daemon logs

What no screen does is done here, on request from the journey, through the same routes the e2e driver uses
(``Driver``): a supervisor session's status and log (no model runs), a decision recorded on the owner's
machine for the Library, and an outside agent's work request. A failed or skipped step, or a step missing
from the run, makes the script exit non-zero.

A spec that needs a real session on the owner's machine (a hook's permission hold, a delivered note in its
terminal) names a script of tests/fixtures/scripted_claude/ in journeys.json's ``scripted_claude``, e.g.
``"scripted_claude": {"app/e2e/real/permission-card.real.ts": "permission"}``, and starts the session with
the driver's ``/claude-session``: its owner daemon then has its socket on and Claude Code replaced by
scripts/scripted_claude.py (scripts/team_chat_scripted_owner.py).

The journeys record bugs instead of fixing them (docs/design/team-chat/findings/README.md). A failed step
with no finding mark gets a draft finding in its journey's file, with its error, trace and log lines, and
its run folder is kept; a draft fails the run until it is triaged. A step whose title ends with an open
finding's id, ``(F-<journey>-<n>)``, is reported KNOWN when it fails, with ``--allow-known-findings`` only;
a marked step that passes is an error, so stale marks are found. ``--all`` also fails for each use case of
spec.md section 1 that names a mock-up screen (UC-80 aside) with no step in any spec.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import team_chat_e2e as tc  # noqa: E402
import team_chat_scripted_owner as scripted  # noqa: E402

ROOT = tc.ROOT
APP = ROOT / "app"
REAL = APP / "e2e" / "real"                 # the specs, *.real.ts
CONFIG = "playwright.real.config.ts"
JOURNEY = "app/e2e/real/team-chat.real.ts"  # what runs without --all or --journey
JOURNEYS = REAL / "journeys.json"           # each mock-screen use case's journey, and specs run in parts
SPEC = ROOT / "docs" / "design" / "team-chat" / "spec.md"
FINDINGS = ROOT / "docs" / "design" / "team-chat" / "findings"
ENGINES = ("chromium", "webkit")
NOT_IN_BROWSER = ("UC-80",)                 # a system notification and the dock's number: not a page's
LOG_LINES = 30                              # of the server's and each daemon's log, in a draft finding
SECTION = "## Browser journey (real daemons)"
# A step's title: "<UC ids> [<mock-up screens>] <what is checked>" (spec.md section 1 names both).
TITLE = re.compile(r"^(?P<ucs>UC-\d+(?:, UC-\d+)*) \[(?P<screens>[^\]]+)\] (?P<what>.+)$")
# A known finding's mark, at the end of a step's title: "(F-<journey>-<n>)".
MARK = re.compile(r"\s*\((?P<id>F-(?P<journey>[a-z0-9]+(?:-[a-z0-9]+)*)-(?P<n>\d+))\)\s*$")
# A finding in findings/<journey>.md: its heading, and its fields, one bullet each.
ENTRY = re.compile(r"^## (F-[a-z0-9]+(?:-[a-z0-9]+)*-\d+)\b", re.M)
FIELD = re.compile(r"^- ([a-z][a-z ()/]*): (.*?)\s*$", re.M | re.I)
# What the journey found, stated beside the table (spec section 1: every difference, and why).
NOTES = [
    "**brindle, fixed.** Opening a thread asked the server for 200 replies a page, past the server's largest page "
    "(100): the server answered 422, so a reply another member posted never showed in the thread panel (UC-13). "
    "The thread read now asks for the server's page size "
    "(`tests/test_routes_chat.py::test_c1_a_posted_message_shows_once_a_reply_is_in_its_thread_and_search_finds_only_synced`).",
    "**Server, fixed.** A work request's `Message` came without `request`, which server.md gives it "
    "(`\"request\"?`): `message_view` did not copy the row's `req`. The app draws a request's card, with Accept "
    "and Reject, only from `request`, so the member saw the agent's request as a plain message (UC-31, UC-42). "
    "The server's `message_view` now carries it (server branch `fix/chat-message-request`).",
    "**A local run.** The server allows an address 120 signed-in calls a minute (`bearer_ip`). Every device "
    "here is 127.0.0.1, so this run counts that limit per caller (`team_chat_e2e.SERVER_LAUNCHER`), as separate "
    "devices' own addresses would; both people's screens together made about 235 calls in 40 seconds. And the "
    "whole journey at a machine's pace is more than one person's screens make in a minute (the owner's, about "
    "130 calls in 40 seconds), so it runs in two parts, steps 1-6 and 7-10, each against a server and daemons "
    "of its own, as the sections above do. Neither is a difference from the spec.",
    "**Not drawn by the spec.** A direct message's title is \"Direct message\" on both screens, not the other "
    "person's name (`convTitle` in `ChannelHeader.tsx`); spec.md names no title for one.",
]


def checkout(work: Path, name: str, address: str) -> Path:
    """A local repository whose origin is ``https://<address>.git``: a project of the owner's machine."""
    path = work / name
    if not path.exists():
        path.mkdir()
        for args in (["init", "-q"], ["remote", "add", "origin", f"https://{address}.git"]):
            subprocess.run(["git", *args], cwd=str(path), check=True, capture_output=True)
    return path


class Driver:
    """What the journey asks for that no screen does, as team_chat_e2e.py's sections do it."""

    def __init__(self, run: tc.Run) -> None:
        self.run, self.seed = run, run.server.seed
        self.owner, self.member = run.daemons["owner"], run.daemons["member"]
        self.org = self.seed["chat"]["org"]
        self.agent_token = ""

    def server(self, user: str, method: str, path: str, body: dict | None = None) -> dict:
        """The server's own answer for ``user``, as this driver's device of theirs."""
        status, got = tc.http(method, f"{self.seed['base']}/orgs/{self.org}/chat{path}",
                              self.seed["users"][user]["access_token"], body,
                              {"X-Brindle-Device-Id": f"team-chat-journey-{user}"})
        if status != 200:
            raise tc.Failed(f"the server's {method} {path} for {user}: HTTP {status} {got}")
        return got

    def settings(self, **on: bool) -> None:
        got = self.server("owner", "GET", "/settings")
        if any((got.get("settings") or {}).get(k) != v for k, v in on.items()):
            self.server("owner", "PUT", "/settings", {**on, "if_version": got.get("version", 0)})

    def session(self, body: dict) -> dict:
        """s3's supervisor session of the owner's, in a repository the channel ``conv`` links: the channel
        links a checkout of the owner's through their daemon, then the session's status and its last turn go
        to the server's own routes as s2's uploader sends them. No model runs."""
        conv, address = body["conv"], "github.com/acme/search"
        root = checkout(self.run.work, f"journey-search-{conv}", address)
        linked = self.owner.api("PUT", f"/chat/conversations/{conv}/links", {"repos": [str(root)]})
        if address not in json.dumps(linked.get("links")):
            raise tc.Failed(f"the channel does not link {address}: {linked.get('links')}")
        self.settings(transcripts=True)
        session = f"journey-{uuid.uuid4().hex[:10]}"
        status = {"repo": address, "branch": "feat/cache", "tag": "cache", "goal": "Cache the search index",
                  "state": "working", "conv": conv}
        self.server("owner", "PUT", f"/sessions/{session}", {**status, "event": "start"})
        events = [
            {"v": 1, "masked": 1, "seq": 1, "ts": time.time(), "type": "turn_start", "content": "Cache the search index"},
            {"v": 1, "masked": 1, "seq": 2, "ts": time.time(), "type": "assistant", "content": "Warming the cache.",
             "stop_reason": "end_turn"},
            {"v": 1, "masked": 1, "seq": 3, "ts": time.time(), "type": "turn_end", "reason": "done", "steps": 0},
        ]
        self.server("owner", "POST", f"/sessions/{session}/log",
                    {"first": 1, "events": events, "idempotency_key": uuid.uuid4().hex})
        self.server("owner", "PUT", f"/sessions/{session}", {**status, "event": "milestone", "milestone": "cache warmed"})
        return {"session": session, "tag": "cache", "address": address}

    def decision(self, body: dict) -> dict:
        """A decision recorded on the owner's machine (``brindle decide``), queued for the Library: found in
        the Library from both daemons before it is linked in a message."""
        topic = f"{body.get('topic') or 'cache plan'} {uuid.uuid4().hex[:6]}"
        root = checkout(self.run.work, "journey-library", "github.com/acme-search/search-lib")
        self.owner.api("POST", "/decisions", {"repo": str(root), "topic": topic, "decision": "Keep the cache in Redis",
                                              "rationale": "it is deployed"})

        def found(d: tc.Daemon):
            return next((x for x in d.api("GET", "/analysis-docs").get("docs") or []
                         if topic in str(x.get("title") or "")), None)

        doc = tc.look("the decision to reach the Library from the owner's daemon", lambda: found(self.owner),
                      step=tc.SERVER_STEP)
        tc.look("the decision to reach the Library from the member's daemon", lambda: found(self.member),
                step=tc.SERVER_STEP)
        return {"doc": doc["doc_id"], "title": doc.get("title") or topic}

    def work_request(self, body: dict) -> dict:
        """a3's outside agent, registered by the owner (the organization's admin) with the channel ``conv``
        granted, asks the member for work there with its own token."""
        conv = body["conv"]
        self.settings(outside_agents=True)
        made = self.owner.api("POST", "/chat/agents", {"name": "planner-bot", "grants": {
            "channels": [conv], "chat": True, "work_requests": True, "library": "none", "rules": "none",
            "learnings": "none"}})
        self.settings(agent_work_requests=True)
        handle = (self.member.api("GET", "/chat").get("me") or {}).get("handle")
        status, got = tc.http("POST", f"{self.seed['base']}/chat/agent/send_work_request", made["token"], {
            "to": handle, "channel": conv, "title": body.get("title") or "Add a changelog entry",
            "text": "Please add an entry for 0.7.", "idempotency_key": uuid.uuid4().hex})
        if status != 200:
            raise tc.Failed(f"the agent's send_work_request: HTTP {status} {got}")
        return {"request": got["request"]["id"].removeprefix("request:"), "agent": made["agent"]}

    def channel(self, body: dict) -> dict:
        """The second part's starting point, which the first part made on screen (UC-11): the owner's private
        channel ``name`` with the member in it, made through the owner's daemon."""
        made = self.owner.api("POST", "/chat/conversations", {"type": "channel", "name": body["name"],
                                                              "visibility": "private",
                                                              "members": [{"kind": "person", "id": "member"}]})
        return {"conv": made["conv"]}

    # -- inbox-supervisors journey's stand-ins --
    # app/e2e/real/inbox-supervisors.real.ts's driver actions, served by name (inbox_supervisors_actions).

    def inbox_supervisors_actions(self) -> dict:
        self.statuses: dict[str, tuple[str, dict]] = {}   # session -> (whose, its last status)
        self.agents: dict[str, dict] = {}                  # conv -> the outside agent granted it
        self.handles: dict[str, str] = {}                  # owner/member -> their chat handle
        self.linked: set[str] = set()                      # channels linked to the checkout
        self.linked_on = False                             # transcripts switched on
        return {"/room": self.room, "/supervisor": self.supervisor, "/log": self.log, "/status": self.status,
                "/post": self.post, "/supervisor-request": self.supervisor_request, "/agent": self.agent,
                "/a2a": self.a2a, "/request-act": self.request_act, "/ask-teammate": self.ask_teammate,
                "/pane": self.pane, "/allow": self.allow, "/migration": self.migration, "/mail": self.mail}

    def room(self, body: dict) -> dict:
        """A channel of the owner's, ``visibility`` (default private), with ``members`` (default the member;
        ``[]`` for none), made through the owner's daemon; ``link``: also link github.com/acme/search, as a
        supervisor's channel does."""
        members = body.get("members", ["member"])
        made = self.owner.api("POST", "/chat/conversations", {
            "type": "channel", "name": body["name"], "visibility": body.get("visibility") or "private",
            "members": [{"kind": "person", "id": m} for m in members]})
        if body.get("link"):
            root = checkout(self.run.work, f"journey-search-{made['conv']}", "github.com/acme/search")
            self.owner.api("PUT", f"/chat/conversations/{made['conv']}/links", {"repos": [str(root)]})
            self.linked.add(made["conv"])
        return {"conv": made["conv"], "handles": {who: self.handle(who) for who in ("owner", "member")}}

    def handle(self, who: str) -> str:
        d = self.owner if who == "owner" else self.member
        if who not in self.handles:
            self.handles[who] = tc.look(f"the {who}'s handle", lambda: (d.api("GET", "/chat").get("me") or {}).get("handle"))
        return self.handles[who]

    def supervisor(self, body: dict) -> dict:
        """A supervisor session of ``who``'s (owner or member) in the repository the channel ``conv`` links, as
        s2's uploader sends it: its status (``tag``, ``goal``, ``state``, ``milestone``) and its log
        (``events``: native events, numbered here; default one finished turn). No model runs."""
        who, conv, address = body.get("who") or "owner", body["conv"], "github.com/acme/search"
        # The server allows a caller 120 calls a minute: the channel is linked, and transcripts switched on, once.
        if conv not in self.linked:
            root = checkout(self.run.work, f"journey-search-{conv}", address)
            linked = self.owner.api("PUT", f"/chat/conversations/{conv}/links", {"repos": [str(root)]})
            if address not in json.dumps(linked.get("links")):
                raise tc.Failed(f"the channel does not link {address}: {linked.get('links')}")
            self.linked.add(conv)
        if not self.linked_on:
            self.settings(transcripts=True)
            self.linked_on = True
        session = f"journey-{uuid.uuid4().hex[:10]}"
        # A tag is a person's own among their live sessions: each step's session gets one of its own.
        tag = f"{body.get('tag') or 'cache'}-{uuid.uuid4().hex[:4]}"
        status = {"repo": address, "branch": body.get("branch") or "feat/cache", "tag": tag,
                  "goal": body.get("goal") or "Cache the search index", "state": body.get("state") or "working",
                  "conv": conv}
        self.server(who, "PUT", f"/sessions/{session}", {**status, "event": "start"})
        events = body.get("events") or [
            {"type": "turn_start", "content": status["goal"]},
            {"type": "assistant", "content": "Warming the cache.", "stop_reason": "end_turn"},
            {"type": "turn_end", "reason": "done", "steps": 0}]
        self.log({"who": who, "session": session, "events": events, "first": 1})
        if body.get("milestone"):
            self.server(who, "PUT", f"/sessions/{session}", {**status, "event": "milestone",
                                                             "milestone": body["milestone"]})
        self.statuses[session] = (who, status)
        return {"session": session, "tag": status["tag"], "address": address, "sub": who,
                "handle": self.handle(who), "device": f"team-chat-journey-{who}"}

    def log(self, body: dict) -> dict:
        """Native events appended to a session's log from ``first`` (each numbered, masked as uploaded)."""
        first, now = int(body.get("first") or 1), time.time()
        events = [{"v": 1, "masked": 1, "seq": first + i, "ts": now + i / 1000, **e}
                  for i, e in enumerate(body["events"])]
        return self.server(body.get("who") or "owner", "POST", f"/sessions/{body['session']}/log",
                           {"first": first, "events": events, "idempotency_key": uuid.uuid4().hex})

    def status(self, body: dict) -> dict:
        """A session's status again, with ``change`` (e.g. ``{"state": "waiting_owner"}``)."""
        who, status = self.statuses[body["session"]]
        status = {**status, **(body.get("change") or {})}
        self.statuses[body["session"]] = (who, status)
        return self.server(who, "PUT", f"/sessions/{body['session']}", {**status, "event": body.get("event") or "state"})

    def mention(self, who: str, session: str | None = None, tag: str | None = None) -> dict:
        m = {"handle": self.handle(who) + (f".{tag}" if tag else ""), "sub": who}
        return {**m, "session": session, "tag": tag} if session else m

    def post(self, body: dict) -> dict:
        """A message of ``who``'s in ``conv`` (``root`` for a reply), mentioning ``to`` (people's subs): with
        ``session``, sent ``as`` it (``kind``: update, question, answer), as s2's team_post_message sends it."""
        send = {"text": body["text"], "idempotency_key": uuid.uuid4().hex,
                "mentions": [self.mention(sub) for sub in body.get("to") or []]}
        if body.get("session"):
            send["as"] = {"session": body["session"], "kind": body.get("kind") or "update"}
        if body.get("root"):
            send["root"] = body["root"]
        if body.get("expects_answer"):
            send["expects_answer"] = True
        got = self.server(body.get("who") or "owner", "POST", f"/conversations/{body['conv']}/messages", send)
        return {"seq": got.get("seq"), "root": got.get("root")}

    def supervisor_request(self, body: dict) -> dict:
        """A work request from a session of ``who``'s to the person ``to`` in ``conv`` (s2's
        team_send_work_request): its id."""
        got = self.server(body.get("who") or "owner", "POST", f"/conversations/{body['conv']}/requests", {
            "to": {"sub": body.get("to") or "member"}, "title": body["title"], "text": body.get("text") or "",
            "as": {"session": body["session"]}, "idempotency_key": uuid.uuid4().hex})
        return {"request": got["request"]["request"], "seq": got.get("seq")}

    def agent(self, body: dict) -> dict:
        """planner-bot, registered by the owner with ``conv`` granted (once per channel), asks ``to`` (default
        the member) for work there: ``{"request", "agent"}``."""
        conv = body["conv"]
        if conv not in self.agents:
            self.settings(outside_agents=True)
            made = self.owner.api("POST", "/chat/agents", {"name": f"planner-bot-{uuid.uuid4().hex[:4]}", "grants": {
                "channels": [conv], "chat": True, "work_requests": True, "library": "none", "rules": "none",
                "learnings": "none"}})
            self.settings(agent_work_requests=True)
            self.agents[conv] = made
        made = self.agents[conv]
        status, got = tc.http("POST", f"{self.seed['base']}/chat/agent/send_work_request", made["token"], {
            "to": self.handle(body.get("to") or "member"), "channel": conv, "title": body["title"],
            "text": body.get("text") or "Please add a dry-run flag.", "idempotency_key": uuid.uuid4().hex})
        if status != 200:
            raise tc.Failed(f"the agent's send_work_request: HTTP {status} {got}")
        return {"request": got["request"]["id"].removeprefix("request:"), "agent": made["agent"],
                "name": made.get("name") or ""}

    def a2a(self, body: dict) -> dict:
        """The agent of ``conv``'s own view of its request, over A2A: ``op`` cancel (CancelTask), answer
        (SendMessage with ``text``) or get (GetTask). The task as the agent sees it."""
        token, task = self.agents[body["conv"]]["token"], f"request:{body['request']}"
        method, params = {
            "cancel": ("CancelTask", {"id": task}),
            "get": ("GetTask", {"id": task}),
            "answer": ("SendMessage", {"message": {"role": "ROLE_USER", "messageId": uuid.uuid4().hex, "taskId": task,
                                                   "parts": [{"text": body.get("text") or ""}]}}),
        }[body["op"]]
        status, got = tc.http("POST", f"{self.seed['base']}/chat/a2a", token,
                              {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:8], "method": method, "params": params},
                              {"A2A-Version": "1.0"})
        if status != 200 or "result" not in got:
            raise tc.Failed(f"the agent's A2A {method}: HTTP {status} {got}")
        return got["result"]

    def request_act(self, body: dict) -> dict:
        """An act on a request (``action``; ``text``, ``summary`` or ``reason`` as it takes): with ``session``,
        a supervisor's (s2's team_request_status) sent as that session of ``who``'s, as the verb sends it;
        without, ``who``'s own."""
        act = {"action": body["action"], "expect": body.get("expect") or "submitted",
               **{k: body[k] for k in ("text", "summary", "reason") if body.get(k)}}
        if body.get("session"):
            act["as"] = {"session": body["session"]}
        return self.server(body.get("who") or "member", "POST", f"/requests/{body['request']}/act", act)

    def ask_teammate(self, body: dict) -> dict:
        """The owner asks the member to take a plan (Ask a teammate, UC-48: the request the owner's daemon
        sends for it, server.md's CreateRequest with ``about.plan``): its id."""
        got = self.server("owner", "POST", f"/conversations/{body['conv']}/requests", {
            "to": {"sub": "member"}, "title": body["title"], "text": "", "about": {"plan": f"doc_{uuid.uuid4().hex[:8]}"},
            "idempotency_key": uuid.uuid4().hex})
        return {"request": got["request"]["request"]}

    def pane(self, body: dict) -> dict:
        """What the tmux pane of ``agent``, a session of the owner's scripted Claude Code (``/claude-session``),
        shows now: ``{"text"}``, the terminal the owner's session view draws."""
        if not isinstance(self.owner, scripted.ScriptedOwner):
            raise tc.Failed("no scripted Claude Code: journeys.json names no script for this spec")
        window = self.owner.api("GET", f"/agents/{body['agent']}")["window"]
        shown = subprocess.run(["tmux", "-L", self.owner.tmux, "capture-pane", "-p", "-J", "-S", "-200", "-t", window],
                               capture_output=True, text=True, check=False)
        if shown.returncode != 0:
            raise tc.Failed(f"tmux capture-pane {window}: {shown.stderr.strip()}")
        return {"text": shown.stdout}

    def migration(self, body: dict) -> dict:
        """The part's one Claude Code session of the owner's (scripted), in a channel of its own with the
        member: started on the first call, the same ``{"conv", "agent"}`` after (Playwright starts a new
        worker after a failed step, so the spec cannot keep it)."""
        if not getattr(self, "migrating", None):
            self.grants()
            conv = self.room({"name": f"is-migrate-{uuid.uuid4().hex[:6]}"})["conv"]
            got = scripted.claude_session(self.owner, {"conv": conv, "prompt": "Run the migration on staging"})
            self.fetchable(Path(got["repo"]))
            # Its script waits for a line typed into its pane, so it pushes only once staging is there; typed
            # once it waits for one (keys sent before it reads are lost).
            tc.look("the scripted session waiting for staging",
                    lambda: "Ready when staging is." in self.pane({"agent": got["agent"]})["text"])
            window = self.owner.api("GET", f"/agents/{got['agent']}")["window"]
            subprocess.run(["tmux", "-L", self.owner.tmux, "send-keys", "-t", window, "Staging is ready", "Enter"],
                           check=True, capture_output=True)
            self.migrating = {"conv": conv, "agent": got["agent"]}
        return self.migrating

    def mail(self, body: dict) -> dict:
        """What the owner's daemon has queued for ``agent``'s session (its lead's mail, delivered or held for
        read_messages), read from the daemon's own database, read-only: ``{"mail": [{"sender", "held"}]}``.
        No daemon route lists it; read_messages is the session's own tool."""
        import sqlite3

        db = sqlite3.connect(f"{(self.owner.home / 'brindle.db').as_uri()}?mode=ro", uri=True)
        try:
            rows = db.execute("SELECT sender_id, held FROM inbox WHERE agent_id=? ORDER BY id",
                              (body["agent"],)).fetchall()
        finally:
            db.close()
        return {"mail": [{"sender": s, "held": bool(h)} for s, h in rows]}

    def grants(self) -> None:
        """The org's policy lets its members keep an approval (Allow, not only Allow once), as an admin sets
        it in the org's permissions: the seeded org sets no permission_grants. A daemon refetches the org's
        policy only once its entitlement names a newer version, which it is next issued hours later; so the
        owner's cached copy is dropped too, and the daemon reads the policy as one started after it was set."""
        got = self.owner.api("GET", "/org-permissions")
        org = got["identity"]["org_id"]
        self.owner.api("PUT", "/org-permissions/policy", {
            "org_id": org, "actor_sub": got["identity"]["sub"],
            "if_version": got["policy"]["version"], "role": None,
            "permission_grants": {"allow": True, "kinds": ["read", "write", "edit", "bash", "fetch", "mcp", "other"],
                                  "overridable": [], "max_minutes": 60, "max_uses": 100, "allow_persistent": True,
                                  "lifetimes": ["session", "time", "forever"],
                                  "scopes": ["branch", "remote", "repo", "all"],
                                  # Named: one the server stores without a name then fails the daemon's own
                                  # read of the policy (org_name must be a string).
                                  "org_name": "Acme"}})
        (self.owner.home / "pro" / f"policy-v2-{org}.json").unlink(missing_ok=True)

    @staticmethod
    def fetchable(repo: Path) -> None:
        """Give ``repo`` a second remote, ``staging``: a local bare copy with a ``main`` branch, which the
        scripted session pushes to (the push the owner is asked about). Its origin stays as it is (the
        address the channel's link matches) and is never fetched or pushed: nothing goes to the network."""
        bare = repo.with_name(repo.name + "-staging.git")
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True,
                              text=True).stdout.strip()
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "push", "-q", str(bare), f"{head}:refs/heads/main"], cwd=str(repo), check=True,
                       capture_output=True)
        for args in (["remote", "add", "staging", str(bare)], ["fetch", "-q", "staging"],
                     ["remote", "set-head", "staging", "main"]):
            subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True)

    def allow(self, body: dict) -> dict:
        """The owner allows, once, what the hook holds for ``agent``'s session, as the Inbox's Allow once sends
        it; or, where the hold has ended and Claude Code asks in its own terminal, answers yes there, as the
        owner would at the session's terminal: ``{"allowed"}``, whether there was either."""
        held = next((i["permission"] for i in self.owner.api("GET", "/inbox")
                     if i.get("kind") == "permission" and i.get("agent_id") == body["agent"]
                     and (i.get("permission") or {}).get("via") == "hook"), None)
        if held:
            self.owner.api("POST", f"/inbox/{body['agent']}/permission",
                           {"request": held["request_id"], "digest": held["digest"], "choice": "allow_once"})
            return {"allowed": True}
        pane = self.pane(body)["text"].rstrip().splitlines()
        asking = any("Do you want to proceed?" in line for line in pane[-4:])
        if asking:
            window = self.owner.api("GET", f"/agents/{body['agent']}")["window"]
            subprocess.run(["tmux", "-L", self.owner.tmux, "send-keys", "-t", window, "1", "Enter"], check=True,
                           capture_output=True)
        return {"allowed": asking}

    def serve(self) -> ThreadingHTTPServer:
        """A local address the journey posts to: ``/<action>`` with a JSON body, answered with JSON."""
        actions = {"/session": self.session, "/decision": self.decision, "/work-request": self.work_request,
                   "/channel": self.channel}
        # A real session on the owner's daemon, its Claude Code scripted (team_chat_scripted_owner).
        actions["/claude-session"] = lambda body: scripted.claude_session(self.owner, body)
        actions.update(self.inbox_supervisors_actions())

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:      # noqa: N802 (http.server's name)
                action = actions.get(urllib.parse.urlsplit(self.path).path)
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    if action is None:
                        raise tc.Failed(f"no such action: {self.path}")
                    code, answer = 200, action(json.loads(self.rfile.read(length) or b"{}"))
                except (tc.Failed, OSError, KeyError, ValueError) as e:
                    code, answer = 500, {"error": f"{type(e).__name__}: {e}"}
                raw = json.dumps(answer).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args) -> None:
                pass

        httpd = ThreadingHTTPServer((tc.LOCAL, 0), Handler)
        threading.Thread(target=httpd.serve_forever, name="journey-driver", daemon=True).start()
        return httpd


def _steps(report_file: Path) -> list[dict]:
    """Every test of Playwright's JSON report: its title, engine, status and first error."""
    try:
        suites = json.loads(report_file.read_text()).get("suites", [])
    except (OSError, ValueError):
        return []
    found: list[dict] = []

    def walk(suite: dict) -> None:
        for spec in suite.get("specs", []):
            for test in spec.get("tests", []):
                results = test.get("results") or [{}]
                error = next((r.get("error") for r in results if r.get("error")), None) or {}
                message = re.sub(r"\x1b\[[0-9;]*m", "", error.get("message") or "").strip()
                trace = next((a.get("path") for r in results for a in r.get("attachments") or []
                              if a.get("name") == "trace" and a.get("path")), "")
                found.append({"title": spec.get("title", ""), "engine": test.get("projectName", ""),
                              "status": test.get("status", ""), "error": message, "trace": _rel(trace)})
        for inner in suite.get("suites", []):
            walk(inner)

    for suite in suites:
        walk(suite)
    return found


def _rel(path: str | Path) -> str:
    """``path`` from the checkout's root where it is under it, as the report and the findings name files."""
    if not path:
        return ""
    try:
        return Path(path).resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def _tails(work: Path) -> str:
    """The last LOG_LINES lines of the run's server log and of each daemon's."""
    out = []
    for name in ("server.log", *(f"daemon-{who}.log" for who in tc.USERS)):
        try:
            lines = (work / name).read_text(errors="replace").splitlines()[-LOG_LINES:]
        except OSError as e:
            lines = [f"(not read: {e})"]
        out.append("\n".join([f"==> {name} <==", *lines]))
    return "\n".join(out)


def _part(engine: str, spec: Path, part: str, keep: bool, script: str | None = None) -> list[dict]:
    """One part of ``spec`` (its E2E_PART; "" for a spec that runs whole) in ``engine``, against a run of its
    own: its steps as the Playwright report gives them. A step that failed with no finding mark keeps the
    run's folder, and carries the folder and its logs' last lines for its draft finding. ``script``: the
    owner's Claude Code script (journeys.json's ``scripted_claude``), for a spec that starts a session."""
    with tc.Run(keep, per_caller=True, make=scripted.daemons(script)) as run:
        for d in run.daemons.values():
            tc.wait_link_settled(d, "connect, subscribe and catch up")
        httpd = Driver(run).serve()
        try:
            with tempfile.TemporaryDirectory(prefix="team-chat-journey-") as tmp:
                report_file = Path(tmp) / "playwright.json"
                out = "-".join(x for x in (engine, spec.name.removesuffix(".real.ts"), part) if x)
                env = {**tc._child_env(), "PLAYWRIGHT_JSON_OUTPUT_NAME": str(report_file), "E2E_PART": part,
                       "E2E_ENGINE": out, "E2E_DRIVER": f"http://{tc.LOCAL}:{httpd.server_address[1]}"}
                for name, d in run.daemons.items():
                    env[f"E2E_{name.upper()}_DAEMON"] = f"http://{tc.LOCAL}:{d.port}"
                    env[f"E2E_{name.upper()}_TOKEN"] = d.token
                subprocess.run(["npx", "playwright", "test", "-c", CONFIG, spec.relative_to(APP).as_posix(),
                                f"--project={engine}", "--reporter=list,json"], cwd=str(APP), env=env, check=False)
                steps = _steps(report_file)
            failed = [s for s in steps if s["status"] == "unexpected" and not MARK.search(s["title"])]
            if failed:
                run.keep = True
                logs = _tails(run.work)
                for s in failed:
                    s.update(run=str(run.work), logs=logs)
            return steps
        finally:
            httpd.shutdown()


# -- the plan: journeys, steps, findings ----------------------------------------------------------


def load_plan(path: Path | None = None) -> dict:
    """app/e2e/real/journeys.json: each journey's spec and use cases, and the specs run in parts."""
    return json.loads((path or JOURNEYS).read_text())


def all_specs() -> list[Path]:
    """Every spec in app/e2e/real/."""
    return sorted(REAL.glob("*.real.ts"))


def _literals(source: str) -> list[str]:
    """The string literals of a TypeScript file, outside its comments: quoted strings, and template literals
    with no ``${...}`` in them, each unescaped."""
    found, i, n = [], 0, len(source)
    while i < n:
        if source.startswith("//", i):
            end = source.find("\n", i)
            i = n if end < 0 else end
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif source[i] in "\"'`":
            quote, j, chars, plain = source[i], i + 1, [], True
            while j < n and source[j] != quote and not (quote != "`" and source[j] == "\n"):
                if source[j] == "\\":
                    chars.append(source[j + 1:j + 2])
                    j += 2
                elif quote == "`" and source.startswith("${", j):
                    plain, depth, j = False, 1, j + 2
                    while j < n and depth:
                        depth += {"{": 1, "}": -1}.get(source[j], 0)
                        j += 1
                else:
                    chars.append(source[j])
                    j += 1
            if plain:
                found.append("".join(chars))
            i = j + 1
        else:
            i += 1
    return found


def spec_steps(spec: Path) -> list[str]:
    """The step titles of ``spec``, read statically: each string literal that is a step's title (TITLE)."""
    return [text for text in _literals(spec.read_text()) if TITLE.match(text)]


def screen_ucs(spec: Path | None = None) -> list[str]:
    """spec.md section 1's use cases whose entry names a mock-up screen (a name in backticks in its Screen
    column, drawn or "not drawn"), except NOT_IN_BROWSER."""
    text = (spec or SPEC).read_text()
    section = text[text.index("## 1."):text.index("\n## 2.")]
    found = []
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 5 and re.fullmatch(r"UC-\d+", cells[0]) and "`" in cells[2] \
                and cells[0] not in NOT_IN_BROWSER:
            found.append(cells[0])
    return found


def plan_problems(plan: dict, ucs: list[str]) -> list[str]:
    """Where journeys.json and spec.md disagree: a use case with no journey or two, one that is not a
    mock-screen use case, a journey whose spec is missing."""
    problems, owner = [], {}
    for name, j in plan["journeys"].items():
        if not (ROOT / j["spec"]).exists():
            problems.append(f"{name}: its spec {j['spec']} is missing")
        for uc in j["ucs"]:
            if uc in owner:
                problems.append(f"{uc} is in two journeys: {owner[uc]} and {name}")
            owner[uc] = name
    problems += [f"{uc} names a mock-up screen but is in no journey" for uc in ucs if uc not in owner]
    problems += [f"{uc} is in {owner[uc]} but is not a use case that names a mock-up screen"
                 for uc in owner if uc not in ucs]
    return problems


def covering(specs: list[Path]) -> dict[str, list[tuple[str, str]]]:
    """Each use case named by a step: ``(spec, title)`` of every step that names it."""
    found: dict[str, list[tuple[str, str]]] = {}
    for spec in specs:
        for title in spec_steps(spec):
            for uc in TITLE.match(title)["ucs"].split(", "):
                found.setdefault(uc, []).append((_rel(spec), title))
    return found


def coverage_rows(plan: dict, specs: list[Path], ucs: list[str] | None = None) -> list[tuple[str, str, str]]:
    """The coverage check: a FAIL for each mock-screen use case with no step in any of ``specs``, and for
    each place journeys.json and spec.md disagree."""
    ucs = screen_ucs() if ucs is None else ucs
    steps = covering(specs)
    owner = {uc: (name, j["spec"]) for name, j in plan["journeys"].items() for uc in j["ucs"]}
    rows = [("FAIL", "coverage: journeys.json", p) for p in plan_problems(plan, ucs)]
    for uc in ucs:
        if uc not in steps:
            journey, spec = owner.get(uc, ("no journey", "no spec"))
            rows.append(("FAIL", f"coverage: {uc}", f"no step in any spec names it ({journey}, {spec})"))
    if not rows:
        rows.append(("PASS", "coverage", f"each of the {len(ucs)} mock-screen use cases has a step"))
    return rows


def step_journey(spec: Path, title: str, plan: dict) -> str | None:
    """The journey a step's findings go to: its spec's journey, or for a spec of no journey (team-chat.real.ts)
    the journey of the step's first use case."""
    for name, j in plan["journeys"].items():
        if j["spec"] == _rel(spec):
            return name
    m = TITLE.match(MARK.sub("", title))
    first = m["ucs"].split(", ")[0] if m else ""
    return next((name for name, j in plan["journeys"].items() if first in j["ucs"]), None)


def findings(journey: str) -> dict[str, dict[str, str]]:
    """findings/<journey>.md's entries: id to its fields (lower-case names), first value of each."""
    try:
        text = (FINDINGS / f"{journey}.md").read_text()
    except OSError:
        return {}
    heads = list(ENTRY.finditer(text))
    found: dict[str, dict[str, str]] = {}
    for i, head in enumerate(heads):
        body = text[head.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        fields: dict[str, str] = {}
        for f in FIELD.finditer(body):
            fields.setdefault(f.group(1).strip().lower(), f.group(2))
        found[head.group(1)] = fields
    return found


def draft(journey: str, step: dict, engine: str) -> tuple[str, bool]:
    """A draft finding for a failed step with no mark, appended to findings/<journey>.md: ``(id, written)``.
    A step that already has a draft or open entry for this browser gets no second one: its id, not written."""
    title = MARK.sub("", step["title"])
    entries = findings(journey)
    for fid, f in entries.items():
        if f.get("state") in ("draft", "open") and f.get("step") == title and f.get("browser") == engine:
            return fid, False
    fid = f"F-{journey}-{1 + max((int(e.rsplit('-', 1)[1]) for e in entries), default=0)}"
    m = TITLE.match(title)
    ucs, screens, what = (m["ucs"], m["screens"], m["what"]) if m else ("", "", title)
    error = step.get("error") or step.get("status", "")
    evidence = ", ".join(x for x in (step.get("trace") and f"trace {step['trace']}",
                                     step.get("run") and f"run folder {step['run']}") if x)
    entry = "\n".join([
        f"## {fid}: {what}",
        "",
        f"- UC: {ucs}",
        f"- journey: {journey}",
        f"- browser: {engine}",
        f"- step: {title}",
        f"- evidence: {evidence or 'none kept'}",
        "- suspected cause: (to fill in)",
        "- repo: (to fill in: brindle | pawdelta-web | both)",
        "- state: draft",
        "",
        "### Steps to reproduce",
        "",
        f"`BRINDLE_SERVER_REPO=<the server repository> uv run python scripts/team_chat_browser_journey.py "
        f"--journey {journey} --browser {engine} --keep`: the step above.",
        "",
        "### Expected",
        "",
        f"(to fill in: what spec.md's {ucs or 'use case'} and mock.html's {screens or 'screen'} show)",
        "",
        "### Actual",
        "",
        "```text",
        error,
        "```",
        "",
        "### Log",
        "",
        "```text",
        step.get("logs") or "(no log kept)",
        "```",
        "",
    ])
    path = FINDINGS / f"{journey}.md"
    text = path.read_text() if path.exists() else f"# Findings: {journey}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip("\n") + "\n\n" + entry)
    return fid, True


def judge(engine: str, spec: Path, steps: list[dict], expected: int, allow_known: bool,
          plan: dict) -> list[tuple[str, str, str]]:
    """``(outcome, step, detail)`` for each step of one engine's run of ``spec``, and a FAIL when fewer
    than its ``expected`` steps ran. A marked step that fails is KNOWN, given --allow-known-findings and its
    finding open; a marked step that passes is a FAIL (a stale mark). A failed step with no mark is a FAIL,
    and gets a draft finding."""
    results: list[tuple[str, str, str]] = []
    for s in steps:
        title, status = s["title"], s["status"]
        first = s["error"].splitlines()[0] if s.get("error") else ""
        failed = status + (f": {first}" if first else "")
        mark = MARK.search(title)
        if mark:
            fid, journey = mark["id"], mark["journey"]
            state = findings(journey).get(fid, {}).get("state")
            if not allow_known:
                outcome, detail = "FAIL", f"marked {fid}: a known finding's mark needs --allow-known-findings"
            elif state != "open":
                outcome, detail = "FAIL", (f"marked {fid}, which findings/{journey}.md does not have as "
                                           f"state: open ({state or 'no entry'})")
            elif status == "expected":
                outcome, detail = "FAIL", f"marked {fid} but passed: set its state: fixed and take the mark off"
            elif status == "unexpected":
                outcome, detail = "KNOWN", f"{fid}: {failed}"
            else:
                outcome, detail = "FAIL", failed
        elif status == "expected":
            outcome, detail = "PASS", "passed"
        else:
            outcome, detail = "FAIL", failed
            journey = step_journey(spec, title, plan) if status == "unexpected" else None
            if journey:
                fid, written = draft(journey, s, engine)
                detail += f"; {'drafted' if written else 'already'} {fid} in findings/{journey}.md"
        results.append((outcome, f"{engine}: {title}", detail))
    if len(steps) < expected:
        results.append(("FAIL", f"{engine}: {_rel(spec)}", f"{len(steps)} of its {expected} steps ran"))
    return results


def draft_rows(journeys: set[str]) -> list[tuple[str, str, str]]:
    """A FAIL for each draft finding of ``journeys``: a draft fails the run until it is triaged."""
    return [("FAIL", f"findings: {fid}", f"a draft in findings/{journey}.md: set state: open with expected, "
             "suspected cause and repo, or delete it if the step was wrong")
            for journey in sorted(journeys) for fid, f in findings(journey).items() if f.get("state") == "draft"]


def journey(engine: str, spec: Path, keep: bool, allow_known: bool, plan: dict) -> list[tuple[str, str, str]]:
    """One engine's run of ``spec``, each of its parts (journeys.json's ``parts``; one if none) against a
    run of its own (server, store, daemons, ports): ``(outcome, step, detail)`` per step, as ``judge`` says.
    A spec with no steps yet starts nothing.

    The server allows an address 120 signed-in calls a minute (``bearer_ip``). Here every device is
    127.0.0.1, so the server counts that limit per caller (team_chat_e2e.SERVER_LAUNCHER), as separate
    devices' own addresses would. And a whole journey at a machine's pace can be more than a person's screens
    make in a minute (team-chat.real.ts's owner, about 130 calls in 40 seconds), so such a spec runs in
    parts, as team_chat_e2e.py runs each section against a server of its own."""
    expected = len(spec_steps(spec))
    if not expected:
        return []
    results: list[tuple[str, str, str]] = []
    steps: list[dict] = []
    for part in plan.get("parts", {}).get(_rel(spec), [""]):
        try:
            steps += _part(engine, spec, part, keep, plan.get("scripted_claude", {}).get(_rel(spec)))
        except tc.Failed as e:
            results.append(("FAIL", f"{engine}: {_rel(spec)} part {part or 'whole'} setup", str(e)))
    return results + judge(engine, spec, steps, expected, allow_known, plan)


def listing(plan: dict, specs: list[Path], allow_known: bool) -> int:
    """--list: each mock-screen use case with its journey, spec and the specs whose steps name it; each
    known mark and its finding's state; the specs a run would start. Non-zero when journeys.json and
    spec.md disagree."""
    ucs = screen_ucs()
    steps = covering(all_specs())
    owner = {uc: (name, j["spec"]) for name, j in plan["journeys"].items() for uc in j["ucs"]}
    print(f"{len(ucs)} use cases name a mock-up screen ({', '.join(NOT_IN_BROWSER)} aside):")
    for uc in ucs:
        name, spec = owner.get(uc, ("NO JOURNEY", "-"))
        per_spec = Counter(Path(where).name for where, _ in steps.get(uc, []))
        where = ", ".join(f"{s} ({n} step{'' if n == 1 else 's'})"
                          for s, n in sorted(per_spec.items())) or "no step yet"
        print(f"  {uc:<6}  {name:<20}  {spec:<44}  {where}")
    marks = [(s, MARK.search(t)) for s in all_specs() for t in spec_steps(s) if MARK.search(t)]
    if marks:
        print("Known marks:")
    for s, m in marks:
        state = findings(m["journey"]).get(m["id"], {}).get("state") or "no entry"
        print(f"  {m['id']:<28}  {s.name:<32}  {state}" + ("" if allow_known else "  (needs --allow-known-findings)"))
    print("A run starts: " + ", ".join(f"{_rel(s)} ({len(spec_steps(s))} steps)" for s in specs))
    problems = plan_problems(plan, ucs)
    for p in problems:
        print(f"ERROR {p}")
    return 1 if problems else 0


def write_report(results: list[tuple[str, str, str]]) -> None:
    """The "Browser journey (real daemons)" section of e2e-report.md, in place of the one there, if any."""
    import datetime

    rows = []
    for outcome, name, detail in results:
        engine, _, title = name.partition(": ")
        m = TITLE.match(title)
        ucs, screens, what = (m["ucs"], m["screens"], m["what"]) if m else ("", "", title)
        rows.append(f"| {outcome} | {engine} | {ucs} | {screens} | {what.replace('|', '/')} | {detail.replace('|', '/')} |")
    passed = sum(1 for o, _, _ in results if o == "PASS")
    known = sum(1 for o, _, _ in results if o == "KNOWN")
    section = "\n".join([
        SECTION,
        "",
        f"The journey's screens in a real browser, over two real daemons and the server's code (`{JOURNEY}`, "
        f"run by `scripts/team_chat_browser_journey.py`, config `app/{CONFIG}`): no fake daemon. Each engine's "
        "two parts run against a server and two daemons of their own; the owner and the member each have a browser context on their "
        "own daemon, and each step is checked on the other person's screen. Each step names its use cases and the "
        "mock-up screens (spec.md section 1).",
        "",
        f"- Run on {datetime.date.today().isoformat()}; brindle at `{tc._commit(tc.ROOT)}`, the server at "
        f"`{tc._commit(tc.server_repo())}`. {passed} of {len(results)} steps passed"
        + (f", {known} failed on known findings (docs/design/team-chat/findings/)." if known else "."),
        "- Reproduce: `BRINDLE_SERVER_REPO=<the server repository> uv run python scripts/team_chat_browser_journey.py "
        "--write-report`.",
        "",
        "| Result | Engine | UC | Screens | Step | Detail |",
        "|---|---|---|---|---|---|",
        *rows,
        "",
        "### What the run found",
        "",
        *[f"- {note}" for note in NOTES],
        "",
    ])
    text = tc.REPORT.read_text() if tc.REPORT.exists() else ""
    start = text.find(SECTION)
    if start < 0:
        text = text.rstrip("\n") + "\n\n" + section
    else:
        after = text.find("\n## ", start + len(SECTION))
        text = text[:start] + section + (text[after + 1:] if after >= 0 else "")
    tc.REPORT.write_text(text)


def report(results: list[tuple[str, str, str]]) -> int:
    """Print each result; non-zero when any is neither PASS nor KNOWN, or there are none."""
    for outcome, name, detail in results:
        print(f"{outcome} {name}" + (f": {detail}" if detail else ""))
    failed = [r for r in results if r[0] not in ("PASS", "KNOWN")]
    known = sum(1 for r in results if r[0] == "KNOWN")
    print(f"{len(results) - len(failed) - known} passed, {known} known, {len(failed)} failed")
    return 1 if failed or not results else 0


def main(argv: list[str] | None = None) -> int:
    plan = load_plan()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--browser", choices=ENGINES, action="append", help="this engine only (repeatable)")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--all", action="store_true", help="every spec in app/e2e/real/, and the coverage check")
    which.add_argument("--journey", choices=sorted(plan["journeys"]), action="append",
                       help="this journey's spec (repeatable; default: team-chat.real.ts)")
    parser.add_argument("--allow-known-findings", action="store_true",
                        help="a step marked with an open finding's id that fails is KNOWN, not a failure")
    parser.add_argument("--list", action="store_true",
                        help="run nothing: each mock-screen use case with its journey, spec and steps")
    parser.add_argument("--keep", action="store_true", help="keep each run's folder and logs")
    parser.add_argument("--write-report", action="store_true",
                        help=f"write the '{SECTION[3:]}' section of docs/design/team-chat/e2e-report.md")
    args = parser.parse_args(argv)
    if args.all:
        specs = all_specs()
    elif args.journey:
        specs = [ROOT / plan["journeys"][name]["spec"] for name in args.journey]
    else:
        specs = [ROOT / JOURNEY]
    if args.list:
        return listing(plan, specs, args.allow_known_findings)
    repo = tc.server_repo()
    if not (repo / "scripts" / "brindle_local_backend.py").exists():
        print(f"the server repository is not at {repo}: set BRINDLE_SERVER_REPO", file=sys.stderr)
        return 1
    results: list[tuple[str, str, str]] = []
    for engine in args.browser or ENGINES:
        for spec in specs:
            results += journey(engine, spec, args.keep, args.allow_known_findings, plan)
    if args.all:
        results += coverage_rows(plan, specs)
    touched = set(plan["journeys"]) if args.all else {
        j for spec in specs for title in spec_steps(spec) if (j := step_journey(spec, title, plan))}
    results += draft_rows(touched)
    if args.write_report:
        write_report(results)
    return report(results)


if __name__ == "__main__":
    raise SystemExit(main())
