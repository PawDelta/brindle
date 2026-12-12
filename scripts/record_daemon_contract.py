#!/usr/bin/env python3
"""Record the real daemon's Team chat answers, as shapes, for the fake daemon's contract test.

The app's fast tests talk to a fake daemon (app/src/test/fakeDaemon.ts). This script starts the server
repository's local backend and two real brindle daemons as scripts/team_chat_e2e.py does (its ``Run``,
``Server`` and ``Daemon``), calls every Team chat route the app's client uses (the ``chat*`` methods of
app/src/api/client.ts, ROUTES below) and saves each answer's shape to tests/fixtures/fake_daemon_contract/
``<route>.json``: its HTTP status, and for a JSON answer the field names, their JSON types and which fields
are optional. No value is kept, so ids, times, paths and text never reach the fixtures; a key that is
itself an id (an object keyed by conversation, say) is written ``<id>``.

    uv run python scripts/record_daemon_contract.py           # record every route, rewrite the fixtures
    uv run python scripts/record_daemon_contract.py --keep    # the same, keeping the run's folder and logs

tests/test_fake_daemon_contract.py compares these with the fake's answers to the same routes
(tests/fixtures/fake_daemon_contract/fake.json, written by app/src/test/fakeDaemonContract.test.ts) using
``differences`` below; every difference must be an open finding in docs/design/team-chat/findings/fake-daemon.md.

A route whose real answer needs something a run can't make is called so that it answers what it can: the
session routes name a root agent this script adds to the owner's database (no model runs), and the outbox
routes name a message that is not waiting, so their answer is the refusal.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
import time
import urllib.parse
import uuid
from functools import reduce
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "fake_daemon_contract"

# Every Team chat route of app/src/api/client.ts: its client method, HTTP method and path (the daemon's, under
# /v1). The session message box (/agents/{id}/chat/...) is the session's, not Team chat's, and is left out.
ROUTES: dict[str, tuple[str, str]] = {
    "chatState": ("GET", "/chat"),
    "chatMessages": ("GET", "/chat/conversations/{conv}/messages"),
    "chatThread": ("GET", "/chat/conversations/{conv}/threads/{root}"),
    "chatPost": ("POST", "/chat/conversations/{conv}/messages"),
    "chatUpload": ("POST", "/chat/conversations/{conv}/files"),
    "chatFileBytes": ("GET", "/chat/files/{file}"),
    "chatAskTeammate": ("POST", "/chat/conversations/{conv}/ask-teammate"),
    "chatLibraryLinks": ("GET", "/chat/library/{doc}/links"),
    "chatOrder": ("GET", "/chat/conversations/{conv}/order"),
    "chatPutOrder": ("PUT", "/chat/conversations/{conv}/order"),
    "chatDecide": ("POST", "/chat/suggestions/{suggestion}/decide"),
    "chatProposals": ("GET", "/chat/proposals"),
    "chatRules": ("GET", "/chat/rules"),
    "chatPutRule": ("PUT", "/chat/rules/{name}"),
    "chatDeleteRule": ("DELETE", "/chat/rules/{name}"),
    "chatEdit": ("PATCH", "/chat/conversations/{conv}/messages/{seq}"),
    "chatDelete": ("DELETE", "/chat/conversations/{conv}/messages/{seq}"),
    "chatCreate": ("POST", "/chat/conversations"),
    "chatPatch": ("PATCH", "/chat/conversations/{conv}"),
    "chatMembers": ("GET", "/chat/conversations/{conv}/members"),
    "chatAddMembers": ("POST", "/chat/conversations/{conv}/members"),
    "chatRemoveMember": ("DELETE", "/chat/conversations/{conv}/members/{sub}"),
    "chatLinks": ("PUT", "/chat/conversations/{conv}/links"),
    "chatPeople": ("GET", "/chat/people"),
    "chatRepos": ("GET", "/chat/repos"),
    "chatSearch": ("GET", "/chat/search"),
    "chatDiscard": ("DELETE", "/chat/outbox/{client_id}"),
    "chatSendAgain": ("POST", "/chat/outbox/{client_id}/send"),
    "chatRead": ("PUT", "/chat/conversations/{conv}/read"),
    "chatPrefs": ("PUT", "/chat/conversations/{conv}/prefs"),
    "chatMe": ("PUT", "/chat/me"),
    "chatRequests": ("GET", "/chat/requests"),
    "chatRequest": ("GET", "/chat/requests/{request}"),
    "chatAct": ("POST", "/chat/requests/{request}/act"),
    "chatAgents": ("GET", "/chat/agents"),
    "chatCreateAgent": ("POST", "/chat/agents"),
    "chatPatchAgent": ("PATCH", "/chat/agents/{agent}"),
    "chatRevokeAgent": ("DELETE", "/chat/agents/{agent}"),
    "chatRotateAgent": ("POST", "/chat/agents/{agent}/rotate"),
    "chatWork": ("GET", "/chat/conversations/{conv}/work"),
    "chatSessionLog": ("GET", "/chat/sessions/{owner}/{device}/{session}/log"),
    "chatSessionTag": ("PATCH", "/chat/sessions/{root}/tag"),
    "chatSessionPrivate": ("PUT", "/chat/sessions/{root}/private"),
    "chatSessionTell": ("POST", "/chat/sessions/{root}/tell"),
    "chatSlack": ("GET", "/chat/slack"),
    "chatSlackConnect": ("POST", "/chat/slack/connect"),
    "chatSlackDisconnect": ("DELETE", "/chat/slack"),
    "chatSlackLink": ("PUT", "/chat/conversations/{conv}/slack"),
    "chatSlackUnlink": ("DELETE", "/chat/conversations/{conv}/slack"),
    "chatSlackLinkUser": ("POST", "/chat/slack/users/link"),
    "chatSlackUnlinkUser": ("DELETE", "/chat/slack/users/me"),
}


# -- shapes ---------------------------------------------------------------------------------------------------

# A key that is an id, not a field name: a hex or uuid string, or a prefixed id such as c_7f3a9e01 or wr_…
ID_KEY = re.compile(r"^(?:[0-9a-f]{12,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
                    r"|[a-z]{1,8}_[A-Za-z0-9]*\d[A-Za-z0-9]*)$")
# The kinds of a picker or member row: a list of them is shaped kind by kind (shape).
PRINCIPAL_KINDS = ("person", "team", "session")


def _type(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    raise TypeError(f"not a JSON value: {value!r}")


def shape(value) -> dict:
    """A JSON value's shape: ``{"types": [...]}``, with ``fields`` for an object (each field's own shape and
    whether it is ``optional``) and ``items`` for an array (its elements' shapes merged; None when empty)."""
    kind = _type(value)
    node: dict = {"types": [kind]}
    if kind == "object":
        node["fields"] = {}
        for key, sub in value.items():
            name = "<id>" if ID_KEY.match(key) else key
            got = dict(shape(sub), optional=False)
            seen = node["fields"].get(name)
            node["fields"][name] = dict(merge(seen, got), optional=False) if seen else got
    elif kind == "array":
        if value and all(isinstance(v, dict) and v.get("kind") in PRINCIPAL_KINDS for v in value):
            # A list of people, teams or sessions: each kind's own shape, so a team's null `member` and a person's
            # boolean are not one merged type.
            kinds: dict = {}
            for v in value:
                kinds[v["kind"]] = merge(kinds.get(v["kind"]), shape(v))
            node["items"] = {"types": ["object"], "kinds": kinds}
        else:
            node["items"] = reduce(merge, (shape(v) for v in value)) if value else None
    return node


def merge(a: dict | None, b: dict | None) -> dict | None:
    """Two shapes of one place as one: the types of either; a field of an object one of them lacks is optional."""
    if a is None or b is None:
        return a if b is None else b
    out: dict = {"types": sorted(set(a["types"]) | set(b["types"]))}
    if "optional" in a or "optional" in b:
        out["optional"] = bool(a.get("optional") or b.get("optional"))
    if "fields" in a or "fields" in b:
        fa, fb = a.get("fields"), b.get("fields")
        both = fa is not None and fb is not None
        fields = {}
        for name in sorted(set(fa or {}) | set(fb or {})):
            x, y = (fa or {}).get(name), (fb or {}).get(name)
            got = merge(x, y)
            if both and (x is None or y is None):
                got = dict(got, optional=True)
            fields[name] = got
        out["fields"] = fields
    if "kinds" in a or "kinds" in b:
        ka, kb = a.get("kinds") or {}, b.get("kinds") or {}
        out["kinds"] = {k: merge(ka.get(k), kb.get(k)) for k in sorted(set(ka) | set(kb))}
    if "items" in a or "items" in b:
        out["items"] = merge(a.get("items"), b.get("items"))
    return out


def answer_shape(status: int, body, content_type: str = "application/json") -> dict:
    """What a fixture keeps of one answer: its status, and the shape of a JSON body (``bytes`` otherwise)."""
    if "json" not in content_type:
        return {"status": status, "bytes": True}
    return {"status": status, "shape": shape(body)}


def merge_answers(a: dict | None, b: dict) -> dict:
    """Two answers of one route as one: kept apart when their statuses differ (the first stays)."""
    if a is None:
        return b
    if a["status"] != b["status"] or a.get("bytes") or b.get("bytes"):
        return a
    return {"status": a["status"], "shape": merge(a["shape"], b["shape"])}


def _where(path: str) -> str:
    return path or "(the answer)"


def _compare(path: str, real: dict, fake: dict, out: list[str]) -> None:
    extra = set(fake["types"]) - set(real["types"])
    if extra:
        out.append(f"type of {_where(path)}: real {'|'.join(real['types'])}, fake {'|'.join(fake['types'])}")
    rf, ff = real.get("fields"), fake.get("fields")
    if rf is not None and ff is not None:
        for name in sorted(set(rf) | set(ff)):
            where = f"{path}.{name}" if path else name
            if name not in ff:
                out.append(f"missing in fake: {where}")
            elif name not in rf:
                out.append(f"only in fake: {where}")
            else:
                if ff[name].get("optional") and not rf[name].get("optional"):
                    out.append(f"optional in fake: {where}")
                _compare(where, rf[name], ff[name], out)
    ri, fi = real.get("items"), fake.get("items")
    if ri is not None and fi is not None and ("kinds" in ri or "kinds" in fi):
        rk, fk = ri.get("kinds") or {}, fi.get("kinds") or {}
        for kind in sorted(set(rk) | set(fk)):
            where = f"{path}[{kind}]"
            if kind not in fk:
                out.append(f"missing in fake: {where}")
            elif kind not in rk:
                out.append(f"only in fake: {where}")
            else:
                _compare(where, rk[kind], fk[kind], out)
    elif ri is not None and fi is not None:
        _compare(f"{path}[]", ri, fi, out)


def differences(real: dict, fake: dict) -> list[str]:
    """How the fake's answer of a route differs from the real one (both as ``answer_shape`` gives them):
    another status; or a field the fake lacks, adds, or leaves out where the real one always sends it; or a type
    the fake sends there that the real one never does. Empty arrays and a type the fake never sends are not
    differences: those are what each recording happened to hold."""
    if real["status"] != fake["status"]:
        return [f"status: real {real['status']}, fake {fake['status']}"]
    if real.get("bytes") or fake.get("bytes"):
        return [] if real.get("bytes") and fake.get("bytes") else ["body: real and fake differ in kind (bytes or JSON)"]
    out: list[str] = []
    _compare("", real["shape"], fake["shape"], out)
    return out


# -- the recording --------------------------------------------------------------------------------------------

ADD_SESSION = (
    "import sys\n"
    "from brindle.db import DB, Agent, Workspace\n"
    "db = DB()\n"
    "ws = Workspace('contract-ws', sys.argv[1], 'work', 'main', 'main', None, sys.argv[1], None, '', 0)\n"
    "db.add_workspace(ws)\n"
    "db.add_agent(Agent(sys.argv[2], ws.id, 'supervisor', 'native', None, 'interactive', 'idle', '', None, 0))\n")


class Recorder:
    """One run's calls to the daemons' chat routes, each answer kept as its route's shape."""

    def __init__(self, run) -> None:
        import team_chat_e2e as e2e

        self.e2e, self.run, self.seed = e2e, run, run.server.seed
        self.owner, self.member = run.daemons["owner"], run.daemons["member"]
        self.org, self.general = self.seed["chat"]["org"], self.seed["chat"]["conv"]
        self.answers: dict[str, dict] = {}

    def call(self, d, route: str, path: str, body: dict | None = None, query: dict | None = None,
             expect: tuple[int, ...] = (200, 202)) -> dict:
        """``d``'s daemon's answer at ``path`` (``ROUTES[route]``'s method), kept as ``route``'s shape."""
        method = ROUTES[route][0]
        url = f"http://{self.e2e.LOCAL}:{d.port}/v1{path}"
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        if route == "chatFileBytes":
            status, raw, headers = self.e2e._raw(method, url, d.token)
            kept = answer_shape(status, None, headers.get("content-type", headers.get("Content-Type", "")))
            got: dict = {}
        else:
            # DELETE carries an empty object, as the app's client sends it.
            status, got = self.e2e.http(method, url, d.token, {} if body is None and method != "GET" else body)
            kept = answer_shape(status, got)
        if status not in expect:
            raise self.e2e.Failed(f"{route}: {method} {path}: HTTP {status} {got}")
        self.answers[route] = merge_answers(self.answers.get(route), kept)
        return got

    def server(self, user: str, method: str, path: str, body: dict | None = None) -> dict:
        status, got = self.e2e.http(method, f"{self.seed['base']}/orgs/{self.org}/chat{path}",
                                    self.seed["users"][user]["access_token"], body,
                                    {"X-Brindle-Device-Id": f"team-chat-e2e-{user}"})
        if status != 200:
            raise self.e2e.Failed(f"the server's {method} {path} for {user}: HTTP {status} {got}")
        return got

    def look(self, what: str, check, server: bool = False):
        return self.e2e.look(what, check, step=self.e2e.SERVER_STEP if server else self.e2e.STEP)

    def checkout(self, name: str, address: str) -> Path:
        path = self.run.work / f"contract-{name}"
        path.mkdir()
        for args in (["init", "-q"], ["remote", "add", "origin", f"https://{address}.git"]):
            subprocess.run(["git", *args], cwd=str(path), check=True, capture_output=True)
        return path

    def cached(self, d, conv: str, text: str, root: int | None = None):
        path = f"/chat/conversations/{conv}/threads/{root}" if root else f"/chat/conversations/{conv}/messages"
        page = d.api("GET", path)
        return next((m for m in page.get("messages") or [] if m.get("text") == text), None)

    def send(self, d, conv: str, text: str, **extra) -> dict:
        """A message from ``d`` into ``conv``, once ``d``'s cache has it back from the server."""
        self.call(d, "chatPost", f"/chat/conversations/{conv}/messages",
                  {"text": text, "client_id": uuid.uuid4().hex, **extra})
        root = extra.get("root")
        return self.look(f"{d.name}'s message to come back", lambda: self.cached(d, conv, text, root))

    # -- the steps, in an order where each has what it needs --------------------------------------------------

    def conversations(self) -> None:
        for d in (self.owner, self.member):
            self.e2e.wait_link_settled(d, "connect, subscribe and catch up")
        me = self.look("the member's profile", lambda: (self.member.api("GET", "/chat").get("me") or {}).get("handle"))
        self.handle = me
        self.member_sub = self.member.api("GET", "/chat")["me"]["sub"]
        self.call(self.owner, "chatMe", "/chat/me", {"notify": "all", "pause_until": None})
        made = self.call(self.owner, "chatCreate", "/chat/conversations",
                         {"type": "channel", "name": f"contract-{uuid.uuid4().hex[:6]}", "visibility": "open", "members": []})
        self.conv = made["conv"]
        self.call(self.owner, "chatPatch", f"/chat/conversations/{self.conv}",
                  {"topic": "the contract run", "if_version": made.get("version")})
        repo = self.checkout("search", "github.com/acme/search")
        self.repo = repo
        self.call(self.owner, "chatLinks", f"/chat/conversations/{self.conv}/links", {"repos": [str(repo)]})
        self.call(self.owner, "chatMembers", f"/chat/conversations/{self.conv}/members")
        self.call(self.owner, "chatAddMembers", f"/chat/conversations/{self.conv}/members",
                  {"add": [{"kind": "person", "id": self.member_sub}]})
        self.e2e.look("the member's device to have the new channel",
                      lambda: any(c["conv"] == self.conv for c in self.member.api("GET", "/chat").get("conversations") or []),
                      step=self.e2e.SERVER_STEP)
        # A direct conversation as well: the state's rows hold both kinds.
        self.call(self.owner, "chatCreate", "/chat/conversations",
                  {"type": "dm", "members": [{"kind": "person", "id": self.member_sub}]})
        self.team()

    def team(self) -> None:
        """A team in the org with the member in it, so the picker answers a team row (F-fake-daemon-14)."""
        made = self.org_call("owner", "POST", f"/orgs/{self.org}/teams", {"name": f"contract-team-{uuid.uuid4().hex[:6]}"})
        if not made.get("id"):
            raise self.e2e.Failed(f"the org's team answer has no id: {made}")
        team_id = made["id"]
        self.org_call("owner", "PUT", f"/orgs/{self.org}/members/{self.member_sub}/team", {"team": team_id})

    def org_call(self, user: str, method: str, path: str, body: dict) -> dict:
        """``user``'s call to the org's own route (not under its chat), as the e2e run makes it."""
        status, got = self.e2e.http(method, f"{self.seed['base']}{path}", self.seed["users"][user]["access_token"], body,
                                    {"X-Brindle-Device-Id": f"team-chat-e2e-{user}"})
        if status != 200:
            raise self.e2e.Failed(f"the org's {method} {path} for {user}: HTTP {status} {got}")
        return got

    def messages(self) -> None:
        member = {"handle": self.handle, "sub": self.member_sub}
        first = self.send(self.owner, self.conv, f"contract: @{self.handle} the first message", mentions=[member])
        self.first = first["seq"]
        reply = self.send(self.member, self.conv, "contract: a reply", root=self.first)
        self.reply = reply
        self.send(self.owner, self.conv, "contract: a reply of the owner's", root=self.first)
        # A mention of someone outside the conversation comes back with a notice.
        side = self.owner.api("POST", "/chat/conversations", {"type": "channel", "name": f"side-{uuid.uuid4().hex[:6]}",
                                                               "visibility": "open"})
        self.side = side["conv"]
        self.send(self.owner, self.side, f"contract: @{self.handle} come and see", mentions=[member])
        self.look("the notice on the owner's message", lambda: next(
            (m for m in self.owner.api("GET", f"/chat/conversations/{self.side}/messages").get("messages") or []
             if m.get("notices")), None))
        self.call(self.owner, "chatMessages", f"/chat/conversations/{self.side}/messages")
        self.look("the reply's count on the root", lambda: (self.cached(self.owner, self.conv, first["text"]) or {}).get("replies"))
        self.call(self.owner, "chatMessages", f"/chat/conversations/{self.conv}/messages")
        self.call(self.member, "chatMessages", f"/chat/conversations/{self.conv}/messages", query={"limit": 2})
        self.call(self.owner, "chatThread", f"/chat/conversations/{self.conv}/threads/{self.first}")
        self.call(self.owner, "chatSearch", "/chat/search", query={"q": "contract"})
        self.call(self.owner, "chatPeople", "/chat/people", query={"q": "", "conv": self.conv})
        self.call(self.owner, "chatRepos", "/chat/repos")
        self.call(self.member, "chatRead", f"/chat/conversations/{self.conv}/read", {"seq": self.first})
        self.call(self.member, "chatPrefs", f"/chat/conversations/{self.conv}/prefs", {"muted": True})
        self.call(self.member, "chatPrefs", f"/chat/conversations/{self.conv}/prefs",
                  {"muted": False, "follow": {"root": self.first, "on": True}})
        # The edit and the delete are in the side channel: a deleted message's cached row makes the proposals
        # route of its channel fail (F-fake-daemon-1), and the proposals are read in self.conv.
        edited = self.send(self.owner, self.side, "contract: to edit")
        self.call(self.owner, "chatEdit", f"/chat/conversations/{self.side}/messages/{edited['seq']}",
                  {"text": "contract: edited"})
        self.look("the edit to come back", lambda: (self.cached(self.owner, self.side, "contract: edited") or {}).get("edited_at"))
        self.call(self.owner, "chatDelete", f"/chat/conversations/{self.side}/messages/{edited['seq']}")
        self.look("the delete to come back", lambda: next(
            (m for m in self.owner.api("GET", f"/chat/conversations/{self.side}/messages").get("messages") or []
             if m["seq"] == edited["seq"] and m.get("deleted")), None))
        self.call(self.owner, "chatMessages", f"/chat/conversations/{self.side}/messages")
        # The outbox routes name a message that is not waiting: their answer is the refusal.
        missing = uuid.uuid4().hex
        self.call(self.owner, "chatDiscard", f"/chat/outbox/{missing}", expect=(404,))
        self.call(self.owner, "chatSendAgain", f"/chat/outbox/{missing}/send", expect=(404,))

    def files_and_library(self) -> None:
        topic = f"contract cache {uuid.uuid4().hex[:8]}"
        self.owner.api("POST", "/decisions", {"repo": str(self.repo), "topic": topic, "decision": "Use Redis",
                                              "rationale": "it is deployed"})
        doc = self.look("the decision to reach the Library", lambda: next(
            (x for x in self.member.api("GET", "/analysis-docs").get("docs") or [] if topic in str(x.get("title") or "")),
            None), server=True)
        self.doc = doc["doc_id"]
        staged = self.call(self.member, "chatUpload", f"/chat/conversations/{self.conv}/files",
                           {"name": "notes.txt", "data_base64": base64.b64encode(b"contract notes\n").decode()})
        message = self.send(self.member, self.conv, "contract: with a file", files=[staged["file"]], library=self.doc)
        on_owner = self.look("the file to reach the owner", lambda: (lambda m: m if m and m.get("files") and m.get("library")
                                                                    else None)(self.cached(self.owner, self.conv, message["text"])))
        self.call(self.owner, "chatFileBytes", f"/chat/files/{on_owner['files'][0]['file']}")
        self.call(self.owner, "chatMessages", f"/chat/conversations/{self.conv}/messages")
        self.call(self.member, "chatLibraryLinks", f"/chat/library/{self.doc}/links")

    def board_and_rules(self) -> None:
        before = self.call(self.member, "chatOrder", f"/chat/conversations/{self.conv}/order")
        ids = [f"contract-{uuid.uuid4().hex[:6]}" for _ in range(2)]
        self.call(self.owner, "chatPutOrder", f"/chat/conversations/{self.conv}/order",
                  {"columns": {"drafting": [ids[0]], "in_review": [], "approved": [ids[1]]}, "version": before.get("version") or 0})
        self.call(self.member, "chatOrder", f"/chat/conversations/{self.conv}/order")
        name = f"contract-rule-{uuid.uuid4().hex[:6]}"
        self.call(self.owner, "chatPutRule", f"/chat/rules/{name}",
                  {"text": "Validate every outbound request.", "scope": {"kind": "org"}})
        self.call(self.owner, "chatPutRule", f"/chat/rules/{name}-repos",
                  {"text": "Pin every dependency.", "scope": {"kind": "repos", "repos": ["github.com/acme/search"]}})
        self.call(self.owner, "chatRules", "/chat/rules")
        self.call(self.owner, "chatDeleteRule", f"/chat/rules/{name}-repos")

    def agents_and_requests(self) -> None:
        got = self.server("owner", "GET", "/settings")
        got = self.server("owner", "PUT", "/settings", {"outside_agents": True, "if_version": got["version"]})
        self.server("owner", "PUT", "/settings", {"agent_work_requests": True, "if_version": got["version"]})
        grants = {"channels": [self.conv], "chat": True, "work_requests": True, "library": "propose",
                  "rules": "propose", "learnings": "none"}
        made = self.call(self.owner, "chatCreateAgent", "/chat/agents", {"name": "contract-bot", "grants": grants})
        agent, token = made["agent"], made["token"]
        self.call(self.owner, "chatAgents", "/chat/agents")
        self.call(self.owner, "chatPatchAgent", f"/chat/agents/{agent}",
                  {"grants": grants, "callback_url": None, "if_version": made.get("version") or 1})
        token = self.call(self.owner, "chatRotateAgent", f"/chat/agents/{agent}/rotate").get("token") or token
        self.call(self.owner, "chatAgents", "/chat/agents")

        def tool(name: str, body: dict) -> dict:
            status, got = self.e2e.http("POST", f"{self.seed['base']}/chat/agent/{name}", token, body)
            if status != 200:
                raise self.e2e.Failed(f"the agent's {name}: HTTP {status} {got}")
            return got

        asked = tool("send_work_request", {"to": self.handle, "channel": self.conv, "title": "Add a changelog entry",
                                           "text": "Please add an entry for 0.7.", "idempotency_key": uuid.uuid4().hex})
        request = asked["request"]["id"].removeprefix("request:")
        self.look("the member's daemon to list the request", lambda: next(
            (r for r in self.member.api("GET", "/chat/requests?role=assignee")["requests"] if r["request"] == request), None),
            server=True)
        self.call(self.member, "chatRequests", "/chat/requests", query={"role": "assignee"})
        self.call(self.member, "chatRequest", f"/chat/requests/{request}")
        self.call(self.member, "chatAct", f"/chat/requests/{request}/act",
                  {"action": "reject", "expect": "submitted", "reason": "Not this sprint"})
        self.call(self.member, "chatRequest", f"/chat/requests/{request}")
        # The owner's request to take a plan, from a chat message (UC-48).
        self.call(self.owner, "chatAskTeammate", f"/chat/conversations/{self.conv}/ask-teammate",
                  {"to": self.member_sub, "doc": self.doc, "title": "Take the cache plan", "client_id": uuid.uuid4().hex})
        self.look("the owner's request to reach the member", lambda: next(
            (r for r in self.member.api("GET", "/chat/requests?role=assignee")["requests"] if r.get("title") == "Take the cache plan"),
            None), server=True)
        self.call(self.member, "chatRequests", "/chat/requests", query={"role": "assignee"})
        self.call(self.owner, "chatRequests", "/chat/requests", query={"role": "sender"})
        # A Library proposal on the board, and a rule proposal decided from its card.
        tool("propose", {"area": "library", "idempotency_key": uuid.uuid4().hex,
                         "body": {"what": "backlog_item", "title": "Nightly fuzzing", "text": "Fuzz the parser.", "channel": self.conv}})
        self.look("the proposal on the member's board", lambda: self.member.api("GET", f"/chat/proposals?conv={self.conv}")
                  .get("proposals"), server=True)
        self.call(self.member, "chatProposals", "/chat/proposals", query={"conv": self.conv})
        ruled = tool("propose", {"area": "rules", "idempotency_key": uuid.uuid4().hex,
                                 "body": {"scope": "org", "text": "Pin every parser dependency.", "why": "the build broke"}})
        proposal = ruled["proposal"]["id"].removeprefix("request:")
        self.look("the rule proposal's card", lambda: next(
            (m for m in self.member.api("GET", f"/chat/conversations/{self.conv}/messages").get("messages") or []
             if (m.get("rule") or {}).get("proposal") == proposal), None), server=True)
        self.call(self.member, "chatMessages", f"/chat/conversations/{self.conv}/messages")
        self.call(self.member, "chatDecide", f"/chat/suggestions/{proposal}/decide", {"action": "add", "conv": self.conv})
        self.call(self.owner, "chatRevokeAgent", f"/chat/agents/{agent}")

    def work_and_sessions(self) -> None:
        settings = self.server("owner", "GET", "/settings")
        if not (settings.get("settings") or {}).get("transcripts"):
            self.server("owner", "PUT", "/settings", {"transcripts": True, "if_version": settings.get("version", 0)})
        session = f"contract-{uuid.uuid4().hex[:10]}"
        self.server("owner", "PUT", f"/sessions/{session}",
                    {"repo": "github.com/acme/search", "branch": "feat/cache", "tag": "cache", "goal": "Cache the search index",
                     "state": "working", "conv": self.conv, "event": "start"})
        events = [{"v": 1, "masked": 1, "seq": 1, "ts": time.time(), "type": "turn_start", "content": "Cache it"},
                  {"v": 1, "masked": 1, "seq": 2, "ts": time.time(), "type": "assistant", "content": "Warming.",
                   "stop_reason": "end_turn"}]
        self.server("owner", "POST", f"/sessions/{session}/log",
                    {"first": 1, "events": events, "idempotency_key": uuid.uuid4().hex})

        def ours():
            got = self.member.api("GET", f"/chat/conversations/{self.conv}/work")
            return next((s for p in got.get("people") or [] for s in p.get("sessions") or [] if s.get("session") == session), None)

        row = self.look("the owner's session in the member's Active work", ours, server=True)
        self.call(self.member, "chatWork", f"/chat/conversations/{self.conv}/work")
        path = "/".join(urllib.parse.quote(p, safe="") for p in (row["sub"], row["device"], session))
        self.call(self.member, "chatSessionLog", f"/chat/sessions/{path}/log", query={"via": self.conv})
        self.server("owner", "PUT", f"/sessions/{session}",
                    {"repo": "github.com/acme/search", "branch": "feat/cache", "tag": "cache", "goal": "Cache the search index",
                     "state": "finished", "conv": self.conv, "event": "finish"})
        self.look("the finished session in Active work", lambda: self.member.api(
            "GET", f"/chat/conversations/{self.conv}/work").get("finished"), server=True)
        self.call(self.member, "chatWork", f"/chat/conversations/{self.conv}/work")
        # The person's own session on this machine: a root agent in the owner's database (no model runs).
        root = f"contract{uuid.uuid4().hex[:8]}"
        subprocess.run([sys.executable, "-c", ADD_SESSION, str(self.repo), root], env=self.owner.env(),
                       check=True, capture_output=True, cwd=str(self.owner.home))
        self.call(self.owner, "chatSessionTag", f"/chat/sessions/{root}/tag", {"tag": "contract"})
        self.call(self.owner, "chatSessionPrivate", f"/chat/sessions/{root}/private", {"private": True})
        self.call(self.owner, "chatSessionTell", f"/chat/sessions/{root}/tell", {"conv": self.conv, "seq": self.first})

    def slack(self) -> None:
        fake = self.seed.get("slack") if isinstance(self.seed.get("slack"), dict) else None
        if fake is None:
            raise self.e2e.Failed("the local backend's seed has no fake Slack workspace (seed['slack'])")

        def finish(url: str, callback: str, code: str) -> None:
            state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("state", [""])[0]
            status, got = self.e2e.http("GET", f"{self.seed['base']}{callback}?"
                                        + urllib.parse.urlencode({"code": code, "state": state}), "")
            if status != 200:
                raise self.e2e.Failed(f"the server's {callback}: HTTP {status} {got}")

        self.call(self.owner, "chatSlack", "/chat/slack")
        started = self.call(self.owner, "chatSlackConnect", "/chat/slack/connect")
        finish(started["url"], "/chat/slack/oauth/callback", "e2e-install")
        self.call(self.owner, "chatSlack", "/chat/slack")
        self.call(self.owner, "chatSlackLink", f"/chat/conversations/{self.conv}/slack", {"slack_channel": "C0CONTRACT"})
        self.call(self.owner, "chatState", "/chat")
        started = self.call(self.member, "chatSlackLinkUser", "/chat/slack/users/link")
        finish(started["url"], "/chat/slack/users/callback", fake["user_code"])
        self.call(self.member, "chatSlack", "/chat/slack")
        self.call(self.member, "chatSlackUnlinkUser", "/chat/slack/users/me")
        self.call(self.owner, "chatSlackUnlink", f"/chat/conversations/{self.conv}/slack")
        self.call(self.owner, "chatSlackDisconnect", "/chat/slack")

    def leave(self) -> None:
        self.call(self.member, "chatState", "/chat")
        self.call(self.owner, "chatRemoveMember", f"/chat/conversations/{self.conv}/members/{self.member_sub}")

    def record(self) -> dict[str, dict]:
        for step in (self.conversations, self.messages, self.files_and_library, self.board_and_rules,
                     self.agents_and_requests, self.work_and_sessions, self.slack, self.leave):
            step()
        missing = sorted(set(ROUTES) - set(self.answers))
        if missing:
            raise self.e2e.Failed(f"no answer recorded for {missing}")
        return self.answers


def write(answers: dict[str, dict]) -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    for route, kept in sorted(answers.items()):
        method, path = ROUTES[route]
        got = {"route": route, "method": method, "path": path, **kept}
        (FIXTURES / f"{route}.json").write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keep", action="store_true", help="keep the run's folder, with the server and daemon logs")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(ROOT / "scripts"))
    import team_chat_e2e as e2e

    with e2e.Run(keep=args.keep, per_caller=True) as run:
        answers = Recorder(run).record()
    write(answers)
    print(f"recorded {len(answers)} routes in {FIXTURES.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
