"""Plan drafts and versions (docs/design/plan-versions.md): a plan is a quiet Draft
until the person asks for approval, which freezes Version N; approval never carries
to a later version; Build is the person's action on the latest version only; a new
draft while version N builds pauses it, and the person either builds N+1 or discards
the draft and N resumes.

Each test is one worker's part of the design, written before the code."""

import contextlib
import json
from types import SimpleNamespace

import pytest

from brindle import bus, paths, plans, visuals
from brindle.approval_sources import PERSON_IN_APP
from brindle.db import DB, Agent, Task, Workspace
from brindle.pro import analysis_docs, local_library, shared_docs
from brindle.service.errors import ServiceError
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401 - fixtures
from test_plan_library_versions import VersionedLibrary, asking
from test_plans import session  # noqa: F401 - fixture
from test_shared_plan_docs import parts  # noqa: F401 - fixture

PID = "v_00000000000a"
ROOT = "boss"
REPO = paths.native("/repo")      # as brindle keeps it (\repo on Windows)


class Clock:
    """A fake clock: every brindle call in these tests is handed ``clock.now``."""

    def __init__(self, at: float = 1_000_000.0):
        self.at = at

    @property
    def now(self) -> float:
        return self.at

    def tick(self, seconds: float = 60.0) -> float:
        self.at += seconds
        return self.at


class FakeLibrary:
    """The Library's Bearer endpoints as analysis_docs._call reaches them: one private
    document per plan, a revision per save, a frozen version per freeze."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.docs: dict[str, dict] = {}

    def __call__(self, method, path, body=None, *, client=None, store=None):
        self.calls.append((method, path, body))
        if method == "POST" and path == "/analysis-docs":
            doc_id = f"doc{len(self.docs) + 1}"
            self.docs[doc_id] = {"scope": body["scope"], "rev": 1, "frozen": []}
            return 200, {"id": doc_id, "version": 1}
        doc_id = path.split("/")[2] if path.count("/") >= 2 else None
        doc = self.docs.get(doc_id)
        if doc is not None and method == "POST" and path.endswith("/design/revisions"):
            doc["rev"] += 1
            return 200, {"rev": doc["rev"]}
        if doc is not None and method == "POST" and path.endswith("/design/freeze"):
            doc["frozen"].append(body["rev"])
            return 200, {"frozen": body["rev"]}
        return 200, {}


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def library(monkeypatch):
    fake = FakeLibrary()
    monkeypatch.setattr(analysis_docs, "_call", fake)
    monkeypatch.setattr(analysis_docs, "_session", lambda client=None, store=None: (None, None))
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: SimpleNamespace(
        sub="me", org_id="org_1", in_grace=False, features=frozenset((analysis_docs.FEATURE,))))     # signed in
    monkeypatch.setattr(shared_docs, "library_location", lambda client=None, store=None: local_library.SERVER)
    return fake


@pytest.fixture
def told(monkeypatch):
    """Reviewers asked to sign and bus events published, as the plan code sends them."""
    out = {"asked": [], "events": []}
    monkeypatch.setattr(shared_docs, "ask_to_sign", lambda call, sub, required: out["asked"].append(sub) or {})
    real = bus.publish_agent

    def publish(db, kind, agent_id, **kw):
        out["events"].append((kind, agent_id, kw))
        return real(db, kind, agent_id, **kw)

    monkeypatch.setattr(bus, "publish_agent", publish)
    return out


@pytest.fixture
def plan(db, monkeypatch, clock):
    """A session whose plan is an open draft at r1: the rows propose_plan leaves."""
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    ws = Workspace("ws1", REPO, "main", "main", "main", None, REPO, None, "brindle-ws1", clock.now)
    db.add_workspace(ws)
    db.add_agent(Agent(ROOT, ws.id, "supervisor", "claude", None, "interactive", "idle", "%1", None, clock.now,
                       headless=1))
    with db.tx() as c:
        c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, options, created_at,"
                  " updated_at) VALUES (?,?,?,?, 'plan', 'Org presets', 1, '[]', ?, ?)",
                  (PID, ROOT, REPO, ROOT, clock.now, clock.now))
        c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at)"
                  " VALUES (?,?,0,'', '[]', '[]', 'open', ?, ?)", (PID, ROOT, clock.now, clock.now))
    revise(db, clock, 1, "Presets per org.")
    return PID


def revise(db, clock, rev: int, text: str) -> int:
    """The draft's revision ``rev`` (the plan row follows it once it exists)."""
    with db.tx() as c:
        c.execute("INSERT INTO plan_revisions (plan_id, rev, author, source, lede, sections, markdown, decisions,"
                  " split, ask, changed, created_at) VALUES (?,?, 'supervisor', 'proposal', '', ?, ?, '[]', '[]',"
                  " NULL, '[\"goal\"]', ?)",
                  (PID, rev, json.dumps([{"id": "goal", "title": "Goal", "kind": "markdown", "markdown": text}]),
                   f"## Goal\n\n{text}", clock.now))
        c.execute("UPDATE plans SET rev=?, markdown=? WHERE id=?", (rev, f"## Goal\n\n{text}", PID))
    return rev


def share_with_reviewer(db, sub: str = "maya") -> None:
    """The plan shared to the Library with ``sub`` required to sign it."""
    review = {"rev": 1, "reviewers": [{"sub": sub, "required": True}], "policy_reviewers": [], "sign_offs": []}
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev, local_rev, review)"
                  " VALUES (?, 'doc1', 'me', 1, 1, ?)", (PID, json.dumps(review)))


def building(db, clock, rev: int = 1) -> None:
    """Ask, approve and build version 1 at ``rev``: the person's three actions."""
    v = plans.ask_for_approval(db, PID, rev, approval=PERSON_IN_APP, now=clock.tick())
    plans.approve_version(db, PID, v["version"], approval=PERSON_IN_APP, now=clock.tick())
    plans.build(db, PID, v["version"], approval=PERSON_IN_APP, now=clock.tick())


def test_migration_gives_existing_plans_their_versions(tmp_path):
    path = str(tmp_path / "old.db")
    old = DB(path)
    with old.tx() as c:         # a database from before versions: no new columns
        c.execute("ALTER TABLE plans DROP COLUMN library_doc_id")
        c.execute("ALTER TABLE plan_revisions DROP COLUMN discarded_at")
        c.execute("ALTER TABLE plan_shares DROP COLUMN reviewers_wanted")
        c.execute("ALTER TABLE plan_library_saves DROP COLUMN local_version")
        c.execute("ALTER TABLE plan_library_saves DROP COLUMN accepted_version")
        for name in ("insert", "update"):
            c.execute(f"DROP TRIGGER plan_share_revs_{name}")
        c.execute("ALTER TABLE plan_share_revs DROP COLUMN version")
        c.execute("CREATE TRIGGER plan_share_revs_update AFTER UPDATE OF doc_id, remote_rev, local_rev ON plan_shares BEGIN"
                  " INSERT INTO plan_share_revs (plan_id, doc_id, local_rev, remote_rev)"
                  " VALUES (NEW.plan_id, NEW.doc_id, NEW.local_rev, NEW.remote_rev)"
                  " ON CONFLICT (plan_id, doc_id, local_rev) DO UPDATE SET remote_rev=excluded.remote_rev; END")
        c.execute("CREATE TRIGGER plan_share_revs_delete AFTER DELETE ON plan_shares BEGIN"
                  " DELETE FROM plan_share_revs WHERE plan_id=OLD.plan_id; END")
        add = ("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, decision, created_at,"
               " updated_at) VALUES (?, 'boss', ?, '', '[]', '[]', ?, ?, 1, 9)")
        c.execute(add, ("built", 3, "approved", json.dumps({"rev": 3, "at": 5})))
        c.execute(add, ("frozen", 4, "open", None))
        c.execute(add, ("writing", 1, "open", None))
        c.execute(add, ("reviewed", 2, "open", None))
        c.execute("INSERT INTO plan_library_saves (plan_id, owner, local_rev, remote_rev)"
                  " VALUES ('built', 'me', 3, 1), ('writing', 'me', 1, 1)")
        # The frozen plan's local r4 is the Library's r2.
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev, local_rev, review)"
                  " VALUES ('frozen', 'doc1', 'me', 2, 4, ?)", (json.dumps({"draft": {"frozen": 2}}),))
        # Shared, never frozen, out for review: its local r2 is the Library's r1, which Maya must sign.
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev, local_rev, review)"
                  " VALUES ('reviewed', 'doc2', 'me', 1, 2, ?)",
                  (json.dumps({"reviewers": [{"sub": "maya", "required": True}]}),))
    old.conn.close()

    db = DB(path)

    def versions(plan_id):
        return [(v["version"], v["rev"], v["state"], v["asked_at"], v["built_at"], v["library_rev"])
                for v in db.plan_versions(plan_id)]

    assert versions("built") == [(1, 3, "building", 5, 5, None)]
    assert versions("frozen") == [(1, 4, "asking", 9, None, 2)]
    assert versions("writing") == []
    # The saved text stands, but no old save sent its version's number: that one is still to be saved.
    assert [tuple(r) for r in db.conn.execute(
        "SELECT plan_id, local_rev, remote_rev, local_version FROM plan_library_saves ORDER BY plan_id")] == [
        ("built", 3, 1, None), ("writing", 1, 1, None)]
    assert versions("reviewed") == [(1, 2, "asking", 9, None, 1)]     # its pending sign-offs still count
    assert db.conn.execute("SELECT library_doc_id FROM plans WHERE id='frozen'").fetchone()[0] == "doc1"
    # A process running the old schema can reinstall its trigger after the column migration.
    db.conn.execute("CREATE TRIGGER plan_share_revs_delete AFTER DELETE ON plan_shares BEGIN"
                    " DELETE FROM plan_share_revs WHERE plan_id=OLD.plan_id; END")
    db.conn.close()
    db = DB(path)
    # A version's numbered Library revision outlasts a later link of its text and the share itself.
    with db.tx() as c:
        c.execute("UPDATE plan_share_revs SET version=1 WHERE plan_id='frozen'")
        c.execute("UPDATE plan_shares SET remote_rev=5 WHERE plan_id='frozen'")
        c.execute("DELETE FROM plan_shares WHERE plan_id='frozen'")
    assert [tuple(r) for r in db.conn.execute("SELECT doc_id, local_rev, remote_rev, version FROM plan_share_revs"
                                              " WHERE plan_id='frozen'")] == [("doc1", 4, 2, 1)]
    db.conn.close()


@pytest.mark.variant("a reviewer named on a draft must not be asked, nor gate the build, before the person asks")
def test_draft_is_quiet_no_reviewer_told_and_no_gate(db, plan, clock, told):
    share_with_reviewer(db)
    revise(db, clock, 2, "Presets per org, kept in one file.")
    shared_docs.set_reviewer(db, plan, "lee", True)        # named on the draft: kept until the ask

    assert plans.is_quiet(db, plan)
    assert plans.phase(db, plan) == plans.P_DRAFT
    assert plans._version_row(db.conn, plan, 1) is None      # no version yet, so no version gate
    assert plans.gate(db, plans.get(db, plan)) is None
    assert told["asked"] == []


@pytest.mark.variant("an ask on an older revision than the draft's must be refused as stale, not freeze the wrong text")
def test_ask_freezes_version_and_ends_the_quiet(db, plan, clock, told):
    share_with_reviewer(db)
    revise(db, clock, 2, "Presets per org, kept in one file.")

    with pytest.raises(ServiceError) as stale:
        plans.ask_for_approval(db, plan, 1, approval=PERSON_IN_APP, now=clock.tick())
    assert stale.value.code == "stale"
    got = plans.ask_for_approval(db, plan, 2, approval=PERSON_IN_APP, now=clock.tick())

    assert got == {"version": 1, "rev": 2}
    latest = db.latest_plan_version(plan)
    assert (latest["version"], latest["rev"], latest["state"], latest["asked_at"]) == (1, 2, plans.V_ASKING,
                                                                                         clock.now)
    assert not plans.is_quiet(db, plan)
    assert plans.phase(db, plan) == plans.P_ASKING


@pytest.mark.variant("the supervisor (no approval source) may ask, but approve and build must refuse it as forbidden")
def test_the_supervisor_asks_for_approval_and_only_the_person_approves_and_builds(db, plan, clock):
    from brindle import plan_docs

    got = plans.ask_for_approval(db, plan, 1, asked_by=plan_docs.SUPERVISOR, now=clock.tick())

    latest = db.latest_plan_version(plan)
    assert (got["version"], latest["state"], latest["asked_by"]) == (1, plans.V_ASKING, plan_docs.SUPERVISOR)
    for act in (plans.approve_version, plans.build):
        with pytest.raises(ServiceError) as refused:
            act(db, plan, 1, approval=None, now=clock.tick())
        assert refused.value.code == "forbidden"
    assert db.latest_plan_version(plan)["state"] == plans.V_ASKING


@pytest.mark.variant("an ask and the sync that observes the same Library freeze must record one version, not two")
def test_an_ask_and_its_own_sync_landing_one_library_freeze_make_one_version(db, plan, clock, monkeypatch):
    from brindle import plan_docs
    from brindle.pro import live_docs

    review = {"rev": 2, "reviewers": [], "policy_reviewers": [], "sign_offs": [], "draft": {"frozen": None}}
    with db.tx() as c:          # a live draft whose Library r2 is this plan's r1
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev, local_rev, review)"
                  " VALUES (?, 'doc1', 'me', 2, 1, ?)", (PID, json.dumps(review)))

    def synced(db_, plan_id, **kw):     # the sync after the freeze sees it, and records it first
        plans.record_library_freeze(db, plan_id, plan_docs.PERSON, now=clock.tick())

    monkeypatch.setattr(live_docs, "unsent", lambda db_, doc_id: False)
    monkeypatch.setattr(live_docs, "_library_freeze", lambda doc_id, reopen: 2)
    monkeypatch.setattr(shared_docs, "sync", synced)

    assert plans.ask_for_approval(db, plan, 1, approval=PERSON_IN_APP, now=clock.tick()) == {"version": 1, "rev": 1}
    assert [(v["version"], v["rev"], v["state"], v["library_rev"]) for v in db.plan_versions(plan)] == [
        (1, 1, plans.V_ASKING, 2)]


@pytest.mark.variant("a reviewer removed while their ask was still unsent must not be asked by the next pass")
def test_someone_removed_after_an_unsent_ask_is_not_asked_later(db, plan, clock):
    from brindle.pro import share_access

    share_with_reviewer(db)
    shared_docs.set_reviewer(db, plan, "lee", True)        # named on the draft
    shared_docs.set_reviewer(db, plan, "kim", True)
    # Asked for approval while the Library is out of reach: lee and kim are still owed their ask.
    plans.ask_for_approval(db, plan, 1, approval=PERSON_IN_APP, now=clock.tick())
    assert {r["sub"] for r in shared_docs._wanted(db, plans.get(db, plan))} == {"maya", "lee", "kim"}

    share_access.unname_on_draft(db, plan, "lee")          # the panel's removal, once the Library revoked lee

    owed = db.conn.execute("SELECT reviewers_wanted FROM plan_shares WHERE plan_id=?", (plan,)).fetchone()[0]
    assert [r["sub"] for r in json.loads(owed)] == ["maya", "kim"]    # the next pass never asks lee


@pytest.mark.variant("a reviewer named only on a draft that was then discarded must not be asked to sign the version it went back to")
def test_a_discarded_drafts_reviewers_are_not_asked_to_sign_the_version(db, plan, clock):
    share_with_reviewer(db)
    plans.ask_for_approval(db, plan, 1, approval=PERSON_IN_APP, now=clock.tick())
    plans.start_draft(db, plan, author="person", now=clock.tick())
    shared_docs.set_reviewer(db, plan, "lee", True)        # named on the new draft

    plans.discard_draft(db, plan, approval=PERSON_IN_APP, now=clock.tick())

    # Version 1 owes no one an ask: maya was asked with it, and lee only on the discarded draft.
    assert db.conn.execute("SELECT reviewers_wanted FROM plan_shares WHERE plan_id=?", (plan,)).fetchone()[0] is None


@pytest.mark.variant("a freeze the person made over a teammate's last words must be recorded as asked by the person")
def test_a_freeze_made_by_the_person_on_a_teammates_words_is_asked_by_the_person(db, plan, clock, monkeypatch):
    from brindle import plan_docs

    monkeypatch.setattr(shared_docs, "signed_in", lambda store=None: SimpleNamespace(sub="me", org_id="org"))

    review = {"rev": 2, "reviewers": [], "policy_reviewers": [], "sign_offs": [], "draft": {"frozen": None}}
    with db.tx() as c:          # a live draft whose Library r2 is this plan's r1
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev, local_rev, review)"
                  " VALUES (?, 'doc1', 'me', 2, 1, ?)", (PID, json.dumps(review)))
        # Sent back before, to a session that stopped: asking leaves that behind, whoever records it.
        c.execute("UPDATE plans SET decision=? WHERE id=?", (json.dumps({"approved": False, "note": "Shorter."}), PID))
    shared_docs.remember_live_state(db, "doc1", 2, "me", clock.tick())     # the relay: the person froze r2

    # The sync's guess is who last wrote the text, a teammate.
    plans.record_library_freeze(db, plan, plan_docs.TEAMMATE + "kim", now=clock.tick())

    assert db.latest_plan_version(plan)["asked_by"] == plan_docs.PERSON
    assert plans.get(db, plan)["decision"] is None


def test_no_approval_carries_to_a_later_version(db, plan, clock):
    share_with_reviewer(db)
    v1 = plans.ask_for_approval(db, plan, 1, approval=PERSON_IN_APP, now=clock.tick())["version"]
    with db.tx() as c:      # maya signs version 1 in the Library
        c.execute("UPDATE plan_shares SET review=json_set(review, '$.sign_offs',"
                  " json('[{\"sub\": \"maya\", \"rev\": 1, \"at\": 1}]')) WHERE plan_id=?", (plan,))
    plans.approve_version(db, plan, v1, approval=PERSON_IN_APP, now=clock.tick())

    plans.start_draft(db, plan, author="person", now=clock.tick())
    revise(db, clock, 2, "Presets per team.")
    v2 = plans.ask_for_approval(db, plan, 2, approval=PERSON_IN_APP, now=clock.tick())["version"]

    assert plans._gate(db.conn, plans._row(db, plan), plans._version_row(db.conn, plan, v2))["signed"] == 0
    with pytest.raises(ServiceError) as refused:
        plans.build(db, plan, v2, approval=PERSON_IN_APP, now=clock.tick())
    assert refused.value.code == "not_approved"


def test_build_only_latest_version(db, plan, clock):
    v1 = plans.ask_for_approval(db, plan, 1, approval=PERSON_IN_APP, now=clock.tick())["version"]
    plans.approve_version(db, plan, v1, approval=PERSON_IN_APP, now=clock.tick())
    plans.start_draft(db, plan, author="person", now=clock.tick())
    revise(db, clock, 2, "Presets per team.")
    v2 = plans.ask_for_approval(db, plan, 2, approval=PERSON_IN_APP, now=clock.tick())["version"]
    plans.approve_version(db, plan, v2, approval=PERSON_IN_APP, now=clock.tick())

    with pytest.raises(ServiceError) as refused:
        plans.build(db, plan, v1, approval=PERSON_IN_APP, now=clock.tick())
    assert refused.value.code == "not_latest"
    plans.build(db, plan, v2, approval=PERSON_IN_APP, now=clock.tick())

    states = {v["version"]: v["state"] for v in db.plan_versions(plan)}
    assert states == {v1: plans.V_ARCHIVED, v2: plans.V_BUILDING}


def test_build_tells_the_supervisor_the_picks(db, plan, clock, monkeypatch):
    from brindle import agents, plan_answers, plan_docs

    monkeypatch.setattr(agents, "flush", lambda db, agent_id: None)
    rev = 1
    decisions = json.dumps([
        {"id": decision, "title": decision, "mine": "a", "options": [
            {"id": "a", "label": "One preset"}, {"id": "b", "label": "Presets per region"}]}
        for decision in ("regions", "defaults", "rollout", "storage")
    ])
    with db.tx() as c:
        c.execute("UPDATE plans SET decisions=? WHERE id=?", (decisions, plan))
        c.execute("UPDATE plan_revisions SET decisions=? WHERE plan_id=? AND rev=?", (decisions, plan, rev))
        c.execute("INSERT INTO plan_teammate_names (plan_id, sub, name) VALUES (?, 'maya', 'Maya')", (plan,))
        c.execute("INSERT INTO plan_answers (plan_id, answer_id, decision_id, author, text, at)"
                  " VALUES (?, 'own-maya', 'storage', ?, 'Keep presets in the service', ?)",
                  (plan, plan_docs.TEAMMATE + "maya", clock.now))
    plan_docs.confirm(db, plan, rev, "regions", "b")
    plan_docs.confirm(db, plan, rev, "defaults", "a")
    plan_answers.add(db, plan, rev, "rollout", "Start with a pilot org")
    plan_docs.confirm(db, plan, rev, "storage", "own-maya")
    version = plans.ask_for_approval(db, plan, rev, approval=PERSON_IN_APP, now=clock.tick())["version"]
    plans.approve_version(db, plan, version, approval=PERSON_IN_APP, now=clock.tick())
    anchor = {"kind": "section", "section": "goal"}
    comment = plan_docs.comment(db, plan, rev, anchor, "Keep existing settings during rollout.")
    teammate_comment = plan_docs.comment(db, plan, rev, anchor, "Consider a phased rollout.",
                                         author=plan_docs.TEAMMATE + "maya")
    question = plan_docs.comment(db, plan, rev, anchor, "Does the pilot include new orgs?", question=True,
                                 author=plan_docs.TEAMMATE + "maya")
    assert db.pending_count(ROOT) == 0

    plans.build(db, plan, version, approval=PERSON_IN_APP, now=clock.tick())

    assert db.pending_count(ROOT) == 1
    body = db.conn.execute("SELECT body FROM inbox WHERE agent_id=?", (ROOT,)).fetchone()["body"]
    assert "Presets per region" in body
    assert "One preset" not in body
    assert "Start with a pilot org" in body
    assert "Maya" in body and "Keep presets in the service" in body
    assert body.count("Keep existing settings during rollout.") == 1
    assert "Consider a phased rollout." not in body
    assert "Does the pilot include new orgs?" not in body
    sent = {r["id"]: r["sent_rev"] for r in db.conn.execute("SELECT id, sent_rev FROM plan_threads")}
    assert sent == {comment: rev, teammate_comment: None, question: None}

    again = plans.build(db, plan, version, approval=PERSON_IN_APP, now=clock.tick())

    assert not again["started"]
    assert db.pending_count(ROOT) == 1


def test_new_draft_pauses_and_tells_the_person(db, plan, clock, told):
    building(db, clock)

    got = plans.start_draft(db, plan, author="person", now=clock.tick())

    assert got["paused"] is True
    assert plans.phase(db, plan) == plans.P_PAUSED
    assert db.latest_plan_version(plan)["state"] == plans.V_PAUSED
    assert plans.holding(db, ROOT)["id"] == plan         # its queued work waits again
    notice = plans.pause_notice(db, ROOT)
    assert (notice["plan_id"], notice["version"], notice["ways_out"]) == (plan, 1, ["build_next", "discard_draft"])
    assert [i.kind for i in plans.paused_inbox_items(db, REPO)] == ["plan_paused"]
    assert any(kind == "plan.paused" for kind, _, _ in told["events"])     # the reader banner and chat line


@pytest.mark.variant("discarding the draft must resume the paused version without a new approval and never reuse "
                     "the discarded revision number")
def test_discard_draft_resumes_without_new_approval(db, plan, clock, tmp_path):
    db.conn.execute("UPDATE visuals SET repo_root=?", (str(tmp_path),))      # the kept copy is written there
    building(db, clock)
    plans.start_draft(db, plan, author="person", now=clock.tick())
    revise(db, clock, 2, "Presets per team.")
    visuals.keep(db, plan)
    assert "Presets per team." in visuals.kept_page(db, plan).read_text(encoding="utf-8")

    plans.discard_draft(db, plan, approval=PERSON_IN_APP, now=clock.tick())

    visuals.refresh_stale_kept(db)      # the daemon's pass
    assert "Presets per org." in visuals.kept_page(db, plan).read_text(encoding="utf-8")
    assert plans.phase(db, plan) == plans.P_BUILDING
    assert db.latest_plan_version(plan)["state"] == plans.V_BUILDING
    assert db.conn.execute("SELECT rev FROM plans WHERE id=?", (plan,)).fetchone()["rev"] == 1
    assert db.conn.execute("SELECT discarded_at FROM plan_revisions WHERE plan_id=? AND rev=2",
                           (plan,)).fetchone()["discarded_at"] == clock.now
    assert plans.pause_notice(db, ROOT) is None
    assert plans.holding(db, ROOT) is None
    with db.tx() as c:
        assert db.next_plan_rev(c, plan) == 3
    # A new draft over the discarded one is still one nobody has written in, so a sync takes the Library's text.
    plans.start_draft(db, plan, author="person", now=clock.tick())
    assert shared_docs._unwritten_draft(db, plans.get(db, plan), {"local_rev": 1})


@pytest.mark.variant("a draft the person discarded must not count as their edits: the supervisor's next revision, "
                     "read from the plan as it stands, was refused as stale for good")
def test_the_supervisor_can_revise_the_plan_after_a_sent_back_draft_is_discarded(db, plan, clock, tmp_path):
    from brindle import plan_docs

    db.conn.execute("UPDATE workspaces SET repo_root=?", (str(tmp_path),))      # the revision's page is written there
    building(db, clock)
    plans.start_draft(db, plan, author="person", now=clock.tick())
    plans.ask_for_approval(db, plan, 2, approval=PERSON_IN_APP, now=clock.tick())
    plans.approve_version(db, plan, 2, approval=PERSON_IN_APP, now=clock.tick())
    plans.start_draft(db, plan, author="person", now=clock.tick())
    plans.decide(db, plan, 3, False, None, None, "Rework the goal.", approval=PERSON_IN_APP)
    sent_back = plans.to_dto(db, plans.get(db, plan))
    revised = sent_back["updated_at"] - 1       # taken before the Library was asked; the draft changed meanwhile
    plans.discard_draft(db, plan, approval=PERSON_IN_APP, now=revised)
    back = plans.to_dto(db, plans.get(db, plan))
    # The reader takes the later of two replies by this: the discard goes back a revision, yet never in time.
    assert (back["rev"], sent_back["rev"]) == (2, 3) and back["updated_at"] >= sent_back["updated_at"]
    told = plan_docs.pending(db, plans.get(db, plan))[0]      # nor is the supervisor told of its edits
    assert [rev for rev in ("(r2)", "(r3)") if any(rev in line for line in told)] == ["(r2)"]

    got = plans.propose(db, db.get_agent(ROOT), "# Org presets\n\n## Goal\n\nPresets per team.", plan_id=plan, base="r2")

    assert (got["rev"], got["state"]) == (4, "open")


@pytest.mark.variant("Approve again on an approved version whose build never started (daemon stopped) must build it")
def test_approve_on_an_approved_version_whose_build_never_started_builds_it(db, plan, clock, monkeypatch):
    from brindle import tasks

    db.add_task(Task("t1", REPO, None, ROOT, "ws1", "developer", "Presets", "interactive", 1, None, None, None,
                     None, "pending", clock.now))
    released: list[str] = []
    monkeypatch.setattr(tasks, "start_in_background", released.append)
    # The daemon stopped between the approval and its build: version 1 approved, the plan still holding.
    plans.decide(db, plan, 1, True, approval=PERSON_IN_APP)
    assert released == [] and db.latest_plan_version(plan)["state"] == plans.V_APPROVED

    plans.decide(db, plan, 1, True, approval=PERSON_IN_APP, then_build=True)        # the app's Approve again

    assert db.latest_plan_version(plan)["state"] == plans.V_BUILDING
    assert released == ["t1"] and plans.holding(db, ROOT) is None


@pytest.mark.parametrize("failure", [RuntimeError("the daemon stopped"),
                                     ServiceError("gate_closed", "a reviewer asked for changes", 409)])
def test_a_held_approval_whose_build_failed_builds_on_the_next_pass(db, plan, clock, monkeypatch, failure):
    share_with_reviewer(db)
    plans.ask_for_approval(db, plan, 1, approval=PERSON_IN_APP, now=clock.tick())
    wanted = json.dumps({"rev": 1, "version": None, "picks": {}, "comments": [], "note": None, "attachments": None,
                         "build": True})
    with db.tx() as c:      # maya signs version 1, and the person's Approve is held for the Library
        c.execute("UPDATE plan_shares SET approve_wanted=?, review=json_set(review, '$.sign_offs',"
                  " json('[{\"sub\": \"maya\", \"rev\": 1, \"at\": 1}]')) WHERE plan_id=?", (wanted, plan))
    real = plans.build

    def fails_once(*a, **kw):
        monkeypatch.setattr(plans, "build", real)
        raise failure

    monkeypatch.setattr(plans, "build", fails_once)
    with pytest.raises(RuntimeError) if isinstance(failure, RuntimeError) else contextlib.nullcontext():
        plans.settle_held_approval(db, plan)
    assert db.latest_plan_version(plan)["state"] == plans.V_APPROVED       # approved, its build not started

    plans.settle_held_approval(db, plan)

    assert db.latest_plan_version(plan)["state"] == plans.V_BUILDING
    assert db.conn.execute("SELECT approve_wanted FROM plan_shares WHERE plan_id=?", (plan,)).fetchone()[0] is None


@pytest.mark.variant("a draft started after a discard was compared with the discarded text, showing changes nobody made")
def test_a_discarded_draft_stays_in_history_but_is_no_default_baseline(db, plan, clock):
    from brindle import plan_docs

    def compared(rev: int) -> tuple[int, int]:
        got = plan_docs.comparison(db, plan, str(rev))
        return got["revision"]["rev"], got["previous"]["rev"]

    def listed() -> tuple[list[int], list[int]]:
        events = plan_docs.timeline(db, plan)["events"]
        return ([e["rev"] for e in events if e["kind"] == "revision"],
                [r["rev"] for r in plan_docs.fields(db, plans.get(db, plan))["revisions"]])

    building(db, clock)
    plans.start_draft(db, plan, author="person", now=clock.tick())
    revise(db, clock, 2, "Presets per team.")
    revise(db, clock, 3, "Presets per org.")
    assert compared(3) == (3, 2)
    assert not any("discarded" in e for e in plan_docs.timeline(db, plan)["events"])

    assert listed() == ([3, 2, 1], [1, 2, 3])
    plans.discard_draft(db, plan, approval=PERSON_IN_APP, now=clock.tick())
    assert listed() == ([3, 2, 1], [1, 2, 3])       # back on revision 1, still listed once
    assert compared(3) == (3, 2) and compared(2) == (2, 1)
    plans.start_draft(db, plan, author="person", now=clock.tick())

    assert listed() == ([4, 3, 2, 1], [1, 2, 3, 4])
    assert compared(4) == (4, 1)        # the new draft, not edited yet
    revise(db, clock, 4, "Presets per repo.")
    revise(db, clock, 5, "Presets per branch.")
    assert compared(4) == (4, 1) and compared(5) == (5, 4)
    assert compared(2) == (2, 1) and compared(3) == (3, 2)      # a discarded revision opens as it did
    summaries = {e["rev"]: e.get("summary") for e in plan_docs.timeline(db, plan)["events"] if e["kind"] == "revision"}
    assert summaries[3] == [{"kind": "changed", "text": "Presets per org."}]
    assert summaries[4] == [{"kind": "changed", "text": "Presets per repo."}]
    for rev, word in ((2, "team."), (3, "org.")):       # asked for by number, each is still a baseline
        chosen = plan_docs.comparison(db, plan, "4", against=rev)
        assert (chosen["revision"]["rev"], chosen["previous"]["rev"]) == (4, rev)
        goal, = chosen["changes"]
        assert (goal["section"], goal["before"]["markdown"], goal["after"]["markdown"]) == (
            "goal", f"Presets per {word}", "Presets per repo.")
    assert {e["rev"]: e.get("discarded", False) for e in plan_docs.timeline(db, plan)["events"]
            if e["kind"] == "revision"} == {1: False, 2: True, 3: True, 4: False, 5: False}

    # A second discard, recorded at the very time of the first: the two drafts still aren't one.
    first = db.conn.execute("SELECT discarded_at FROM plan_revisions WHERE plan_id=? AND rev=3", (plan,)).fetchone()[0]
    assert plans.discard_draft(db, plan, approval=PERSON_IN_APP, now=first)["discarded"] == [4, 5]
    plans.start_draft(db, plan, author="person", now=clock.tick())
    baselines = {2: 1, 3: 2, 4: 1, 5: 4, 6: 1}
    assert {rev: compared(rev)[1] for rev in baselines} == baselines
    prefix = "Presets are shared across every repository and workspace in this organization. "
    revise(db, clock, 6, prefix + "Use a team policy. Allow three overrides.")
    assert {rev: compared(rev)[1] for rev in baselines} == baselines
    revise(db, clock, 7, prefix + "Use a repo policy. Allow four overrides.")
    latest = next(e for e in plan_docs.timeline(db, plan)["events"] if e["rev"] == 7)
    assert latest["summary"] == [{"kind": "changed", "text": "…Allow four overrides."}]
    extra = ["Share presets.", "Allow offline editing."]
    text = prefix + "Use a repo policy. Allow four overrides."
    revise(db, clock, 8, "\n".join([text, *extra]))
    revise(db, clock, 9, text)
    summaries = {e["rev"]: e.get("summary") for e in plan_docs.timeline(db, plan)["events"] if e["kind"] == "revision"}
    assert summaries[8] == [{"kind": "added", "text": line} for line in extra]
    assert summaries[9] == [{"kind": "removed", "text": line} for line in extra]
    revise(db, clock, 10, prefix + "Use a repo policy. Reject unsigned local edits immediately. Allow five overrides.")
    latest = next(e for e in plan_docs.timeline(db, plan)["events"] if e["rev"] == 10)
    assert latest["summary"][0]["text"].startswith("…Reject unsigned local edits")


def withdrawn_there(db) -> None:
    """The shared plan's version withdrawn in the Library, as a sync records it: no new revision here."""
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, review) VALUES (?, 'doc1', 'me', ?)",
                  (PID, json.dumps({"draft": {"frozen": None}})))
        c.execute("UPDATE plan_versions SET library_rev=7 WHERE plan_id=? AND state='asking'", (PID,))
        c.execute("INSERT INTO plan_history_events (plan_id, event_key, kind, actor, at)"
                  " VALUES (?, 'reopen:7', 'reopen', 'person', 1)", (PID,))
    assert plans.record_library_freeze(db, PID, "person") == "withdrawn"
    with db.tx() as c:      # the discards after it are local: no Library to ask
        c.execute("DELETE FROM plan_shares WHERE plan_id=?", (PID,))


def walk(db, clock, steps: str, tick: float = 60.0) -> None:
    """Take plan PID through ``steps``, its clock moving ``tick`` seconds at each."""
    from brindle import visual_offers

    for step in steps.split():
        rev, latest = plans.get(db, PID)["rev"], db.latest_plan_version(PID)
        now = clock.tick(tick)
        if step == "build":
            building(db, clock, rev)
        elif step == "ask":
            plans.ask_for_approval(db, PID, rev, approval=PERSON_IN_APP, now=now)
        elif step == "start":
            plans.start_draft(db, PID, author="person", now=now)
            revise(db, clock, rev := plans.get(db, PID)["rev"], f"Text {rev}.")
        elif step == "propose":     # the supervisor's revision, which starts a draft with no start_draft
            with db.tx() as c:
                visual_offers._grant(c, ROOT, "plan")
            plans.propose(db, db.get_agent(ROOT), "", plan_id=PID, base=f"r{rev}",
                          sections=[{"id": "goal", "title": "Goal", "markdown": f"Proposed after {rev}."}])
        elif step == "discard":
            plans.discard_draft(db, PID, approval=PERSON_IN_APP, now=now)
        elif step == "withdraw":
            plans.withdraw_ask(db, PID, latest["version"], by="person")
        else:
            assert step == "withdrawn-there"
            withdrawn_there(db)


def baselines(db) -> dict[int, int]:
    from brindle import plan_docs

    return {n: plan_docs.comparison(db, PID, str(n))["previous"]["rev"] for n in range(2, plans.get(db, PID)["rev"] + 1)}


def discards(db) -> dict[str, int]:
    return {r["event_key"]: r["rev"] for r in db.conn.execute(
        "SELECT event_key, rev FROM plan_history_events WHERE plan_id=? AND event_key LIKE 'discard:%'", (PID,))}


@pytest.mark.parametrize("tick", [pytest.param(0.0, id="one-time"), pytest.param(-60.0, id="clock-goes-back")])
@pytest.mark.parametrize("steps,recorded,expected", [
    pytest.param("ask propose discard propose discard start", {"discard:3": 1, "discard:4": 1},
                 {2: 1, 3: 1, 4: 1}, id="supervisor-revisions",
                 marks=pytest.mark.variant("a draft the supervisor began has no start event to name its version")),
    pytest.param("build start ask start discard start discard start withdraw", {"discard:4": 2, "discard:5": 2},
                 {2: 1, 3: 2, 4: 2, 5: 2, 6: 5}, id="withdrawn-after-discards",
                 marks=pytest.mark.variant("the version a discarded draft was opened on is gone")),
    pytest.param("build start ask start discard withdraw discard start", {"discard:4": 2, "discard:5": 1},
                 {2: 1, 3: 2, 4: 2, 5: 1}, id="withdrawn-between-discards",
                 marks=pytest.mark.variant("a withdrawal's own revision follows a discard, then is discarded")),
    pytest.param("build start ask start discard withdrawn-there discard start discard start",
                 {"discard:4": 1, "discard:5": 1}, {2: 1, 3: 2, 4: 1, 5: 1}, id="two-discards-one-next-revision",
                 marks=pytest.mark.variant("the second discard's record must replace the first's")),
])
def test_each_revision_compares_with_the_one_it_was_written_from(db, plan, clock, tmp_path, monkeypatch, steps,
                                                                 recorded, expected, tick):
    from brindle import plan_docs, visuals

    monkeypatch.setattr(visuals, "store_root", lambda repo_root: tmp_path / "visuals")     # propose writes its page
    walk(db, clock, steps, tick)
    assert discards(db) == recorded
    assert baselines(db) == expected
    assert {e["kind"] for e in plan_docs.timeline(db, plan)["events"]} <= {"revision", "sign_off", "reopen"}


@pytest.mark.variant("a draft started while the supervisor's revision was being made is the one it replaces")
def test_a_revision_replaces_the_draft_started_while_it_was_being_made(db, plan, clock, tmp_path, monkeypatch):
    from brindle import plan_docs, visual_offers, visuals

    monkeypatch.setattr(visuals, "store_root", lambda repo_root: tmp_path / "visuals")
    walk(db, clock, "ask start discard")        # revision 2 is discarded, revision 1 current again
    read = plans._revised_from

    def start_meanwhile(*args, **kwargs):       # propose has read revision 1 and hasn't taken the write lock
        got = read(*args, **kwargs)
        assert plans.start_draft(db, PID, author="person", now=clock.tick())["draft_rev"] == 3
        return got

    with db.tx() as c:
        visual_offers._grant(c, ROOT, "plan")
    with monkeypatch.context() as patched:
        patched.setattr(plans, "_revised_from", start_meanwhile)
        plans.propose(db, db.get_agent(ROOT), "", title="A new name", plan_id=PID, base="r1",
                      sections=[{"id": "goal", "title": "Goal", "markdown": "The supervisor's text."}])

    assert plans.get(db, PID)["rev"] == 4
    started = plan_docs.revision(db, PID, 3)        # stored, as the person opened it: the version's text and name
    assert (started["author"], started["source"], started["markdown"], started["title"]) == (
        "person", "draft", plan_docs.revision(db, PID, 1)["markdown"], "Org presets")
    assert plan_docs.revision(db, PID, 4)["title"] == "A new name"
    assert baselines(db) == {2: 1, 3: 1, 4: 3}
    walk(db, clock, "discard start")
    assert discards(db) == {"discard:3": 1, "discard:5": 1}
    assert baselines(db) == {2: 1, 3: 1, 4: 3, 5: 1}        # never the other discarded draft, revision 2


@pytest.mark.variant("discards made before their records were kept")
def test_a_discard_with_no_record_keeps_the_baselines_it_had(db, plan, clock):
    walk(db, clock, "build start discard start discard start")
    with db.tx() as c:
        c.execute("DELETE FROM plan_history_events WHERE event_key LIKE 'discard:%'")
    assert baselines(db) == {2: 1, 3: 1, 4: 1}      # from the version each draft was opened on
    with db.tx() as c:
        c.execute("DELETE FROM plan_history_events WHERE kind='draft'")
    assert baselines(db) == {2: 1, 3: 2, 4: 1}      # the revision before, never a discarded one for a kept one


@pytest.mark.parametrize("fails", [
    pytest.param("brindle.plan_docs.record_discard", id="the-record"),
    pytest.param("brindle.plans._link_queued_milestones", id="after-the-record",
                 marks=pytest.mark.variant("a failure once both are written undoes both")),
])
def test_a_discard_and_its_record_are_kept_or_undone_together(db, plan, clock, monkeypatch, fails):
    def state():
        return [[tuple(r) for r in db.conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in ("plans", "plan_revisions", "plan_versions", "plan_history_events")]

    def fail(*args, **kwargs):
        raise RuntimeError("stopped")

    walk(db, clock, "build start")
    before = state()
    with monkeypatch.context() as patched, pytest.raises(RuntimeError, match="stopped"):
        patched.setattr(fails, fail)
        plans.discard_draft(db, plan, approval=PERSON_IN_APP, now=clock.tick())
    assert state() == before and not discards(db)
    walk(db, clock, "discard")
    assert discards(db) == {"discard:3": 1}


def test_discard_draft_is_the_persons_alone(db, plan, clock):
    building(db, clock)
    plans.start_draft(db, plan, author="person", now=clock.tick())

    with pytest.raises(ServiceError) as refused:
        plans.discard_draft(db, plan, approval=None, now=clock.tick())

    assert refused.value.code == "forbidden"
    assert plans.phase(db, plan) == plans.P_PAUSED


def test_a_second_start_or_discard_respects_the_first(db, plan, clock):
    plans.ask_for_approval(db, plan, 1, approval=PERSON_IN_APP, now=clock.tick())
    first = plans.start_draft(db, plan, author="person", now=clock.tick())

    again = plans.start_draft(db, plan, author="person", now=clock.tick())     # another window's click

    assert again["draft_rev"] == first["draft_rev"] == 2
    with db.tx() as c:
        assert db.next_plan_rev(c, plan) == 3
    plans.discard_draft(db, plan, approval=PERSON_IN_APP, now=clock.tick())
    with pytest.raises(ServiceError) as refused:
        plans.discard_draft(db, plan, approval=PERSON_IN_APP, now=clock.tick())
    assert refused.value.code == "no_draft"
    assert plans.phase(db, plan) == plans.P_ASKING


@pytest.mark.variant("building the next version must end the pause: archive the paused version, clear its "
                     "notice and release the held work")
def test_build_next_version_resumes_and_archives_the_paused_one(db, plan, clock):
    building(db, clock)
    plans.start_draft(db, plan, author="person", now=clock.tick())
    revise(db, clock, 2, "Presets per team.")

    v2 = plans.ask_for_approval(db, plan, 2, approval=PERSON_IN_APP, now=clock.tick())["version"]
    assert plans.phase(db, plan) == plans.P_ASKING        # version 1 stays paused while version 2 is asked
    plans.approve_version(db, plan, v2, approval=PERSON_IN_APP, now=clock.tick())
    plans.build(db, plan, v2, approval=PERSON_IN_APP, now=clock.tick())

    states = {v["version"]: v["state"] for v in db.plan_versions(plan)}
    assert states == {1: plans.V_ARCHIVED, 2: plans.V_BUILDING}
    assert plans.pause_notice(db, ROOT) is None
    assert plans.holding(db, ROOT) is None


def test_a_teammates_approval_notifies_the_author_once_per_version_and_approver(db, parts, backend, monkeypatch):  # noqa: F811
    """The sign-off a teammate makes on the author's version arrives by the Library sync and is one
    Inbox item naming the version and the approver; syncing again adds none, the author's own approval
    is none, and the item stays (it is the person's to dismiss) once the version is building and the
    Library no longer lists the sign-off."""
    from brindle.pro import analysis_docs as ad

    pid, _, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    lib = VersionedLibrary(backend, newer=True)
    asking(db, pid, lib, net, [{"sub": "u_a"}])
    author = "user_1"       # the signed-in account the share is owned by
    # Count an earlier withdrawal on the Library only. Its current approval is
    # numbered 2 there and 1 in this plan's existing local version history.
    lib.versions.insert(0, {"rev": 1, "state": "withdrawn"})

    def notices():
        return [(i.plan_version, i.from_person.sub, i.visual_id, i.kind)
                for i in plans.approval_inbox_items(db, None, author)]

    # The Library feed's "1 of 2 signed off" rows: this plan's document and somebody's other one.
    from brindle import inbox_team
    from brindle.service import inbox
    from brindle.service.dto import InboxItemDTO

    doc = db.conn.execute("SELECT doc_id FROM plan_shares WHERE plan_id=?", (pid,)).fetchone()[0]
    monkeypatch.setattr(inbox_team, "items", lambda sub, db=None: [InboxItemDTO(kind=inbox_team.PROGRESS, reason="", doc=d)
                                                          for d in (doc, "another_doc")])

    def progress():
        told = {i.doc for i in plans.approval_inbox_items(db, None, author)}
        return [i.doc for i in inbox._team_items(db, author, told)]

    lib.sign_offs.append({"rev": 2, "sub": author, "at": 8.0})      # the author's own approval
    shared_docs.sync(db, pid, **net)
    assert notices() == []
    assert progress() == [doc, "another_doc"]

    lib.sign_offs.append({"rev": 2, "sub": "u_a", "at": 9.0})
    shared_docs.sync(db, pid, **net)
    assert notices() == [(1, "u_a", pid, "plan_approved")]
    assert progress() == ["another_doc"]        # the notice says it; the feed's row would say it twice
    # While the plan's "Signed off" card shows, it stands for the approval that made the plan ready.
    told = plans.approval_inbox_items(db, None, author)
    assert told[0].request_id == "1:u_a"
    ready = InboxItemDTO(kind=inbox_team.SIGNED, reason="", doc=doc)
    assert inbox._not_the_final(told, [ready]) == []
    assert inbox._not_the_final(told, []) == told
    shared_docs.sync(db, pid, **net)
    assert notices() == [(1, "u_a", pid, "plan_approved")]
    assert plans.approval_inbox_items(db, None, "someone_else") == []       # nobody else's plan

    lib.sign_offs[:] = [s for s in lib.sign_offs if s["sub"] != "u_a"]      # withdrawn at the Library
    shared_docs.sync(db, pid, **net)
    db.conn.execute("UPDATE plan_versions SET state=? WHERE plan_id=?", (plans.V_BUILDING, pid))
    assert notices() == [(1, "u_a", pid, "plan_approved")]


def test_plan_flow_end_to_end_keeps_one_library_row(db, plan, clock, library):
    first = shared_docs.save_private(db, plan, now=clock.now)      # a draft is saved, private
    building(db, clock)
    plans.start_draft(db, plan, author="person", now=clock.tick())
    revise(db, clock, 2, "Presets per team.")
    v2 = plans.ask_for_approval(db, plan, 2, approval=PERSON_IN_APP, now=clock.tick())["version"]
    plans.approve_version(db, plan, v2, approval=PERSON_IN_APP, now=clock.tick())
    plans.build(db, plan, v2, approval=PERSON_IN_APP, now=clock.tick())
    last = shared_docs.save_private(db, plan, now=clock.tick())

    assert first == last and list(library.docs) == [first]
    assert library.docs[first]["scope"]["kind"] == "user"
    from brindle import plan_docs

    listed = plan_docs._version_summaries(plans.get(db, plan), db.plan_versions(plan))
    assert [(v["version"], v["state"], v.get("latest", False)) for v in listed] == [
        (2, plans.V_BUILDING, True), (1, plans.V_ARCHIVED, False)]
    assert plan_docs.version_dto(db, plan, 1)["markdown"] == "## Goal\n\nPresets per org."
