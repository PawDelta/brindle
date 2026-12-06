"""Plan drafts and versions (docs/design/plan-versions.md): a plan is a quiet Draft
until the person asks for approval, which freezes Version N; approval never carries
to a later version; Build is the person's action on the latest version only; a new
draft while version N builds pauses it, and the person either builds N+1 or discards
the draft and N resumes.

Each test is one worker's part of the design, written before the code: it is
strict-xfail until its stubs (plans / plan_docs / db, "drafts and versions") are
implemented, and the worker who writes a part takes its mark off."""

import json

import pytest

from brindle import bus, plans
from brindle.approval_sources import PERSON_IN_APP
from brindle.db import DB, Agent, Workspace
from brindle.pro import analysis_docs, shared_docs
from brindle.service.errors import ServiceError

# How a part not yet written fails: its stub, or what it asserts.
UNWRITTEN = (NotImplementedError, AssertionError)
unwritten = pytest.mark.xfail(raises=UNWRITTEN, strict=True, reason="plan versions: not written yet")

PID = "v_00000000000a"
ROOT = "boss"
REPO = "/repo"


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
        add = ("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, decision, created_at,"
               " updated_at) VALUES (?, 'boss', ?, '', '[]', '[]', ?, ?, 1, 9)")
        c.execute(add, ("built", 3, "approved", json.dumps({"rev": 3, "at": 5})))
        c.execute(add, ("frozen", 4, "open", None))
        c.execute(add, ("writing", 1, "open", None))
        # The frozen plan's local r4 is the Library's r2.
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev, local_rev, review)"
                  " VALUES ('frozen', 'doc1', 'me', 2, 4, ?)", (json.dumps({"draft": {"frozen": 2}}),))
    old.conn.close()

    db = DB(path)

    def versions(plan_id):
        return [(v["version"], v["rev"], v["state"], v["asked_at"], v["built_at"], v["library_rev"])
                for v in db.plan_versions(plan_id)]

    assert versions("built") == [(1, 3, "building", 5, 5, None)]
    assert versions("frozen") == [(1, 4, "asking", 9, None, 2)]
    assert versions("writing") == []
    assert db.conn.execute("SELECT library_doc_id FROM plans WHERE id='frozen'").fetchone()[0] == "doc1"
    db.conn.close()


@unwritten
def test_draft_is_quiet_no_reviewer_told_and_no_gate(db, plan, clock, told):
    share_with_reviewer(db)
    revise(db, clock, 2, "Presets per org, kept in one file.")

    assert plans.is_quiet(db, plan)
    assert plans.phase(db, plan) == plans.P_DRAFT
    assert plans.version_gate(db, plan, 1) is None
    assert told["asked"] == []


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


@unwritten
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

    assert plans.version_gate(db, plan, v2)["signed"] == 0
    with pytest.raises(ServiceError) as refused:
        plans.build(db, plan, v2, approval=PERSON_IN_APP, now=clock.tick())
    assert refused.value.code == "not_approved"


@unwritten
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


@unwritten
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


@unwritten
def test_discard_draft_resumes_without_new_approval(db, plan, clock):
    building(db, clock)
    plans.start_draft(db, plan, author="person", now=clock.tick())
    revise(db, clock, 2, "Presets per team.")

    plans.discard_draft(db, plan, approval=PERSON_IN_APP, now=clock.tick())

    assert plans.phase(db, plan) == plans.P_BUILDING
    assert db.latest_plan_version(plan)["state"] == plans.V_BUILDING
    assert db.conn.execute("SELECT rev FROM plans WHERE id=?", (plan,)).fetchone()["rev"] == 1
    assert db.conn.execute("SELECT discarded_at FROM plan_revisions WHERE plan_id=? AND rev=2",
                           (plan,)).fetchone()["discarded_at"] == clock.now
    assert plans.pause_notice(db, ROOT) is None
    assert plans.holding(db, ROOT) is None
    with db.tx() as c:
        assert db.next_plan_rev(c, plan) == 3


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


@unwritten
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


@unwritten
def test_plan_flow_end_to_end_keeps_one_library_row(db, plan, clock, library):
    first = plans.save_to_library(db, plan, now=clock.now)      # a draft is saved, private
    building(db, clock)
    plans.start_draft(db, plan, author="person", now=clock.tick())
    revise(db, clock, 2, "Presets per team.")
    v2 = plans.ask_for_approval(db, plan, 2, approval=PERSON_IN_APP, now=clock.tick())["version"]
    plans.approve_version(db, plan, v2, approval=PERSON_IN_APP, now=clock.tick())
    plans.build(db, plan, v2, approval=PERSON_IN_APP, now=clock.tick())
    last = plans.save_to_library(db, plan, now=clock.tick())

    assert first == last and list(library.docs) == [first]
    assert library.docs[first]["scope"]["kind"] == "user"
    from brindle import plan_docs

    listed = plan_docs.versions_dto(db, plan)
    assert [(v["version"], v["state"], v.get("latest", False)) for v in listed] == [
        (2, plans.V_BUILDING, True), (1, plans.V_ARCHIVED, False)]
    assert plan_docs.version_dto(db, plan, 1)["markdown"] == "## Goal\n\nPresets per org."
