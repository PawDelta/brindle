"""The inbox-supervisors journey's stand-ins: app/e2e/real/inbox-supervisors.real.ts's driver actions."""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

import team_chat_e2e as tc
import team_chat_scripted_owner as scripted
from team_chat_journeys import Driver


class StandIns(Driver):
    def actions(self) -> dict:
        self.agents: dict[str, dict] = {}                  # conv -> the outside agent granted it
        self.handles: dict[str, str] = {}                  # owner/member -> their chat handle
        return {"/room": self.room, "/post": self.post, "/agent": self.agent, "/a2a": self.a2a,
                "/request-act": self.request_act, "/ask-teammate": self.ask_teammate, "/pane": self.pane,
                "/allow": self.allow, "/migration": self.migration, "/started": self.started}

    def room(self, body: dict) -> dict:
        """A channel of the owner's, ``visibility`` (default private), with ``members`` (default the member;
        ``[]`` for none), made through the owner's daemon."""
        members = body.get("members", ["member"])
        made = self.owner.api("POST", "/chat/conversations", {
            "type": "channel", "name": body["name"], "visibility": body.get("visibility") or "private",
            "members": [{"kind": "person", "id": m} for m in members]})
        return {"conv": made["conv"], "handles": {who: self.handle(who) for who in ("owner", "member")}}

    def handle(self, who: str) -> str:
        d = self.owner if who == "owner" else self.member
        if who not in self.handles:
            self.handles[who] = tc.look(f"the {who}'s handle", lambda: (d.api("GET", "/chat").get("me") or {}).get("handle"))
        return self.handles[who]

    def post(self, body: dict) -> dict:
        """A message of ``who``'s in ``conv`` (``root`` for a reply), mentioning ``to`` (people's subs)."""
        send = {"text": body["text"], "idempotency_key": uuid.uuid4().hex,
                "mentions": [{"handle": self.handle(sub), "sub": sub} for sub in body.get("to") or []]}
        if body.get("root"):
            send["root"] = body["root"]
        got = self.server(body.get("who") or "owner", "POST", f"/conversations/{body['conv']}/messages", send)
        return {"seq": got.get("seq"), "root": got.get("root")}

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
        """``who``'s act on a request (``action``; ``text``, ``summary`` or ``reason`` as it takes)."""
        act = {"action": body["action"], "expect": body.get("expect") or "submitted",
               **{k: body[k] for k in ("text", "summary", "reason") if body.get(k)}}
        return self.server(body.get("who") or "member", "POST", f"/requests/{body['request']}/act", act)

    def ask_teammate(self, body: dict) -> dict:
        """The owner asks the member to take a plan (Ask a teammate, UC-48: the request the owner's daemon
        sends for it, server.md's CreateRequest with ``about.plan``): its id. The plan is one of the owner's
        in the Library, shared with the organization: the server refuses a request about a plan that the
        sender or the person asked can't open."""
        got = self.server("owner", "POST", f"/conversations/{body['conv']}/requests", {
            "to": {"sub": "member"}, "title": body["title"], "text": "", "about": {"plan": self.plan(body["title"])},
            "idempotency_key": uuid.uuid4().hex})
        return {"request": got["request"]["request"]}

    def plan(self, title: str) -> str:
        """A plan of the owner's in the Library, named ``title`` and shared with the organization so the
        member may open it (team_chat_e2e.py's Po.plan): its document id."""
        status, made = tc.http("POST", f"{self.seed['base']}/analysis-docs", self.seed["users"]["owner"]["access_token"], {
            "scope": {"kind": "user", "id": tc.sub_of(self.seed, "owner")}, "title": title,
            "source": {"kind": "task", "ref": f"is-{uuid.uuid4().hex[:8]}"},
            "files": [{"name": "plan.md", "md": f"# {title}\n\nWhat it changes."}],
            "design": {"lede": title, "sections": [{"id": "work", "title": "Work", "markdown": "What it changes."}]},
        }, {"X-Brindle-Device-Id": "team-chat-journey-owner"})
        if status != 200:
            raise tc.Failed(f"the owner's plan for the request: HTTP {status} {made}")
        self.owner.api("POST", f"/analysis-docs/{made['id']}/share", {"scope": f"org:{self.org}"})
        return made["id"]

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
            # A session answers before its terminal is up: there is no pane to read until it has a window.
            tc.look("the scripted session waiting for staging",
                    lambda: bool(self.owner.api("GET", f"/agents/{got['agent']}").get("window"))
                    and "Ready when staging is." in self.pane({"agent": got["agent"]})["text"])
            window = self.owner.api("GET", f"/agents/{got['agent']}")["window"]
            subprocess.run(["tmux", "-L", self.owner.tmux, "send-keys", "-t", window, "Staging is ready", "Enter"],
                           check=True, capture_output=True)
            self.migrating = {"conv": conv, "agent": got["agent"]}
        return self.migrating

    STARTED = ("import json, sys\n"
               "from brindle import permissions\n"
               "from brindle.db import DB\n"
               "from brindle.pro import session_log\n"
               "root = session_log.session_for_request(DB(), sys.argv[1], sys.argv[2], sys.argv[3])\n"
               "got = permissions.session_preset(root)\n"
               "print(json.dumps({'agent': root, 'preset': got and got[0]}))\n")

    def started(self, body: dict) -> dict:
        """The session the owner's machine started for ``request``, and the preset its permission store holds
        it to: ``{"agent", "preset"}``, each null when there is none. Only a session the owner accepted
        counts: the lookup names the owner's org and sub as their own daemon reports them."""
        chat = self.owner.api("GET", "/chat")
        org, sub = chat.get("org"), (chat.get("me") or {}).get("sub")
        if not org or not sub:
            raise tc.Failed("the owner's daemon doesn't name its org and signed-in person")
        return json.loads(self.in_owner(self.STARTED, org, sub, body["request"]))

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
        address the channel's link matches): it is fetched from its local stand-in and never pushed."""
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
