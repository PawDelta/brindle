"""The library-rules journey's stand-ins: app/e2e/real/library-rules.real.ts asks for what none of its
screens does, at /library-rules/<action>:

- channel: the run's channel ``name`` (the owner's, the member in it), linked to the default address; made
  once, and the same for a failure's new worker, so a rerun of the spec's beforeAll adds no calls.
- link: a checkout of the owner's, origin https://<address>.git, linked to the channel ``conv`` (once).
- local-session: a supervisor session on the owner's machine in that checkout: its root agent in the
  owner's brindle database (a provider that runs no process). The owner's own daemon offers it to the
  channel, or not, as it decides (session_log.Uploader); nothing is sent for it here. ``private`` makes it
  private before the daemon first sees it.
- session-end: its root agent done, as when the person stops it.
- plan: a plan that session proposed, shared with the organization and taken to ``stage``: drafting,
  review (the member a required reviewer of version 1), approved (the author's sign-off of its revision)
  or building (approved, its build claimed by the owner on the server), read so by the member's daemon
  (``access``: the organization's role on it, edit for Take it, which the owner's app then syncs, as
  opening the plan does, so it may change hands, and the owner releases, as a plan with an owner can't
  be taken, unless ``owned`` keeps it the owner's to offer; the Library's default is comment);
  ``in_channel``: the owner links it in a message of the channel, so the channel lists it for the member;
  unshare: the owner stops sharing it, so the member may no longer read it.
- findings: the owner's machine uploads one review finding seen on three branches of the linked
  repository, as learned_rules.refresh does, and the member's machine the same finding on a branch of
  theirs: seen by two people on three branches, the server saves its rule suggestion for the Library's
  Team rules (nothing is posted in the channel).
- agent, propose: an outside agent the owner registers for the channel that may propose to the Library
  and the rules, and its proposal.
"""

from __future__ import annotations

import json
import threading
import time
import uuid

import team_chat_e2e as tc
from team_chat_journeys import Driver, checkout


PARTS = [
    {"id": "schema", "title": "Add the index schema"},
    {"id": "reader", "title": "Read from the new index", "after": ["schema"]},
    {"id": "docs", "title": "Document the migration"},
]


class StandIns(Driver):
    LIBRARY_RULES_SEED = r'''
import json, subprocess, sys, time
from brindle import plans, visual_offers
from brindle.db import DB, Agent, Workspace
from brindle.pro import session_log

args = json.loads(sys.argv[1])
db = DB()
root = args["root"]
# A worktree of its own on its branch: the daemon reads a workspace's branch from git. The checkout is a
# fresh `git init`, so it gets a first (empty) commit to branch from.
git = ["git", "-C", args["repo"], "-c", "user.name=journey", "-c", "user.email=journey@example.invalid"]
if subprocess.run([*git, "rev-parse", "-q", "--verify", "HEAD"], capture_output=True).returncode != 0:
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "start"], check=True, capture_output=True)
path = args["repo"] + "-" + root
subprocess.run([*git, "worktree", "add", "-q", "-b", args["branch"], path], check=True, capture_output=True)
ws = Workspace("ws_" + root, args["repo"], root, "worktree", args["branch"], "main", path, None,
               "brindle-ws_" + root, time.time())
db.add_workspace(ws)
if args.get("private"):
    session_log.set_private(db, root, True)
db.add_agent(Agent(root, ws.id, "supervisor", "subagent", None, "interactive", "idle", "", None, time.time(),
                   headless=1, task=args.get("goal") or None))
out = {"root": root}
if args.get("plan"):
    boss = db.get_agent(root)
    visual_offers.person_spoke(db, boss, "Make a planning doc for this.")
    out["plan"] = plans.propose(db, boss, "# " + args["plan"] + "\n\nWhy we do it.",
                                split=args.get("split"),
                                sections=[{"title": "Overview", "markdown": "What it changes."}])["id"]
print(json.dumps(out))
'''
    LIBRARY_RULES_END = "import sys\nfrom brindle.db import DB\nDB().set_status(sys.argv[1], 'done')\n"
    COMPLETE_PART = r'''
import sys
from pathlib import Path
from brindle import git, plan_completion, plans
from brindle.db import DB

doc, part = sys.argv[1:]
db = DB()
row = db.conn.execute("SELECT plan_id FROM plan_shares WHERE doc_id=?", (doc,)).fetchone()
plan = plans.get(db, row["plan_id"])
root = db.get_agent(plan["root_id"])
ws = db.get_workspace(root.workspace_id)
card = next(card for card in plan["split"] if card["id"] == part)
previous = plans.direct_completion_records(db, plan).get(part)
if previous is None:
    path = Path(ws.path) / (part + ".txt")
    path.write_text(card["title"] + "\n", encoding="utf-8")
    git.run(["add", path.name], ws.path)
    git.run(["-c", "user.name=Journey", "-c", "user.email=journey@example.invalid", "-c", "commit.gpgSign=false",
             "commit", "-qm", card["title"]], ws.path)
    version = db.latest_plan_version(plan["id"])["version"]
    plan_completion.complete_plan_card(db, root, plan["id"], part, version, card["title"])
print(plan["id"])
'''

    def actions(self) -> dict:
        actions = {f"/library-rules/{name}": action for name, action in (
            ("channel", self.lr_channel), ("link", self.lr_link), ("local-session", self.lr_local_session),
            ("session-end", self.lr_session_end),
            ("plan", self.lr_plan), ("unshare", self.lr_unshare), ("findings", self.lr_findings),
            ("agent", self.lr_agent), ("propose", self.lr_propose), ("rules", self.lr_rules),
            ("rules-at-once", self.lr_rules_at_once))}
        return {**actions, "/plan-parts/plan": self.parts_plan, "/plan-parts/complete": self.parts_complete}

    @staticmethod
    def _lr_daemon(d: tc.Daemon, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        return tc.http(method, f"http://{tc.LOCAL}:{d.port}/v1{path}", d.token, body)

    def _lr_doc(self, d: tc.Daemon, plan: str) -> dict | None:
        return next((x for x in d.api("GET", "/analysis-docs").get("docs") or []
                     if (x.get("source") or {}).get("ref") == plan), None)

    def lr_channel(self, body: dict) -> dict:
        made = self.__dict__.get("lr_made")
        if made is None:
            conv = self.channel(body)["conv"]
            self.lr_link({"conv": conv})
            made = self.__dict__["lr_made"] = {"channel": body["name"], "conv": conv}
        return made

    def lr_link(self, body: dict) -> dict:
        address = body.get("address") or "github.com/acme/search"
        root = checkout(self.run.work, f"journey-{address.replace('/', '-')}", address)
        # A channel is linked once: each later ask (a session, a plan) reuses it, to keep the owner's calls
        # under the server's limit.
        done = self.__dict__.setdefault("lr_linked", set())
        if (body["conv"], address) in done:
            return {"address": address, "repo": str(root)}
        linked = self.owner.api("PUT", f"/chat/conversations/{body['conv']}/links", {"repos": [str(root)]})
        if address not in json.dumps(linked.get("links")):
            raise tc.Failed(f"the channel does not link {address}: {linked.get('links')}")
        done.add((body["conv"], address))
        return {"address": address, "repo": str(root)}

    def lr_local_session(self, body: dict, *, linked: dict | None = None, split: list[dict] | None = None) -> dict:
        linked = linked or self.lr_link(body)
        got = json.loads(self.in_owner(self.LIBRARY_RULES_SEED, json.dumps({
            "root": f"journey_{uuid.uuid4().hex[:10]}", "repo": linked["repo"],
            "branch": body.get("branch") or f"feat/cache-{uuid.uuid4().hex[:6]}", "goal": body.get("goal"),
            "private": bool(body.get("private")), "plan": body.get("plan"), "split": split})))
        return {**got, "address": linked["address"]}

    def lr_session_end(self, body: dict) -> dict:
        self.in_owner(self.LIBRARY_RULES_END, body["root"])
        return {"root": body["root"]}

    def lr_plan(self, body: dict, *, linked: dict | None = None, split: list[dict] | None = None) -> dict:
        stage = body.get("stage") or "approved"
        title = f"{body.get('title') or 'Retire the v1 reader'} {uuid.uuid4().hex[:4]}"
        made = self.lr_local_session({**body, "plan": title, "branch": body.get("branch") or f"plan/{uuid.uuid4().hex[:6]}"},
                                     linked=linked, split=split)
        plan, owner, member = made["plan"], self.owner, self.member
        share = {"scope": {"kind": "org", "id": self.org}, **({"access": body["access"]} if body.get("access") else {})}
        status, got = self._lr_daemon(owner, "POST", f"/plans/{plan}/share", share)
        if status != 200:
            raise tc.Failed(f"sharing the plan: HTTP {status} {got}")
        # The share answers with the plan's link, doc included: listing the owner's Library to find it would
        # cost the server's limit a call for each scope, every look.
        doc = (got or {}).get("doc_id") or tc.look("the shared plan to be in the owner's Library",
                                                   lambda: self._lr_doc(owner, plan), step=tc.SERVER_STEP)["doc_id"]
        steps = {"review": [("PUT", f"/plans/{plan}/reviewers/member", {"required": True}),
                            ("POST", f"/plans/{plan}/versions/ask", {"rev": 1})],
                 "approved": [*([("POST", f"/plans/{plan}/versions/ask", {"rev": 1})] if split else []),
                              ("POST", f"/plans/{plan}/sign-off", {"rev": 1}),
                              *([("POST", f"/plans/{plan}/versions/1/approve", {})] if split else [])],
                 "building": [("POST", f"/plans/{plan}/sign-off", {"rev": 1})]}.get(stage, [])
        for method, path, ask in steps:
            status, got = self._lr_daemon(owner, method, path, ask)
            if status != 200:
                raise tc.Failed(f"{method} {path}: HTTP {status} {got}")
        if stage == "building":
            def claimed() -> dict | None:
                status, got = tc.http("POST", f"{self.seed['base']}/analysis-docs/{doc}/design/ownership/build",
                                      self.seed["users"]["owner"]["access_token"], {"rev": 1},
                                      {"X-Brindle-Device-Id": "team-chat-journey-owner"})
                return got if status == 200 else None
            tc.look("the owner's build claim on the server", claimed, step=tc.SERVER_STEP)
        if body.get("access") == "edit" and stage == "approved":
            # The owner's app syncs the approved plan (as opening it does), so it may change hands (UC-50).
            status, got = self._lr_daemon(owner, "POST", f"/plans/{plan}/sync", {})
            if status != 200:
                raise tc.Failed(f"syncing the plan: HTTP {status} {got}")
            if split is None and not body.get("owned"):
                # UC-50 takes the whole plan after its author releases it.
                status, got = self._lr_daemon(owner, "POST", f"/library/designs/{doc}/ownership/release",
                                              {"note": "free for whoever has room", "expected_owner": "owner"})
                if status != 200:
                    raise tc.Failed(f"releasing the plan: HTTP {status} {got}")

        def read() -> dict | None:
            status, got = self._lr_daemon(member, "GET", f"/analysis-docs/{doc}")
            design = (got or {}).get("design") or {}
            if status != 200:
                return None
            if stage == "review" and not (design.get("reviewers") or design.get("pending_reviewers")):
                return None
            if stage in ("approved", "building") and not any(s.get("rev") == design.get("rev")
                                                               for s in design.get("sign_offs") or []):
                return None
            if stage == "building" and not (design.get("ownership") or {}).get("build"):
                return None
            mine = design.get("ownership") or {}
            if body.get("access") == "edit" and stage == "approved" and split is None and (
                    mine.get("awaiting_owner_sync") or (not body.get("owned") and (
                        mine.get("owner") or not (mine.get("can") or {}).get("take")))):
                return None
            return got

        tc.look(f"the member's daemon to read the plan at {stage}", read, step=tc.SERVER_STEP)
        if body.get("in_channel"):
            # The owner links the plan in a message of the channel: its Plans and its board list, for everyone
            # in it, the plans its messages link (the repository's match alone shows a plan only on the Mac
            # that made it).
            status, got = self._lr_daemon(owner, "POST", f"/chat/conversations/{body['conv']}/messages",
                                          {"text": f"The plan: {title}", "client_id": uuid.uuid4().hex, "library": doc})
            if status not in (200, 202):
                raise tc.Failed(f"linking the plan in the channel: HTTP {status} {got}")

            def listed() -> bool:
                status, got = self._lr_daemon(member, "GET", f"/chat/conversations/{body['conv']}/plans")
                return status == 200 and any(p.get("id") == doc and p.get("can_open") for p in got.get("plans") or [])

            tc.look("the member's daemon to list the plan in the channel", listed, step=tc.SERVER_STEP)
        return {"doc": doc, "plan": plan, "title": title, "root": made["root"], "address": made["address"]}

    def parts_plan(self, body: dict) -> dict:
        # Separate checkouts let each daemon build and report against the shared local bare origin.
        address = "github.com/acme/plan-parts"
        owner_repo = checkout(self.run.work, "plan-parts-owner", address)
        member_repo = checkout(self.run.work, "plan-parts-member", address)
        for who, repo in ((self.owner, owner_repo), (self.member, member_repo)):
            who.api("POST", "/repos/open", {"path": str(repo)})
        # An unlinked channel keeps this org-shared plan out of Plans until the message attaches it.
        return self.lr_plan({**body, "stage": "approved", "access": "edit"},
                            linked={"address": address, "repo": str(owner_repo)}, split=PARTS)

    def parts_complete(self, body: dict) -> dict:
        daemon = {"owner": self.owner, "member": self.member}[body["who"]]
        plan = self.in_daemon(daemon, self.COMPLETE_PART, body["doc"], body["part"])

        def merged() -> dict | None:
            # The running engine reports it, signed in as this person.
            self._lr_daemon(daemon, "POST", f"/plans/{plan}/sync", {})
            status, got = self._lr_daemon(daemon, "GET", f"/analysis-docs/{body['doc']}")
            if status != 200:
                return None
            items = ((((got or {}).get("design") or {}).get("ownership") or {}).get("parts") or {}).get("items") or []
            return next((i for i in items if i["id"] == body["part"] and i["state"] == "merged"), None)

        tc.look(f"the Library to show {body['part']} merged", merged, step=tc.SERVER_STEP)
        return {}

    def lr_rules(self, body: dict) -> dict:
        who = self.owner if body["who"] == "owner" else self.member
        other = self.member if who is self.owner else self.owner

        def read() -> dict | None:
            status, got = self._lr_daemon(who, "GET", "/chat/rules")
            if status != 200:
                return None
            texts = [r.get("text") or "" for r in got.get("rules") or []]
            if body.get("has") and not any(body["has"] in t for t in texts):
                return None
            if body.get("gone") and any(body["gone"] in t for t in texts):
                return None
            if body.get("caught_up") and int(got.get("version") or 0) < int(
                    self._lr_daemon(other, "GET", "/chat/rules")[1].get("version") or 0):
                return None
            return got

        # The daemon's read asks the server for the org's library: one call a look, at the server's pace.
        return tc.look(f"the {body['who']}'s daemon to hold the team rules asked for", read, step=tc.SERVER_STEP)

    def lr_rules_at_once(self, body: dict) -> dict:
        """``n`` reads of the owner's team rules let go together, as from that many of the owner's windows
        (a browser sends at most six to one host at a time): each read's HTTP status."""
        n = int(body.get("n") or 20)
        go, statuses = threading.Barrier(n), [0] * n

        def one(i: int) -> None:
            go.wait()
            statuses[i] = self._lr_daemon(self.owner, "GET", "/chat/rules")[0]

        readers = [threading.Thread(target=one, args=(i,)) for i in range(n)]
        for t in readers:
            t.start()
        for t in readers:
            t.join()
        return {"statuses": statuses}

    def lr_unshare(self, body: dict) -> dict:
        status, got = self._lr_daemon(self.owner, "DELETE", f"/plans/{body['plan']}/scopes/org/{self.org}")
        if status != 200:
            raise tc.Failed(f"unsharing the plan: HTTP {status} {got}")
        tc.look("the member's daemon to lose the plan",
                lambda: self._lr_daemon(self.member, "GET", f"/analysis-docs/{body['doc']}")[0] == 404,
                step=tc.SERVER_STEP)
        return {"doc": body["doc"]}

    def lr_findings(self, body: dict) -> dict:
        address = self.lr_link(body)["address"]
        key, now = uuid.uuid4().hex, int(time.time())

        def seen(who: str, branches: list[str]) -> dict:
            return self.server(who, "POST", "/findings", {"repo": address, "findings": [
                {"key": key, "branch": branch, "summary": body["summary"], "seen_at": now} for branch in branches]})

        seen("owner", [f"journey/{n}-{key[:6]}" for n in range(3)])
        # The member's machine has the repository open too (what a daemon reports of its checkouts): the server
        # takes findings, and lists suggestions, only for a repository one of the person's machines reported.
        self.server("member", "POST", "/repos", {"repos": [address]})
        got = seen("member", [f"journey/member-{key[:6]}"])
        if not got.get("suggested"):
            raise tc.Failed(f"two people's reviews on three branches posted no suggestion: {got}")
        return {"suggestion": got["suggested"][0], "address": address}

    def lr_agent(self, body: dict) -> dict:
        """The channel's agent, registered once a channel: a second ask uses it again."""
        agents = self.__dict__.setdefault("lr_agents", {})
        if body["conv"] not in agents:
            self.settings(outside_agents=True)
            agents[body["conv"]] = self.owner.api("POST", "/chat/agents", {"name": "planner-bot", "grants": {
                "channels": [body["conv"]], "chat": True, "work_requests": False, "library": "propose",
                "rules": "propose", "learnings": "none"}})
        self.lr_agent_token = agents[body["conv"]]["token"]
        return {"agent": agents[body["conv"]]["agent"]}

    def lr_propose(self, body: dict) -> dict:
        status, got = tc.http("POST", f"{self.seed['base']}/chat/agent/propose", self.lr_agent_token, {
            "area": body["area"], "body": body["body"], "idempotency_key": uuid.uuid4().hex})
        if status != 200:
            raise tc.Failed(f"the agent's propose: HTTP {status} {got}")
        return {"proposal": got["proposal"]["id"].removeprefix("request:")}
