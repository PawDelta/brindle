"""Release gate for the plan-sharing hotfix: the reported steps, walked by two
people of one Team org against the daemon's own routes and one Library.

The owner (the plan's author) and a member (their reviewer) each run brindle
in a home of their own: their own database, sign-in and plans. Every Library
call either of them makes goes to one ``TeamLibrary``: a stateful fake of
pawdelta-web's docs/shared-designs-api.md that tells the two apart by the
bearer token each was issued. pawdelta-web's backend can't run in this
process (its dependencies aren't in brindle's environment), so the fake
follows the contract as the other Library fakes here do
(tests/test_shared_plan_docs.py, tests/test_share_grants_access.py), with
both accounts, every doc and the person's queue and Inbox in one place.

Each step asserts what the app reads: the daemon's routes for the plan, the
Library list, the Inbox and the reviewer's reader. The Library's stage and
open-question counts are the app's (app/src/screens/Library/libraryStages.ts);
``board_scope`` and ``open_items`` below restate those two rules over the
daemon's answers.
"""

import copy
import time
from types import SimpleNamespace
from urllib.parse import parse_qsl, unquote, urlsplit

import pytest
from starlette.testclient import TestClient

from brindle import agents, plans, visual_offers
from brindle.daemon import holds
from brindle.daemon.app import build_app
from brindle.db import DB, Agent, Workspace
from brindle.pro import auth, credentials, license
from pro_fixtures import BASE, FakeBackend, claims, sign, signing_key  # noqa: F401 - fixture

TOKEN = "t" * 43
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ORG, GROUP = "org_team", "t_web"
TEAM = {"kind": "group", "id": GROUP}
OWNER, MEMBER = "u_owner", "u_member"
FEATURES = ["analysis_docs", "analysis_docs_team"]
DECISION = {"id": "d1", "title": "Where workers run", "mine": "org",
            "options": [{"id": "org", "label": "Org machines"}, {"id": "cloud", "label": "Our cloud"}]}
SWITCHED_OFF = "the share switch is off for this scope"


class TeamLibrary(FakeBackend):
    """One Team org (``ORG``) with one team (``GROUP``) holding both people, and
    the Library's docs, settings, policy, review queue and Inbox, answering
    whoever's token comes with each request."""

    def __init__(self, key):
        super().__init__(key)
        self.who: dict[str, str] = {}                       # access or refresh token -> sub
        self.personal: set[str] = set()                     # people signed in to their personal org
        self.roles = {OWNER: "admin", MEMBER: "member"}
        self.settings_of = {OWNER: {"store": "on", "share": "on"}, MEMBER: {"store": "on", "share": "on"}}
        self.groups: dict = {}                              # the org policy's per-team settings
        self.docs: dict[str, dict] = {}
        self.read_keys: set[tuple[str, str]] = set()
        self.unknown: list[str] = []
        self.clock = 1_000.0

    # -- accounts ---------------------------------------------------------------------------------

    def entitlement(self, sub: str) -> str:
        if sub in self.personal:        # signed in to their personal org, which has no Library
            return sign(self.key, claims(sub=sub, org_id=f"org_{sub}", plan="free", features=[]))
        return sign(self.key, claims(sub=sub, org_id=ORG, plan="team", features=FEATURES, role=self.roles[sub]))

    def sign_in(self, sub: str) -> None:
        """The person's own sign-in, saved in their home's credential store."""
        t = self.issue()
        self.who[t["access_token"]] = self.who[t["refresh_token"]] = sub
        credentials.default_store().save({
            "access_token": t["access_token"], "refresh_token": t["refresh_token"],
            "access_expires_at": time.time() + 900, "base_url": BASE, "entitlement": self.entitlement(sub)})

    def _refresh(self, form, headers):
        sub = self.who.get(form.get("refresh_token"))
        status, body = super()._refresh(form, headers)
        if status == 200:
            self.who[body["access_token"]] = self.who[body["refresh_token"]] = sub
        return status, body

    def _entitlement(self, form, headers):
        sub = self.caller(headers)
        if sub is None:
            return 401, {"error": "invalid_token"}
        return 200, {"entitlement": self.entitlement(sub), "plan": "team", "status": "active",
                     "features": FEATURES, "seats": 5, "expires_at": int(time.time()) + 3600}

    def caller(self, headers) -> str | None:
        token = headers.get("Authorization", "").removeprefix("Bearer ")
        return self.who.get(token) if self._bearer(headers) else None

    def tick(self) -> float:
        self.clock += 1.0
        return self.clock

    # -- routing ----------------------------------------------------------------------------------

    def request(self, method, url, form, headers):
        assert url.startswith(self.base), url
        parts = urlsplit(url[len(self.base):])
        path, query = [unquote(p) for p in parts.path.strip("/").split("/")], dict(parse_qsl(parts.query))
        key = f"{method} /{'/'.join(path)}"
        if path[0] in ("token", "entitlement", "me") and key in self.routes:
            return super().request(method, url, form, headers)
        with self.lock:
            self.calls.append((key, dict(form or {}), dict(headers)))
        me = self.caller(headers)
        if me is None:
            return 401, {"error": "invalid_token"}
        form = form or {}
        route = self.route(method, path, query, form, me)
        if route is None:
            self.unknown.append(key)
            return 404, {"error": "not_found"}
        return route

    def route(self, method, path, query, form, me):  # noqa: PLR0911, PLR0912 - one table of routes
        if me in self.personal and path[0] in ("analysis-docs", "me"):
            return 403, {"error": "entitlement_required"}
        if path == ["me", "analysis-docs", "settings"]:
            if method == "PUT":
                self.settings_of[me] = dict(form["switches"])
            return 200, {"switches": dict(self.settings_of[me])}
        if path == ["me", "analysis-docs", "review-requests"]:
            return 200, {"requests": self.review_requests(me)}
        if path == ["me", "inbox"]:
            return 200, {"items": self.inbox(me), "notices": []}
        if path == ["me", "inbox", "read"]:
            self.read_keys |= {(me, k) for k in form["item_keys"]}
            return 200, {"read": list(form["item_keys"])}
        if path == ["orgs"]:
            return 200, {"orgs": [{"org_id": ORG, "plan": "team", "role": self.roles[me], "name": "Team"}]}
        if path == ["orgs", ORG, "analysis-docs", "policy"]:
            return 200, {"switches": {}, "groups": copy.deepcopy(self.groups)}
        if path[:4] == ["orgs", ORG, "analysis-docs", "format"] and method == "GET":
            # No format set at any level: the defaults, from no level (doc_formats.resolve).
            from brindle.doc_templates import DEFAULT

            return 200, {"org_id": ORG, "node": path[-1], "version": 0, "path": [{"id": "org", "kind": "org"}],
                         **copy.deepcopy(DEFAULT), "default_template": None, "from": dict.fromkeys(DEFAULT),
                         "locked_by": None}
        if path[0] != "analysis-docs":
            return None
        if path == ["analysis-docs", "scopes"]:
            return 200, {"scopes": [{"kind": "user", "id": me},
                                    {"kind": "group", "id": GROUP, "name": "web", "can_share": True}]}
        if path == ["analysis-docs"]:
            return self.create(form, me) if method == "POST" else self.listing(query, me)
        doc = self.docs.get(path[1])
        if doc is None or not self.readable(doc, me):
            return 404, {"error": "not_found"}
        tail = path[2:]
        if tail == [] and method == "GET":
            return 200, self.detail(doc, me)
        if tail == ["share"] and method == "POST":
            return self.share(doc, form["scope"], me)
        if tail[:1] != ["design"]:
            return None
        return self.design(doc, method, tail[1:], form, me)

    # -- documents --------------------------------------------------------------------------------

    def readable(self, doc: dict, me: str) -> bool:
        return doc["author"] == me or TEAM in doc["scopes"]

    def switch_off(self, me: str, name: str) -> tuple[int, dict] | None:
        """As the Library weighs a write from the person's own scope: the org's lock on their team,
        else their own choice."""
        lock = ((self.groups.get(GROUP) or {}).get("switches") or {}).get(name)
        if lock == "enforced_off" or (lock != "enforced_on" and self.settings_of[me].get(name) == "off"):
            return 403, {"error": "switch_off", "error_description": f"the {name} switch is off for this scope"}
        return None

    def create(self, form, me):
        if refused := self.switch_off(me, "store"):
            return refused
        doc_id = f"ad_{len(self.docs) + 1}"
        design = copy.deepcopy(form["design"])
        self.docs[doc_id] = {
            "id": doc_id, "author": me, "scopes": [{"kind": "user", "id": me}], "title": form.get("title") or
            design.get("lede", "").strip() or "Plan", "source": dict(form["source"]), "created_at": self.tick(),
            "rev": 1, "content": design, "votes": {}, "threads": [], "permissions": {}, "reviewers": [],
            "sign_offs": [], "asked": {}}
        return 200, {"id": doc_id, "version": 1, "title": self.docs[doc_id]["title"],
                     "reading": {"name": "heuristic", "status": "pending"}}

    def share(self, doc, scope, me):
        if doc["author"] != me and not doc["permissions"].get(me, {}).get("can_edit"):
            return 403, {"error": "forbidden"}
        if refused := self.switch_off(me, "share"):
            return refused
        if scope not in doc["scopes"]:
            doc["scopes"].append(dict(scope))
        return 200, {"id": doc["id"], "scopes": copy.deepcopy(doc["scopes"])}

    def listing(self, query, me):
        scope = {"kind": query.get("scope_kind", "user"), "id": query.get("scope_id", me)}
        if scope["kind"] == "user":
            docs = [d for d in self.docs.values() if d["author"] == me and scope["id"] == me]
        else:
            docs = [d for d in self.docs.values() if scope in d["scopes"] and self.readable(d, me)]
        if query.get("session"):
            docs = [d for d in docs if d["source"].get("session") == query["session"]]
        return 200, {"docs": [{
            "doc_id": d["id"], "version": d["rev"], "title": d["title"], "kind": "feature", "summary": "",
            "open_questions": ["Where do workers run?"], "topics": [], "source": dict(d["source"]),
            "created_at": d["created_at"], "created_by": d["author"], "scope": dict(scope),
            **self.grants(d, me)} for d in sorted(docs, key=lambda d: -d["created_at"])]}

    def grants(self, doc, me) -> dict:
        own = doc["permissions"].get(me, {})
        reviewer = any(r["sub"] == me for r in doc["reviewers"])
        edit = doc["author"] == me or bool(own.get("can_edit"))
        return {"can_edit": edit, "can_comment": edit or reviewer or bool(own.get("can_comment"))}

    def detail(self, doc, me):
        return {"id": doc["id"], "version": doc["rev"], "title": doc["title"], "kind": "feature",
                "files": [{"name": "main.md", "md": f"# {doc['title']}\n"}], "source": dict(doc["source"]),
                "summary": "", "open_questions": ["Where do workers run?"], "topics": [],
                "scope": {"kind": "user", "id": doc["author"]}, "scopes": copy.deepcopy(doc["scopes"]),
                "created_by": doc["author"], "created_at": doc["created_at"], "design": self.view(doc, me),
                **self.grants(doc, me)}

    def pending(self, doc) -> list[str]:
        return [r["sub"] for r in doc["reviewers"] if r["required"] and not any(
            s["sub"] == r["sub"] and s["rev"] == doc["rev"] for s in doc["sign_offs"])]

    def view(self, doc, me):
        content = copy.deepcopy(doc["content"])
        for d in content.get("decisions") or []:
            d["votes"] = copy.deepcopy(doc["votes"].get(d["id"], {}))
            d["confirmed"] = next((o for o, subs in d["votes"].items() if doc["author"] in subs), None)
        may_sign = doc["author"] == me or self.grants(doc, me)["can_comment"]
        pending = self.pending(doc)
        return {**content, "rev": doc["rev"], "author": doc["author"], "threads": copy.deepcopy(doc["threads"]),
                "draft": None, "permissions": copy.deepcopy(doc["permissions"]),
                "reviewers": copy.deepcopy(doc["reviewers"]), "sign_offs": copy.deepcopy(doc["sign_offs"]),
                "policy_reviewers": [], "pending_policies": [], "policy_overrides": [], "labels": [],
                "pending_reviewers": pending, "ready": not pending, "can_sign_off": may_sign,
                "sign_off": ("required" if me in pending or any(r["sub"] == me and r["required"]
                                                                 for r in doc["reviewers"]) else "optional")
                if may_sign else None, **self.grants(doc, me)}

    def design(self, doc, method, tail, form, me):  # noqa: PLR0911 - one table of routes
        author = doc["author"] == me or bool(doc["permissions"].get(me, {}).get("can_edit"))
        if method == "GET" and tail == []:
            return 200, self.view(doc, me)
        if method == "GET" and tail == ["people"]:
            return 200, {"people": [{"sub": s, "name": s, "roles": []} for s in (OWNER, MEMBER) if s != me]}
        if tail == ["permissions"] and method == "PUT":
            if not author:
                return 403, {"error": "forbidden"}
            doc["permissions"] = copy.deepcopy(form["permissions"])
            return 200, self.view(doc, me)
        if len(tail) == 2 and tail[0] == "permissions" and method == "PUT":
            if not author:
                return 403, {"error": "forbidden"}
            sub = tail[1]
            grant = doc["permissions"].setdefault(sub, {"can_edit": False})
            grant.update(can_comment=True, can_suggest=True)
            self.set_reviewer(doc, sub, None if form["sign_off"] == "none" else form["sign_off"] == "required")
            return 200, self.view(doc, me)
        if tail == ["reviewers"] and method == "PUT":
            if not author:
                return 403, {"error": "forbidden"}
            doc["reviewers"] = []
            for r in form["reviewers"]:
                self.set_reviewer(doc, r["sub"], r.get("required", True))
            return 200, self.view(doc, me)
        if len(tail) == 2 and tail[0] == "reviewers" and method in ("PUT", "DELETE"):
            if not author:
                return 403, {"error": "forbidden"}
            self.set_reviewer(doc, tail[1], None if method == "DELETE" else form.get("required", True))
            return 200, self.view(doc, me)
        if tail == ["votes"] and method == "POST":
            if form["rev"] != doc["rev"]:
                return 409, {"error": "stale", "rev": doc["rev"]}
            if not self.grants(doc, me)["can_comment"]:
                return 403, {"error": "forbidden"}
            options = doc["votes"].setdefault(form["decision"], {})
            for subs in options.values():
                subs[:] = [s for s in subs if s != me]
            options.setdefault(form["option"], []).append(me)
            return 200, self.view(doc, me)
        if tail == ["sign-offs"] and method == "POST":
            if form["rev"] != doc["rev"]:
                return 409, {"error": "stale", "rev": doc["rev"]}
            if not self.view(doc, me)["can_sign_off"]:
                return 403, {"error": "forbidden"}
            if not any(s["sub"] == me and s["rev"] == doc["rev"] for s in doc["sign_offs"]):
                doc["sign_offs"].append({"rev": doc["rev"], "sub": me, "at": self.tick(),
                                         "optional": me not in [r["sub"] for r in doc["reviewers"] if r["required"]]})
            return 200, self.view(doc, me)
        if tail == ["revisions"] and method == "POST":
            if not author:
                return 403, {"error": "forbidden"}
            if form["rev"] != doc["rev"]:
                return 409, {"error": "stale", "rev": doc["rev"]}
            doc["content"] = {k: copy.deepcopy(v) for k, v in form.items() if k != "rev"}
            doc["rev"] += 1
            return 200, self.view(doc, me)
        return None

    def set_reviewer(self, doc, sub, required):
        doc["reviewers"] = [r for r in doc["reviewers"] if r["sub"] != sub]
        if required is not None:
            doc["reviewers"].append({"sub": sub, "required": required})
            doc["asked"].setdefault(sub, self.tick())

    # -- the person's queue and Inbox ------------------------------------------------------------

    def review_requests(self, me):
        """Designs waiting on ``me``: a reviewer who hasn't signed the head, while the review is open."""
        out = []
        for d in self.docs.values():
            mine = next((r for r in d["reviewers"] if r["sub"] == me), None)
            signed = any(s["sub"] == me and s["rev"] == d["rev"] for s in d["sign_offs"])
            if mine and not signed and self.readable(d, me) and self.pending(d):
                out.append({"doc_id": d["id"], "title": d["title"], "rev": d["rev"], "author": d["author"],
                            "since": d["asked"][me], "waiting_since": d["created_at"], "asked_at": None,
                            "reviewer": {"required": mine["required"]}, "policies": [],
                            "decision_count": len(d["content"].get("decisions") or [])})
        return out

    def inbox(self, me):
        items = []
        for q in self.review_requests(me):
            key = f"review:{q['doc_id']}"
            items.append({"item_key": key, "kind": "review_requested", "created_at": q["since"],
                          "read": (me, key) in self.read_keys, "doc_id": q["doc_id"], "title": q["title"],
                          "sender": {"sub": q["author"], "name": None}, "rev": q["rev"]})
        return items


def board_scope(scope: str, listed: dict, detail: dict) -> bool:
    """libraryStages.inBoardScope: whether a listed design is on the board of ``scope``
    (team:<id>), by its listed scope or any scope its detail is shared with."""
    def spec(s):
        return "user" if s["kind"] == "user" else f"{'org' if s['kind'] == 'org' else 'team'}:{s['id']}"
    shared_with = [s for s in detail.get("scopes") or [] if s != detail.get("scope")]     # client.docDetail
    return spec(listed["scope"]) == scope or any(spec(s) == scope for s in shared_with)


def open_items(listed: dict, detail: dict) -> int:
    """libraryStages.openItems summed: open threads, decisions the author hasn't picked while
    the review is open, and extracted questions where the plan has no structured decisions."""
    design = detail.get("design") or {}
    threads = len([t for t in design.get("threads") or [] if t.get("status") != "resolved"])
    decisions = design.get("decisions") or []
    questions = 0 if decisions else len(listed.get("open_questions") or [])
    if design.get("ready"):
        return threads + questions
    author = listed.get("created_by")
    decide = len([d for d in decisions if not author or not any(author in v for v in (d.get("votes") or {}).values())])
    return threads + decide + questions


@pytest.fixture
def team(signing_key, tmp_path, monkeypatch):  # noqa: F811
    """``team.owner`` and ``team.member``, each in a home of their own; ``team.at(person)``
    makes that person's home, sign-in and daemon the current ones."""
    library = TeamLibrary(signing_key)
    monkeypatch.setattr(auth.UrllibTransport, "request", lambda self, *a: library.request(*a))
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    monkeypatch.setattr(holds, "app_connected", lambda: True)
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: True)

    def at(person):
        monkeypatch.setenv("BRINDLE_HOME", str(person.home))
        license.clear_cache()
        return person

    people = {}
    for sub in (OWNER, MEMBER):
        name = "owner" if sub == OWNER else "member"
        person = SimpleNamespace(sub=sub, home=tmp_path / f"{name}-home", repo=tmp_path / f"{name}-repo")
        person.repo.mkdir()
        at(person)
        library.sign_in(sub)
        person.db = DB()
        person.db.add_workspace(Workspace("ws1", str(person.repo), "main", "main", "main", None, str(person.repo),
                                          None, "brindle-ws1", time.time()))
        person.boss = Agent("boss", "ws1", "supervisor", "claude", None, "interactive", "idle", "%1", None,
                            time.time(), headless=1)
        person.db.add_agent(person.boss)
        person.app = TestClient(build_app(TOKEN), headers=AUTH)
        people[name] = person
    yield SimpleNamespace(library=library, at=at, **people)
    for person in people.values():
        person.db.conn.close()


def propose(person, title: str) -> str:
    visual_offers.person_spoke(person.db, person.boss, "Make a planning doc.")
    [draft] = person.db.conn.execute("SELECT id FROM plans WHERE state='writing'").fetchall()
    return plans.propose(person.db, person.boss, f"# {title}", [{**DECISION, "section": "summary"}],
                         sections=[{"id": "summary", "title": "Summary",
                                    "markdown": "Workers run on a machine the customer controls."}], plan_id=draft["id"])["id"]


def ok(response, step: str) -> dict:
    assert response.status_code == 200, f"step {step}: {response.request.method} {response.request.url.path} " \
                                        f"answered {response.status_code}: {response.json()}"
    return response.json()


@pytest.mark.variant("the reported plan-sharing steps chained across two accounts in their own homes: a fix that "
                     "holds alone but breaks the next person's step (the first share, entry from the list or the "
                     "Inbox, a pick after approving) fails here")
def test_plan_share_hotfix_walkthrough(team):
    lib, at = team.library, team.at

    # 1. The member shares their own plan to the team. With their own share switch off (their plans
    #    were kept on this Mac), the share turns it back on; while an admin has the team's sharing
    #    off, the Library's reason is what they see and nothing of theirs is written.
    member = at(team.member)
    lib.settings_of[MEMBER] = {"store": "on", "share": "off"}
    mine = propose(member, "Member's cache plan")
    lib.groups = {GROUP: {"switches": {"share": "enforced_off"}}}
    refused = member.app.post(f"/v1/plans/{mine}/share", json={"scope": TEAM})
    assert refused.status_code == 403, f"step 1: an admin's lock wasn't refused: {refused.json()}"
    assert refused.json()["error"]["code"] == "switch_off", f"step 1: {refused.json()}"
    assert SWITCHED_OFF in refused.json()["error"]["message"], f"step 1: reason not surfaced: {refused.json()}"
    assert lib.settings_of[MEMBER]["share"] == "off", "step 1: the person's switch was written under an admin's lock"
    lib.groups = {}
    ok(member.app.post(f"/v1/plans/{mine}/share", json={"scope": TEAM}), "1")
    [member_doc] = [d for d in lib.docs.values() if d["author"] == MEMBER]
    assert TEAM in member_doc["scopes"], "step 1: the member's plan isn't shared with the team"
    assert lib.settings_of[MEMBER] == {"store": "on", "share": "on"}, "step 1: the member's share switch is still off"

    # 2. The owner shares a plan to the team with the member as a required reviewer, and still sees it.
    owner = at(team.owner)
    pid = propose(owner, "Cloud workers")
    shared = ok(owner.app.post(f"/v1/plans/{pid}/share",
                               json={"scope": TEAM, "reviewers": [{"sub": MEMBER, "required": True}]}), "2")
    [doc] = [d["id"] for d in lib.docs.values() if d["author"] == OWNER]
    # It is a draft: nobody is asked to review it and nothing gates it until approval is asked for.
    assert lib.docs[doc]["reviewers"] == [], f"step 2: a draft asked its reviewer: {lib.docs[doc]['reviewers']}"
    assert shared["id"] == pid and shared["gate"] is None, f"step 2: {shared.get('gate')}"
    assert ok(owner.app.get(f"/v1/plans/{pid}"), "2")["id"] == pid
    listed = ok(owner.app.get("/v1/analysis-docs", params={"drafts": "true"}), "2")["docs"]
    assert doc in [d["doc_id"] for d in listed], f"step 2: the owner's shared plan left their Library: {listed}"
    # Signed in again, they land on their personal org (the switch to the team waits for their
    # sessions): its Library lists nothing, and the plan stays, with the org to switch back to.
    lib.personal.add(OWNER)
    lib.sign_in(OWNER)
    listed = ok(owner.app.get("/v1/analysis-docs", params={"drafts": "true"}), "2")["docs"]
    assert [(d["doc_id"], d.get("draft", {}).get("shared"), d.get("draft", {}).get("org")) for d in listed] == [
        (pid, True, ORG)], f"step 2: the shared plan vanished off the team org: {listed}"
    lib.personal.discard(OWNER)
    lib.sign_in(OWNER)
    # The owner edits it once shared: the Library's head moves to revision 2.
    ok(owner.app.post(f"/v1/plans/{pid}/edit", json={"rev": 1, "section": "summary", "start": 0,
                                                     "before": "Workers run", "after": "Workers always run"}), "2")
    ok(owner.app.post(f"/v1/plans/{pid}/sync", json={}), "2")
    assert lib.docs[doc]["rev"] == 2, "step 2: the owner's edit didn't reach the Library"
    # The owner asks for approval: the draft is Version 1, and only now is the member asked.
    asked = ok(owner.app.post(f"/v1/plans/{pid}/versions/ask", json={"rev": 2}), "2")
    assert lib.docs[doc]["reviewers"] == [{"sub": MEMBER, "required": True}], "step 2: reviewer not on the Library"
    assert asked["version"] == 1 and asked["plan"]["gate"]["state"] == "waiting", f"step 2: {asked['plan'].get('gate')}"

    # 3. The member opens it from the Library list (All plans / In review) and from the Inbox: one
    #    doc, one revision, and Approve available.
    member = at(team.member)
    everything = ok(member.app.get("/v1/analysis-docs", params={"drafts": "true"}), "3")["docs"]
    [row] = [d for d in everything if d["doc_id"] == doc] or [None]
    assert row is not None, f"step 3: the shared plan isn't in the member's Library: {everything}"
    assert row["kind"] == "design", f"step 3: the Library lists it as {row['kind']!r}, not opened as a design"
    # From the list: the row's detail (the Library's stage and counts) and the design reader it opens.
    in_review = ok(member.app.get(f"/v1/analysis-docs/{row['doc_id']}"), "3")["design"]
    assert in_review["ready"] is False and in_review["pending_reviewers"] == [MEMBER], \
        f"step 3: the plan isn't in review for the member: {in_review}"
    from_list = ok(member.app.get(f"/v1/shared-designs/{row['doc_id']}"), "3")
    assert row["version"] == in_review["rev"] == from_list["rev"] == 2, \
        f"step 3: the list shows v{row['version']}, its detail r{in_review['rev']}, its reader r{from_list['rev']}"
    # From the Inbox: the review card the queue's poll makes, and the reader it opens.
    from brindle.daemon import lifecycle

    lifecycle._poll_review_queue()
    cards = [i for i in ok(member.app.get("/v1/inbox"), "3") if i["kind"] == "review_requested"]
    assert [c["doc"] for c in cards] == [row["doc_id"]], f"step 3: the Inbox's review card: {cards}"
    from_inbox = ok(member.app.get(f"/v1/shared-designs/{cards[0]['doc']}"), "3")
    assert from_inbox["rev"] == from_list["rev"], \
        f"step 3: the list opens r{from_list['rev']}, the Inbox r{from_inbox['rev']}"
    assert from_list["can_sign_off"] and from_inbox["can_sign_off"], "step 3: sign-off isn't available"

    # 4. The member approves without picking any decision.
    assert lib.docs[doc]["votes"] == {}
    signed = ok(member.app.post(f"/v1/shared-designs/{doc}/sign-offs", json={"rev": from_list["rev"]}), "4")
    assert signed["gate"]["state"] == "ready", f"step 4: approving without picks wasn't taken: {signed['gate']}"
    owner = at(team.owner)
    gate = ok(owner.app.post(f"/v1/plans/{pid}/sync", json={}), "4")["gate"]
    assert gate["state"] == "ready" and [(r["sub"], r["status"]) for r in gate["reviewers"]] == [
        (MEMBER, "signed_off")], f"step 4: the owner doesn't see the approval: {gate}"

    # 5. The member changes a pick after approving. The owner's view keeps the approval (no live
    #    draft), their history says the pick changed after it, and the member can still act.
    member = at(team.member)
    for option in ("cloud", "org"):
        after = ok(member.app.post(f"/v1/shared-designs/{doc}/votes",
                                   json={"rev": from_list["rev"], "decision": "d1", "option": option}), "5")
        owner = at(team.owner)
        ok(owner.app.post(f"/v1/plans/{pid}/sync", json={}), "5")
        member = at(team.member)
    assert after["gate"]["state"] == "ready" and not after["gate"]["live"], f"step 5: {after['gate']}"
    assert after["can_sign_off"], "step 5: the member is stranded: Approve is no longer available"
    owner = at(team.owner)
    gate = ok(owner.app.get(f"/v1/plans/{pid}"), "5")["gate"]
    assert gate["state"] == "ready" and not gate["live"], f"step 5: the owner's view lost the approval: {gate}"
    assert [(r["sub"], r["status"], r["picked_after"]) for r in gate["reviewers"]] == [(MEMBER, "signed_off", 2)], \
        f"step 5: the owner isn't told the pick changed after the approval: {gate['reviewers']}"
    picks = [(e["actor"], e["option"], e["after_approval"])
             for e in ok(owner.app.get(f"/v1/plans/{pid}/history"), "5")["events"] if e["kind"] == "pick"]
    assert picks == [(f"teammate:{MEMBER}", "org", True), (f"teammate:{MEMBER}", "cloud", True)], \
        f"step 5: the owner's history: {picks}"

    # (For step 7: the owner's Library as it reads the plan approved, its required reviewer's
    # sign-off on the head still in place.)
    approved_row = next(d for d in ok(owner.app.get("/v1/analysis-docs", params={"drafts": "true"}), "7")["docs"]
                        if d["doc_id"] == doc)
    approved = ok(owner.app.get(f"/v1/analysis-docs/{doc}"), "7")
    design = approved["design"]
    assert design["ready"] is True and design["reviewers"] == [{"sub": MEMBER, "required": True}] and [
        (s["sub"], s["rev"]) for s in design["sign_offs"]] == [(MEMBER, design["rev"])], \
        f"step 7: the owner's Library doesn't read the plan approved by its required reviewer: {design}"

    # 6. The owner removes the member as reviewer.
    removed = ok(owner.app.delete(f"/v1/plans/{pid}/reviewers/{MEMBER}"), "6")
    assert lib.docs[doc]["reviewers"] == [], f"step 6: the Library still has {lib.docs[doc]['reviewers']}"
    assert MEMBER not in [r["sub"] for r in removed["gate"]["reviewers"]], f"step 6: {removed['gate']}"

    # 7. On the owner's team board both plans are in the team's scope, and the approved one and the
    #    one its author decided report no open questions.
    member = at(team.member)
    ok(member.app.post(f"/v1/plans/{mine}/confirm", json={"rev": 1, "decision": "d1", "option": "org"}), "7")
    ok(member.app.put(f"/v1/plans/{mine}/reviewers/{OWNER}", json={"required": True}), "7")
    ok(member.app.post(f"/v1/plans/{mine}/versions/ask", json={"rev": 1}), "7")
    ok(member.app.post(f"/v1/plans/{mine}/sync", json={}), "7")
    owner = at(team.owner)
    listed = {d["doc_id"]: d for d in ok(owner.app.get("/v1/analysis-docs", params={"drafts": "true"}), "7")["docs"]}
    team_list = [d["doc_id"] for d in ok(owner.app.get("/v1/analysis-docs", params={"scope": f"team:{GROUP}"}),
                                         "7")["docs"]]
    decided = ok(owner.app.get(f"/v1/analysis-docs/{member_doc['id']}"), "7")
    assert decided["design"]["ready"] is False and decided["design"]["pending_reviewers"] == [OWNER], \
        f"step 7: the member's plan isn't still in review: {decided['design']}"
    assert [(d["id"], d["confirmed"], d["votes"]) for d in decided["design"]["decisions"]] == [
        ("d1", "org", {"org": [MEMBER]})], f"step 7: its author's pick didn't reach the Library: {decided['design']}"
    for doc_id in (doc, member_doc["id"]):
        detail = ok(owner.app.get(f"/v1/analysis-docs/{doc_id}"), "7")
        assert doc_id in listed and doc_id in team_list, f"step 7: {doc_id} isn't listed: {list(listed)}"
        assert board_scope(f"team:{GROUP}", listed[doc_id], detail), f"step 7: {doc_id} isn't in the team scope"
    assert open_items(approved_row, approved) == 0, f"step 7: the approved plan reports open questions: {design}"
    assert open_items(listed[member_doc["id"]], decided) == 0, \
        f"step 7: the plan its author decided reports open questions: {decided['design']}"
    assert lib.unknown == [], f"calls the Library doesn't serve: {lib.unknown}"
