"""Every plan is saved to its one Library document, private until shared
(docs/design/plan-versions.md, P8): shared_docs.save_private, the background pass
that makes owed saves (shared_docs.sync_open), and a share opening that same
document."""

import json
from types import SimpleNamespace

import pytest

from brindle import plan_docs, plan_ownership, plans
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon import library_listings
from brindle.db import Agent, Workspace
from brindle.pro import analysis_docs, auth, local_library, shared_docs
from brindle.service.errors import ServiceError

ROOT = "boss"
REPO = "/repo"
NOW = 1_000_000.0


class Library:
    """The Library's Bearer endpoints as analysis_docs._call reaches them. ``down``: every
    call raises it; ``lookup_status``: what listing the person's documents answers."""

    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.down: Exception | None = None
        self.lookup_status = 200
        self.legacy = False
        self.conflict = False
        self.draft_refusal = None
        self.lose_reply: bool | BaseException = False   # the next save lands, but its answer never arrives

    def landed(self, answer: dict) -> tuple[int, dict]:
        lost, self.lose_reply = self.lose_reply, False
        if isinstance(lost, BaseException):
            raise lost
        if lost:
            raise auth.TransportError("the connection closed before the answer")
        return 200, answer

    def view(self, doc: dict) -> dict:
        active = doc.get("active") or []
        if self.legacy:                         # an older Library lists no versions
            return {**(doc["heads"][-1] if doc["heads"] else {}), "rev": len(doc["heads"])}
        return {**(doc["heads"][-1] if doc["heads"] else {}), "rev": len(doc["heads"]),
                "latest_version": active[-1] if active else None,
                "versions": [{"version": n, "rev": rev, "state": "asking" if n in active else "withdrawn"}
                             for rev, n in enumerate(doc.get("versions", []), 1) if n is not None]}

    def __call__(self, method, path, body=None, *, client=None, store=None, expect=None, keys=None):
        if self.down is not None:
            raise self.down
        self.calls.append((method, path.split("?")[0]))
        if method == "POST" and path == "/analysis-docs":
            if self.legacy and "plan_version" in body["design"]:
                return 422, {"error": "invalid_request", "fields": ["design"]}
            doc_id = f"doc{len(self.docs) + 1}"
            self.docs[doc_id] = {"scope": body["scope"], "source": body["source"], "heads": [body["design"]],
                                 "scopes": [], "versions": [body["design"].get("plan_version")],
                                 "active": [body["design"]["plan_version"]] if "plan_version" in body["design"] else []}
            return self.landed({"id": doc_id, "version": 1})
        if method == "GET" and path.startswith("/analysis-docs?"):
            listed = [{"doc_id": d, "source": doc["source"], "created_at": n} for n, (d, doc) in enumerate(self.docs.items())]
            return self.lookup_status, {"docs": listed} if self.lookup_status == 200 else {"error": "unavailable"}
        doc = self.docs[path.split("/")[2]]
        if method == "POST" and path.endswith("/design/revisions"):
            if self.draft_refusal:
                return 409, {"error": self.draft_refusal}
            number = body.get("plan_version")
            if self.conflict or (number is not None and number <= max(filter(None, doc.get("versions", [])), default=0)):
                return 409, {"error": "stale_plan_version"}
            if self.legacy and "plan_version" in body:
                return 422, {"error": "invalid_request", "fields": ["<unknown>"]}
            if "withdraw_plan_version" in body:
                if not doc["active"] or doc["active"][-1] != body["withdraw_plan_version"]:
                    return 409, {"error": "stale_plan_version"}
                if self.legacy:
                    return 422, {"error": "invalid_request", "fields": ["withdraw_plan_version"]}
            if body["rev"] != len(doc["heads"]):
                return 409, {"error": "stale", "rev": len(doc["heads"])}
            if "withdraw_plan_version" in body:
                doc["active"].pop()
            if number is not None:
                doc.setdefault("active", []).append(number)
            doc["heads"].append({k: v for k, v in body.items() if k != "rev"})
            doc.setdefault("versions", []).append(number)
            return self.landed(self.view(doc))
        if method == "GET" and path.endswith("/design"):
            return 200, self.view(doc)
        if method == "POST" and path.endswith("/share"):
            doc["scopes"].append(body["scope"])
            return 200, {}
        return 200, {}

    def text(self, doc_id: str) -> str:
        return self.docs[doc_id]["heads"][-1]["sections"][0]["markdown"]


@pytest.fixture
def library(monkeypatch):
    fake = Library()
    fake.account = SimpleNamespace(sub="me", org_id="org_1", in_grace=False,
                                   features=frozenset((analysis_docs.FEATURE, shared_docs.TEAM_FEATURE)))

    def entitlement(store=None):
        if fake.account is None:
            raise analysis_docs.NotEntitled("The Library is unavailable on your current plan.")
        return fake.account

    monkeypatch.setattr(analysis_docs, "_call", fake)
    # One signed-in session, as the daemon pins it for a Library listing (library_listings._ListingIdentity).
    signed_in = SimpleNamespace(base="https://library.test"), SimpleNamespace(load=lambda: {})
    monkeypatch.setattr(analysis_docs, "_session", lambda client=None, store=None: signed_in)
    monkeypatch.setattr(analysis_docs, "require_entitlement", entitlement)
    monkeypatch.setattr(library_listings._ListingIdentity, "owns", lambda self, record: fake.account is not None)
    monkeypatch.setattr(shared_docs, "library_location", lambda client=None, store=None: local_library.SERVER)
    return fake


@pytest.fixture
def session(db, monkeypatch):
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    db.add_workspace(Workspace("ws1", REPO, "main", "main", "main", None, REPO, None, "brindle-ws1", NOW))
    db.add_agent(Agent(ROOT, "ws1", "supervisor", "claude", None, "interactive", "idle", "%1", None, NOW, headless=1))
    return ROOT


def new_plan(db, pid: str, text: str) -> str:
    """An open draft at r1, as propose_plan leaves it."""
    with db.tx() as c:
        c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, options, created_at,"
                  " updated_at) VALUES (?,?,?,?, 'plan', 'Org presets', 1, '[]', ?, ?)", (pid, ROOT, REPO, ROOT, NOW, NOW))
        c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at)"
                  " VALUES (?,?,0,'', '[]', '[]', 'open', ?, ?)", (pid, ROOT, NOW, NOW))
    revise(db, pid, 1, text)
    return pid


def revise(db, pid: str, rev: int, text: str) -> None:
    with db.tx() as c:
        c.execute("INSERT INTO plan_revisions (plan_id, rev, author, source, lede, sections, markdown, decisions,"
                  " split, ask, changed, created_at) VALUES (?,?, 'supervisor', 'proposal', '', ?, ?, '[]', '[]',"
                  " NULL, '[\"goal\"]', ?)",
                  (pid, rev, json.dumps([{"id": "goal", "title": "Goal", "kind": "markdown", "markdown": text}]),
                   f"## Goal\n\n{text}", NOW))
        c.execute("UPDATE plans SET rev=?, markdown=? WHERE id=?", (rev, f"## Goal\n\n{text}", pid))


def doc_of(db, pid: str) -> str | None:
    return db.conn.execute("SELECT library_doc_id FROM plans WHERE id=?", (pid,)).fetchone()[0]


@pytest.mark.variant("Private save and direct share select the number separately. Both must save V10 at r11 as V10.")
@pytest.mark.parametrize("direct_share", [False, True, "newer_draft"])
def test_first_save_keeps_local_approval_number(db, session, library, direct_share):
    pid = new_plan(db, "v_00000000000a", "Draft")
    for rev in range(2, 12):
        revise(db, pid, rev, f"Proposal {rev}")
        plans.ask_for_approval(db, pid, rev, approval=PERSON_IN_APP, now=NOW + rev)

    if direct_share == "newer_draft":
        plans.start_draft(db, pid, author="person", now=NOW + 12)
        revise(db, pid, 13, "Later draft")
    if direct_share:
        shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 12)
    else:
        shared_docs.save_private(db, pid, now=NOW + 12)
    [doc] = library.docs.values()
    assert doc["versions"] == [10]
    assert doc["heads"][0]["sections"][0]["markdown"] == "Proposal 11"
    if not direct_share:
        revise(db, pid, 12, "Next proposal")
        plans.ask_for_approval(db, pid, 12, approval=PERSON_IN_APP, now=NOW + 13)
        shared_docs.save_private(db, pid, now=NOW + 14)
        assert doc["versions"] == [10, 11]


@pytest.mark.parametrize("upgraded", [
    pytest.param(False, marks=pytest.mark.variant("a Library still on the old protocol must allow offline private history after sharing")),
    pytest.param(True, marks=pytest.mark.variant("a share after upgrade must deliver the previously refused number")),
])
def test_older_library_still_saves_without_local_approval_number(db, session, library, upgraded):
    library.legacy = True
    pid = new_plan(db, "v_00000000000a", "Draft")
    for rev in (2, 3):
        revise(db, pid, rev, f"Proposal {rev}")
        with db.tx() as c:
            c.execute("UPDATE plan_revisions SET decisions=? WHERE plan_id=? AND rev=?",
                      (json.dumps([{"id": "cache", "title": "Cache", "section": "goal", "options": []}]), pid, rev))
        plans.ask_for_approval(db, pid, rev, approval=PERSON_IN_APP, now=NOW + rev)
        assert shared_docs.save_private(db, pid, now=NOW + rev)
    [doc] = library.docs.values()
    assert [head["sections"][0]["markdown"] for head in doc["heads"]] == ["Proposal 2", "Proposal 3"]
    assert all(head["decisions"][0]["section"] == "goal" for head in doc["heads"])
    assert shared_docs.save_owed(db, now=NOW + 4) == 0
    if upgraded:
        library.legacy = False
        shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 5)
        assert doc["active"] == [2]
        return
    plans.withdraw_ask(db, pid, 2, by="person")
    assert shared_docs.save_owed(db, now=NOW + 5) == 1
    shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 6)
    shared_docs._remember(db, pid, {"rev": 3, "reviewers": [], "policy_reviewers": []})
    library.down = auth.TransportError("offline")
    assert plan_docs.version_dto(db, pid, 1)["sections"][0]["markdown"] == "Proposal 2"


@pytest.mark.variant("Freezing an already saved draft changes only its approval number, so a revision-only check skips it.")
def test_draft_then_local_approval_number_on_the_same_revision(db, session, library):
    pid = new_plan(db, "v_00000000000a", "Draft")
    doc = library.docs[shared_docs.save_private(db, pid, now=NOW)]
    assert "plan_version" not in doc["heads"][0]
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW + 1)
    assert plan_ownership.saved_rev(db, pid) is None
    assert shared_docs.save_owed(db, now=NOW + 2) == 1
    assert plan_ownership.saved_rev(db, pid) == len(doc["heads"])
    assert doc["heads"][-1]["plan_version"] == 1
    assert shared_docs.save_owed(db, now=NOW + 3) == 0
    plans.withdraw_ask(db, pid, 1, by="person")
    assert shared_docs.save_owed(db, now=NOW + 4) == 1
    assert not doc["active"]


@pytest.mark.variant("the newer version is approved while the upload is in flight, after the save has claimed its target")
def test_share_waits_for_pending_local_approval_number(db, session, library, monkeypatch):
    pid = new_plan(db, "v_00000000000a", "Draft")
    saved = shared_docs.save_private(db, pid, now=NOW)
    for rev in (2, 3):
        revise(db, pid, rev, f"Proposal {rev}")
        plans.ask_for_approval(db, pid, rev, approval=PERSON_IN_APP, now=NOW + rev)
    scope = {"kind": "group", "id": "t_1"}
    library.conflict = True
    with pytest.raises(shared_docs.CreateInFlight):
        shared_docs.share(db, pid, scope, now=NOW + 4)
    assert not library.docs[saved]["scopes"]
    assert shared_docs.link(db, pid) is None
    library.conflict = False

    def during_save(method, path, *args, **kwargs):
        result = library(method, path, *args, **kwargs)
        if path.endswith("/design/revisions"):
            revise(db, pid, 4, "Proposal 4")
            plans.ask_for_approval(db, pid, 4, approval=PERSON_IN_APP, now=NOW + 5)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(analysis_docs, "_call", during_save)
        with pytest.raises(shared_docs.CreateInFlight):
            shared_docs.share(db, pid, scope, now=NOW + 5)
    assert not library.docs[saved]["scopes"]
    assert shared_docs.link(db, pid) is None
    monkeypatch.setattr(shared_docs, "library_location", lambda client=None, store=None: local_library.LOCAL)
    assert shared_docs.save_owed(db, now=NOW + 6) == 0
    shared_docs.share(db, pid, scope, now=NOW + 6)
    assert library.docs[saved]["scopes"] == [scope]
    assert [head.get("plan_version") for head in library.docs[saved]["heads"]] == [None, 2, 3]
    assert library.text(saved) == "Proposal 4"


@pytest.mark.variant("A Library may accept approval numbers but reject withdrawals. Only then restore text alone.")
@pytest.mark.parametrize("legacy", [False, True])
def test_withdrawn_local_approval_number_restores_earlier_text(db, session, library, legacy):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    saved = shared_docs.save_private(db, pid, now=NOW)
    revise(db, pid, 2, "Second")
    plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=NOW + 1)
    assert shared_docs.save_private(db, pid, now=NOW + 1) == saved
    library.legacy = legacy
    plans.withdraw_ask(db, pid, 2, by="person")
    assert shared_docs.save_owed(db, now=NOW + 2) == 1
    assert library.text(saved) == "First"
    assert library.docs[saved]["versions"] == [1, 2, None]
    assert library.docs[saved]["active"] == ([1, 2] if legacy else [1])
    assert shared_docs.save_owed(db, now=NOW + 3) == 0
    if legacy:                      # a withdrawal and a new number in one save are both refused: the text still lands
        for n in (3, 4):
            rev = db.conn.execute("SELECT rev FROM plans WHERE id=?", (pid,)).fetchone()[0]
            assert plans.ask_for_approval(db, pid, rev, approval=PERSON_IN_APP, now=NOW + n)["version"] == n
            assert shared_docs.save_owed(db, now=NOW + n) == 1
            if n == 3:
                plans.withdraw_ask(db, pid, 3, by="person")
        assert library.text(saved) == "Second" and library.docs[saved]["active"] == [1, 2]
    shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 5)
    assert shared_docs.link(db, pid)["doc_id"] == saved


@pytest.mark.variant("A create is found by lookup, a revision by its number, a withdrawal by the number that is gone.")
@pytest.mark.parametrize("lost", ["create", "revision", "withdrawal"])
def test_share_after_a_save_landed_but_its_reply_was_lost(db, session, library, lost):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    if lost != "create":
        shared_docs.save_private(db, pid, now=NOW)
        revise(db, pid, 2, "Second")
        plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=NOW + 1)
    if lost == "withdrawal":
        shared_docs.save_private(db, pid, now=NOW + 1)
        plans.withdraw_ask(db, pid, 2, by="person")
    library.lose_reply = True
    assert shared_docs.save_private(db, pid, now=NOW + 2) is None
    [(saved, doc)] = library.docs.items()
    heads = list(doc["heads"])

    scope = {"kind": "group", "id": "t_1"}
    shared_docs.share(db, pid, scope, now=NOW + 3 + shared_docs.CLAIM_FOR)

    assert list(library.docs) == [saved] and doc["scopes"] == [scope]
    assert doc["heads"] == heads                        # settled on what landed, not sent again
    assert shared_docs.link(db, pid)["remote_rev"] == len(heads)
    assert shared_docs._saved(db, pid)["accepted_version"] == (2 if lost == "revision" else 1)


@pytest.mark.variant("The Library may have numbered a shared freeze as here, otherwise, or hold someone else's text.")
@pytest.mark.parametrize("number,mapped,text", [(2, False, "Second"), (4, True, "Second"), (4, False, "Second"),
                                                (4, True, "Edited there")])
def test_saving_a_version_frozen_while_the_plan_was_shared(db, session, library, number, mapped, text):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    saved = shared_docs.save_private(db, pid, now=NOW)
    shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW)
    doc = library.docs[saved]
    revise(db, pid, 2, "Second")
    frozen = shared_docs._content(plan_docs.revision(db, pid, 2))
    frozen["sections"][0]["markdown"] = text
    doc["heads"].append(frozen)
    doc["versions"].append(number)
    doc["active"].append(number)
    plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=NOW + 1)
    with db.tx() as c:
        c.execute("UPDATE plan_versions SET library_rev=? WHERE plan_id=? AND version=2", (2 if mapped else None, pid))
        shared_docs.drop_share(c, c.execute("SELECT * FROM plan_shares WHERE plan_id=?", (pid,)).fetchone())
        c.execute("DELETE FROM plan_unshares")          # the pass took it back from the team

    held = text == "Second" and (mapped or number == 2)
    for at in (NOW + 2, NOW + 3):                       # a second try reads the head again: the same answer
        assert shared_docs.save_private(db, pid, now=at) == (saved if held else None)
    assert len(doc["heads"]) == 2 and library.text(saved) == text
    if not held:
        with pytest.raises(ServiceError) as conflict:       # waiting can't settle it: not reported as under way
            shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 4)
        assert (conflict.value.code, conflict.value.http_status) == ("version_conflict", 409)
        assert shared_docs.link(db, pid) is None
    if held:
        assert shared_docs._saved(db, pid)["accepted_version"] == number
        revise(db, pid, 3, "Third")
        plans.ask_for_approval(db, pid, 3, approval=PERSON_IN_APP, now=NOW + 4)
        assert shared_docs.save_private(db, pid, now=NOW + 5) == saved
        assert doc["versions"] == doc["active"] == [1, number, number + 1]     # 2 still stands here: not withdrawn
        if number != 2:                 # its text is known, but the Library's own 2 could be another
            shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 6)
            library.down = auth.TransportError("no route to the Library")
            with pytest.raises(ServiceError):
                plan_docs.version_dto(db, pid, 2)


@pytest.mark.variant("The Library's 2 is this plan's own 2 under a later draft: no conflict, and its number isn't sent again.")
def test_a_version_frozen_under_a_later_shared_draft_is_shared_again(db, session, library):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    saved = shared_docs.save_private(db, pid, now=NOW)
    scope = {"kind": "group", "id": "t_1"}
    shared_docs.share(db, pid, scope, now=NOW)
    doc = library.docs[saved]
    revise(db, pid, 2, "Second")
    plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=NOW + 1)
    frozen = shared_docs._content(plan_docs.revision(db, pid, 2))
    doc["heads"] += [frozen, {**frozen, "sections": [{**frozen["sections"][0], "markdown": "Later draft"}]}]
    doc["versions"] += [2, None]
    doc["active"].append(2)
    with db.tx() as c:
        c.execute("UPDATE plan_versions SET library_rev=2 WHERE plan_id=? AND version=2", (pid,))
        shared_docs.drop_share(c, c.execute("SELECT * FROM plan_shares WHERE plan_id=?", (pid,)).fetchone())
        c.execute("DELETE FROM plan_unshares")

    assert [shared_docs.save_owed(db, now=NOW + n) for n in (2, 3)] == [0, 1]      # the head moved: read, then saved
    shared_docs.share(db, pid, scope, now=NOW + 4)
    assert library.text(saved) == "Second"
    assert (doc["versions"], doc["active"]) == ([1, 2, None, None], [1, 2])


@pytest.mark.parametrize("refusal", [pytest.param(
    "live_draft", marks=pytest.mark.variant("A live draft must surface its own conflict on reshare.")), pytest.param(
    "frozen", marks=pytest.mark.variant("A frozen draft has its own actionable conflict."))])
def test_reshare_preserves_edits_when_library_refuses_a_live_draft(db, session, library, refusal):
    pid = new_plan(db, "v_00000000000a", "First")
    saved = shared_docs.save_private(db, pid, now=NOW)
    scope = {"kind": "group", "id": "t_1"}
    shared_docs.share(db, pid, scope, now=NOW)
    with db.tx() as c:
        shared_docs.drop_share(c, c.execute("SELECT * FROM plan_shares WHERE plan_id=?", (pid,)).fetchone())
    revise(db, pid, 2, "Edited")
    with pytest.raises(shared_docs.CreateInFlight):
        shared_docs.share(db, pid, scope, now=NOW + 1)
    assert library.text(saved) == "First"
    with db.tx() as c:
        c.execute("DELETE FROM plan_unshares")
    library.docs[saved]["scopes"].clear()
    library.draft_refusal = refusal
    with pytest.raises(ServiceError) as conflict:
        shared_docs.share(db, pid, scope, now=NOW + 2)
    assert (conflict.value.code, conflict.value.http_status) == (refusal, 409)
    assert plan_docs.revision(db, pid)["sections"][0]["markdown"] == "Edited"
    assert library.text(saved) == "First" and library.docs[saved]["scopes"] == []
    assert shared_docs.link(db, pid) is None


@pytest.mark.parametrize("history", [
    pytest.param("saved", marks=pytest.mark.variant("each answered save knows the Library revision of its version")),
    pytest.param("reply lost", marks=pytest.mark.variant("a save settled from the head must be known like an answered one")),
    pytest.param("intermediate reply lost", marks=pytest.mark.variant("an intermediate numbered save remains known when a later ask is saved")),
    pytest.param("restored", marks=pytest.mark.variant("version 1's text is also a later head, which has no number")),
    pytest.param("shared again", marks=pytest.mark.variant("ending the first share must not forget the document's history")),
])
def test_the_authors_own_versions_open_offline_after_sharing(db, session, library, history):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    library.lose_reply = history == "reply lost"
    shared_docs.save_private(db, pid, now=NOW)
    at = NOW + 1 + shared_docs.CLAIM_FOR
    saved = shared_docs.save_private(db, pid, now=at)
    revise(db, pid, 2, "Second")
    plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=at)
    library.lose_reply = history == "intermediate reply lost"
    assert shared_docs.save_private(db, pid, now=at + 1) == (None if history == "intermediate reply lost" else saved)
    if history == "intermediate reply lost":
        revise(db, pid, 3, "Third")
        plans.ask_for_approval(db, pid, 3, approval=PERSON_IN_APP, now=at + 2)
        at += shared_docs.CLAIM_FOR + 1
        assert shared_docs.save_private(db, pid, now=at + 1) == saved
    if history == "restored":
        plans.withdraw_ask(db, pid, 2, by="person")
    scope = {"kind": "group", "id": "t_1"}
    shared_docs.share(db, pid, scope, now=at + 2)
    if history == "shared again":
        with db.tx() as c:
            shared_docs.drop_share(c, c.execute("SELECT * FROM plan_shares WHERE plan_id=?", (pid,)).fetchone())
            c.execute("DELETE FROM plan_unshares")
        shared_docs.share(db, pid, scope, now=at + 3)

    library.down = auth.TransportError("no route to the Library")
    for kept in (None, library.view(library.docs[saved])["versions"]):      # before and after the first sync
        if kept is not None:
            with db.tx() as c:
                c.execute("UPDATE plan_shares SET review=json_set(review, '$.versions', json(?))", (json.dumps(kept),))
        number = 2 if history == "intermediate reply lost" else 1
        opened = plan_docs.version_dto(db, pid, number)
        assert opened["sections"][0]["markdown"] == ("Second" if number == 2 else "First")
        assert (opened["asked_by"], opened["asked_at"]) == (
            "person", at - shared_docs.CLAIM_FOR - 1 if number == 2 else NOW)


def another_computer_asks(doc: dict, number: int, text: str) -> None:
    """The same account's other computer publishes ``text`` as version ``number`` of ``doc``."""
    doc["heads"].append({**doc["heads"][-1], "sections": [{"id": "goal", "title": "Goal", "kind": "markdown",
                                                          "markdown": text}]})
    doc["versions"].append(number)
    doc["active"].append(number)


@pytest.mark.parametrize("read_back", [
    pytest.param("after", marks=pytest.mark.variant("the head is first read once the ask is withdrawn here")),
    pytest.param("before", marks=pytest.mark.variant("the matching head is read while the ask stands, then withdrawn")),
])
def test_an_ask_another_computer_made_is_not_withdrawn(db, session, library, read_back):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    saved = shared_docs.save_private(db, pid, now=NOW)
    revise(db, pid, 2, "Second")
    plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=NOW + 1)
    library.down = auth.TransportError("offline")           # this computer's write never lands
    assert shared_docs.save_private(db, pid, now=NOW + 1) is None
    library.down = None
    doc = library.docs[saved]
    another_computer_asks(doc, 2, "Second")

    if read_back == "before":
        assert shared_docs.save_private(db, pid, now=NOW + 2) == saved
    plans.withdraw_ask(db, pid, 2, by="person")
    shared_docs.save_private(db, pid, now=NOW + 3)

    assert doc["active"] == [1, 2]
    assert not any("withdraw_plan_version" in head for head in doc["heads"])


@pytest.mark.parametrize("lost", [
    pytest.param(False, marks=pytest.mark.variant("no private save ran first: only the create can number the link")),
    pytest.param(True, marks=pytest.mark.variant("the create is found again: no answered write to number the link")),
    pytest.param("legacy", marks=pytest.mark.variant("an older Library's head has no number, so the same text went up twice")),
])
def test_a_version_shared_as_its_document_is_made_opens_offline(db, session, library, lost):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    scope, at = {"kind": "group", "id": "t_1"}, NOW
    library.legacy = lost == "legacy"
    if lost:
        library.lose_reply = True
        with pytest.raises(auth.TransportError):
            shared_docs.share(db, pid, scope, now=at)
        at += 1 + shared_docs.CLAIM_FOR
    shared_docs.share(db, pid, scope, now=at)
    assert [len(doc["heads"]) for doc in library.docs.values()] == [1]
    library.down = auth.TransportError("no route to the Library")

    assert plan_docs.version_dto(db, pid, 1)["sections"][0]["markdown"] == "First"


@pytest.mark.variant("the create left the version before this one, so its own text is not what the second share checked")
def test_a_share_retried_after_a_lost_create_grants_only_the_newer_version(db, session, library, monkeypatch):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    scope, at = {"kind": "group", "id": "t_1"}, NOW + 1 + shared_docs.CLAIM_FOR
    library.lose_reply = True
    with pytest.raises(auth.TransportError):
        shared_docs.share(db, pid, scope, now=NOW)
    [doc_id] = library.docs
    revise(db, pid, 2, "Second")
    plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=at)
    granted, real = [], library.__class__.__call__

    def call(self, method, path, body=None, **kwargs):
        if path.endswith("/share"):
            granted.append(self.text(doc_id))
        return real(self, method, path, body, **kwargs)

    monkeypatch.setattr(library.__class__, "__call__", call)
    shared_docs.share(db, pid, scope, now=at)
    assert granted == ["Second"] and list(library.docs) == [doc_id]
    assert shared_docs.link(db, pid)["local_rev"] == 2


@pytest.mark.variant("the version's freeze was on the deleted document, whose revisions mean nothing on its replacement")
def test_a_version_frozen_on_a_deleted_document_opens_offline_from_its_replacement(db, session, library):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    scope = {"kind": "group", "id": "t_1"}
    shared_docs.share(db, pid, scope, now=NOW)
    [old] = library.docs
    with db.tx() as c:
        c.execute("UPDATE plan_versions SET library_rev=2 WHERE plan_id=?", (pid,))
    assert shared_docs.release_deleted(db, [old]) == [pid]
    library.docs[old]["source"] = {}        # gone from the Library
    shared_docs.share(db, pid, scope, now=NOW + 1)
    new = shared_docs.link(db, pid)["doc_id"]
    assert new != old
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET review=json_set(review, '$.versions', json(?))",
                  (json.dumps(library.view(library.docs[new])["versions"]),))
    library.down = auth.TransportError("no route to the Library")
    assert plan_docs.version_dto(db, pid, 1)["sections"][0]["markdown"] == "First"


@pytest.mark.variant("the numbered link stays at the old revision, so only the share's head names the freeze")
def test_a_version_numbered_before_its_freeze_is_the_one_held_here(db, session, library, monkeypatch):
    from brindle.pro import live_docs

    monkeypatch.setattr(shared_docs, "signed_in", lambda store=None: library.account)
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW)
    with db.tx() as c:          # as the sync leaves a freeze of the same text: a new head, the same revision here
        c.execute("UPDATE plan_shares SET remote_rev=2 WHERE plan_id=?", (pid,))

    assert live_docs._frozen_version(db, shared_docs.link(db, pid)["doc_id"], 2)["localVersion"] == 1


@pytest.mark.parametrize("last_save,reask,share", [
    pytest.param("answered", True, False, marks=pytest.mark.variant("the new number is higher, so nothing looked withdrawn")),
    pytest.param("lost", True, False, marks=pytest.mark.variant("the Library's number was never recorded here")),
    pytest.param("lost", False, False, marks=pytest.mark.variant("the version to save is the one last recorded: nothing was owed")),
    pytest.param("died", False, False, marks=pytest.mark.variant("a dead save's claim must not pass for a finished save")),
    pytest.param("lost", False, True, marks=pytest.mark.variant("sharing after a lost save answer mistakes unsynced text for an edit")),
    pytest.param("died", False, True, marks=pytest.mark.variant("sharing after an interrupted save must replace the withdrawn text")),
])
def test_an_ask_withdrawn_before_the_next_save_is_withdrawn_in_the_library(db, session, library, last_save, reask, share):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    saved = shared_docs.save_private(db, pid, now=NOW)
    revise(db, pid, 2, "Second")
    plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=NOW + 1)
    if last_save == "died":
        library.lose_reply = SystemExit()
        with pytest.raises(SystemExit):
            shared_docs.save_private(db, pid, now=NOW + 1)
    else:
        library.lose_reply = last_save == "lost"
        shared_docs.save_private(db, pid, now=NOW + 1)
    doc = library.docs[saved]
    assert doc["active"] == [1, 2]
    rev = plans.withdraw_ask(db, pid, 2, by="person")["rev"]
    if reask:
        assert plans.ask_for_approval(db, pid, rev, approval=PERSON_IN_APP, now=NOW + 2)["version"] == 3

    at = NOW + 3 + shared_docs.CLAIM_FOR
    if share:
        scope = {"kind": "group", "id": "t_1"}
        shared_docs.share(db, pid, scope, now=at)
        assert doc["scopes"] == [scope]
    else:
        # The next save's own answer is lost too: it is settled from the head, not sent twice.
        library.lose_reply = True
        assert [shared_docs.save_owed(db, now=at + n) for n in range(3)] == [0, 1, 0]

    # Only an answered write proves the Library's Version 2 is this computer's to withdraw.
    proven = last_save == "answered"
    assert doc["active"] == ([1] if proven else [1, 2]) + ([3] if reask else [])
    assert len(doc["heads"]) == 3 and doc["heads"][-1].get("withdraw_plan_version") == (2 if proven else None)
    assert library.text(saved) == ("Second" if reask else "First")


@pytest.mark.parametrize("path", [
    pytest.param("pass", marks=pytest.mark.variant("the post on the old head is refused; the next pass must not post again")),
    pytest.param("unknown head", marks=pytest.mark.variant("no head is recorded, so it is read before any post")),
    pytest.param("share", marks=pytest.mark.variant("a share re-offers the number through the same post")),
    pytest.param("lost re-offer", marks=pytest.mark.variant("the share lost its answer and a different head arrived before the next pass")),
])
def test_backfilling_an_approval_number_leaves_a_newer_library_head(db, session, library, path):
    library.legacy = True
    pid = new_plan(db, "v_00000000000a", "Old approved text")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    saved = shared_docs.save_private(db, pid, now=NOW)
    library.legacy = False
    if path == "lost re-offer":
        library.lose_reply = True
        with pytest.raises(shared_docs.CreateInFlight):
            shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 1)
    else:
        with db.tx() as c:          # as an upgrade leaves a save made before numbers were recorded
            c.execute("UPDATE plan_library_saves SET local_version=NULL, accepted_version=NULL,"
                      " remote_rev=CASE WHEN ? THEN NULL ELSE remote_rev END", (path == "unknown head",))
    doc = library.docs[saved]
    another_computer_asks(doc, None, "Newer text")
    heads = len(doc["heads"])

    if path == "share":
        with pytest.raises(ServiceError) as refused:
            shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 1)
        assert refused.value.code == "library_changed"
        assert not doc["scopes"]
    for n in (1, 2):
        assert shared_docs.save_owed(db, now=NOW + n * (shared_docs.REFUSED_WAIT + 1)) == 0

    assert library.text(saved) == "Newer text" and len(doc["heads"]) == heads
    assert plan_ownership.saved_rev(db, pid) is None


@pytest.mark.parametrize("swept", [
    pytest.param(False, marks=pytest.mark.variant("the share's own save would pick the unvalidated version")),
    pytest.param(True, marks=pytest.mark.variant("the background pass uploads it before the share's claim")),
])
def test_a_share_grants_nothing_on_a_version_approved_after_validation(db, session, library, monkeypatch, swept):
    pid = new_plan(db, "v_00000000000a", "Validated")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    saved = shared_docs.save_private(db, pid, now=NOW)
    real = shared_docs.save_private

    def approved_meanwhile(*args, **kwargs):
        revise(db, pid, 2, "Never validated")
        plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=NOW + 1)
        if swept:
            real(db, pid, now=NOW + 1)
        return real(*args, **kwargs)

    monkeypatch.setattr(shared_docs, "save_private", approved_meanwhile)
    with pytest.raises(shared_docs.CreateInFlight):
        shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 2)

    assert not library.docs[saved]["scopes"] and shared_docs.link(db, pid) is None
    assert library.text(saved) == ("Never validated" if swept else "Validated")


@pytest.mark.variant("With no private save first, the create sent the draft under a number approved after the checks")
def test_a_first_share_makes_nothing_when_its_draft_is_approved_after_validation(db, session, library, monkeypatch):
    pid = new_plan(db, "v_00000000000a", "Draft")
    content = shared_docs._content

    def approved_meanwhile(cur):
        monkeypatch.setattr(shared_docs, "_content", content)
        plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
        return content(cur)

    monkeypatch.setattr(shared_docs, "_content", approved_meanwhile)
    with pytest.raises(shared_docs.CreateInFlight):
        shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 1)
    assert not library.docs and shared_docs.link(db, pid) is None


@pytest.mark.variant("the newer version is saved between choosing what to upload and claiming the upload")
def test_a_share_never_puts_an_older_version_over_one_saved_meanwhile(db, session, library, monkeypatch):
    pid = new_plan(db, "v_00000000000a", "Draft")
    saved = shared_docs.save_private(db, pid, now=NOW)
    revise(db, pid, 2, "First")
    plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=NOW)
    claim = shared_docs._claim_save

    def saved_meanwhile(*args, **kwargs):
        monkeypatch.setattr(shared_docs, "_claim_save", claim)
        revise(db, pid, 3, "Second")
        plans.ask_for_approval(db, pid, 3, approval=PERSON_IN_APP, now=NOW + 1)
        assert shared_docs.save_private(db, pid, now=NOW + 1) == saved
        return claim(*args, **kwargs)

    monkeypatch.setattr(shared_docs, "_claim_save", saved_meanwhile)
    with pytest.raises(shared_docs.CreateInFlight):
        shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 2)
    assert library.text(saved) == "Second" and not library.docs[saved]["scopes"]


@pytest.mark.variant("the share began on a document that was there, so nothing had checked what a new one would hold")
def test_a_share_whose_document_is_deleted_meanwhile_makes_no_other(db, session, library, monkeypatch):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW)
    [old] = library.docs
    revise(db, pid, 2, "Draft")
    claim = shared_docs._claim_new

    def deleted_meanwhile(*args, **kwargs):
        assert shared_docs.release_deleted(db, [old]) == [pid]
        return claim(*args, **kwargs)

    monkeypatch.setattr(shared_docs, "_claim_new", deleted_meanwhile)
    with pytest.raises(shared_docs.CreateInFlight):
        shared_docs.share(db, pid, {"kind": "group", "id": "t_2"}, now=NOW + 1)
    assert list(library.docs) == [old] and shared_docs.link(db, pid) is None


@pytest.mark.variant("the draft that lands as the share starts is checked, and the version it uploads is not")
def test_a_share_checks_the_version_it_uploads_when_a_draft_lands_meanwhile(db, session, library, monkeypatch):
    pid = new_plan(db, "v_00000000000a", "Too short")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    p = plan_docs._plan(db, pid)
    revise(db, pid, 2, "Complete")

    def require(db, plan_id, when, sections, *args):
        if sections[0]["markdown"] != "Complete":
            raise ServiceError("template", "A section is missing.", 422)

    monkeypatch.setattr(shared_docs.doc_templates, "require", require)
    with pytest.raises(ServiceError) as refused:
        shared_docs.ensure_doc(db, p, "t_1", None, client=None, store=None, now=NOW)
    assert refused.value.code == "template" and not library.docs


@pytest.mark.variant("the number was asked for on text the share had already sent, so the Library never heard it")
def test_a_number_asked_for_while_shared_is_still_owed_after_the_share_is_dropped(db, session, library):
    pid = new_plan(db, "v_00000000000a", "First")
    shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW)
    [doc] = library.docs.values()
    plans._record_ask(db, pid, 1, None, "person", NOW)      # as an ask with no live draft leaves it
    with db.tx() as c:
        shared_docs.drop_share(c, c.execute("SELECT * FROM plan_shares WHERE plan_id=?", (pid,)).fetchone())
        c.execute("DELETE FROM plan_unshares")
    assert doc["versions"] == [None]
    assert shared_docs.save_owed(db, now=NOW + 1) == 1
    assert doc["active"] == [1]


@pytest.mark.parametrize("saved_first", [
    pytest.param(False, marks=pytest.mark.variant("the create itself drops the number")),
    pytest.param(True, marks=pytest.mark.variant("earlier private saves hold the text of each version")),
])
def test_own_versions_open_offline_right_after_sharing_to_an_older_library(db, session, library, saved_first):
    library.legacy = True
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    if saved_first:
        shared_docs.save_private(db, pid, now=NOW)
        revise(db, pid, 2, "Second")
        plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=NOW + 1)
        shared_docs.save_private(db, pid, now=NOW + 1)
    shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 2)
    library.down = auth.TransportError("offline before the first sync")

    assert plan_docs.version_dto(db, pid, 1)["sections"][0]["markdown"] == "First"


@pytest.mark.variant("When V2 was never uploaded, withdrawing V3 restores V2 text while the Library holds V1.")
def test_withdrawal_across_an_unsaved_local_approval_number(db, session, library):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    saved = shared_docs.save_private(db, pid, now=NOW)
    for rev in (2, 3):
        revise(db, pid, rev, f"Proposal {rev}")
        plans.ask_for_approval(db, pid, rev, approval=PERSON_IN_APP, now=NOW + rev)
    assert shared_docs.save_private(db, pid, now=NOW + 4) == saved
    plans.withdraw_ask(db, pid, 3, by="person")
    assert shared_docs.save_private(db, pid, now=NOW + 5) == saved
    assert library.text(saved) == "Proposal 2"
    assert shared_docs._saved(db, pid)["accepted_version"] == 1


@pytest.mark.variant("Filing errors release immediately. Both save paths must wait for expiry after process death.")
@pytest.mark.parametrize("recovery", ["exception", "share", "background"])
def test_interrupted_share_keeps_the_next_local_approval_number(db, session, library, monkeypatch, recovery):
    pid = new_plan(db, "v_00000000000a", "Draft")
    saved = shared_docs.save_private(db, pid, now=NOW)
    scope = {"kind": "group", "id": "t_1"}

    class ProcessExit(BaseException):
        pass

    failure = OSError if recovery == "exception" else ProcessExit

    def unavailable(*args):
        # Even after expiry an active filing in this process still owns the claim.
        assert shared_docs.save_private(db, pid, now=NOW + 2 + shared_docs.CLAIM_FOR) is None
        raise failure()

    with monkeypatch.context() as patch:
        patch.setattr(shared_docs, "_file_in_repo", unavailable)
        with pytest.raises(failure):
            shared_docs.share(db, pid, scope, now=NOW + 1)
    revise(db, pid, 2, "Updated")
    plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=NOW + 2)
    at = NOW + 3
    if recovery != "exception":
        with pytest.raises(shared_docs.CreateInFlight):
            shared_docs.share(db, pid, scope, now=at)
        assert shared_docs.save_owed(db, now=at) == 0
        at += shared_docs.CLAIM_FOR
        if recovery == "background":
            assert shared_docs.save_owed(db, now=at) == 1
    shared_docs.share(db, pid, scope, now=at)
    assert library.text(saved) == "Updated"
    assert library.docs[saved]["versions"] == [None, 1]
    assert shared_docs.link(db, pid)["local_rev"] == 2


@pytest.mark.variant("A permanent refusal of the save a share waits on is the share's own refusal, not an in-flight create.")
def test_sharing_a_saved_plan_surfaces_a_permanent_refusal_not_in_flight(db, session, library, monkeypatch):
    pid = new_plan(db, "v_00000000000a", "Draft")
    shared_docs.save_private(db, pid, now=NOW)
    revise(db, pid, 2, "<svg><rect/></svg>")
    real = analysis_docs._call

    def firewall(method, path, body=None, **kw):
        # As pawdelta.com's firewall did: a 403 that names no error, on a body holding a drawing.
        if method == "POST" and path.endswith("/design/revisions") and "<svg" in json.dumps(body):
            return 403, {}
        return real(method, path, body, **kw)

    monkeypatch.setattr(analysis_docs, "_call", firewall)
    with pytest.raises(analysis_docs.Refused) as refused:
        shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 1)
    assert refused.value.status == 403


@pytest.mark.parametrize("recovered,approved_while_shared,library_number", [
    (False, False, 2), (True, False, 2), (False, True, 2),
    pytest.param(False, True, 3, marks=pytest.mark.variant("the Library froze this copy's Version 2 as its own 3")),
])
@pytest.mark.variant("A version the Library already holds from a direct share is not resent after its share is dropped, "
                     "whether the share's save row was kept or recovered from the document, and whether a later "
                     "version was approved and synced while shared.")
def test_a_version_shared_directly_is_not_resent_after_its_share_is_dropped(db, session, library, recovered,
                                                                          approved_while_shared, library_number):
    pid = new_plan(db, "v_00000000000a", "First")
    plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)
    scope = {"kind": "group", "id": "t_1"}
    shared_docs.share(db, pid, scope, now=NOW)
    [doc_id] = library.docs
    doc = library.docs[doc_id]
    assert doc["versions"] == [1]
    if recovered:
        # The share's and its save's rows lost, with a claim an interrupted create left behind: the next share
        # takes it over and finds the document, which it records as the Library's.
        with db.tx() as c:
            c.execute("DELETE FROM plan_shares WHERE plan_id=?", (pid,))
            c.execute("DELETE FROM plan_library_saves WHERE plan_id=?", (pid,))
            c.execute("INSERT INTO plan_shares (plan_id, owner, claimed_at) VALUES (?, 'me', ?)", (pid, NOW))
        shared_docs.share(db, pid, scope, now=NOW + shared_docs.CLAIM_FOR + 1)
        assert doc["versions"] == [1]

    def section(text: str) -> list[dict]:
        return [{"id": "goal", "title": "Goal", "kind": "markdown", "markdown": text}]

    text, draft_rev = "First", 2
    if approved_while_shared:
        revise(db, pid, 2, "Second")
        plans.ask_for_approval(db, pid, 2, approval=PERSON_IN_APP, now=NOW + 1)
        doc["heads"].append({**doc["heads"][-1], "sections": section("Second")})
        doc["versions"].append(library_number)
        doc["active"].append(library_number)
        with db.tx() as c:   # the freeze stamped the version, and the Library's answer lists it as not withdrawn
            c.execute("UPDATE plan_versions SET library_rev=2 WHERE plan_id=? AND version=2", (pid,))
            review = json.loads(c.execute("SELECT review FROM plan_shares WHERE plan_id=?", (pid,)).fetchone()["review"])
            review["versions"] = [*review.get("versions", []),
                                  {"version": library_number, "rev": 2, "state": "approved"}]
            c.execute("UPDATE plan_shares SET review=? WHERE plan_id=?", (json.dumps(review, sort_keys=True), pid))
        text, draft_rev = "Second", 3
    revise(db, pid, draft_rev, "Later draft")
    doc["heads"].append({**doc["heads"][-1], "sections": section("Later draft")})
    doc["versions"].append(None)                    # the later draft, synced to the Library
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET local_rev=?, remote_rev=? WHERE plan_id=?",
                  (draft_rev, len(doc["heads"]), pid))   # as the sync left it
        shared_docs.drop_share(c, c.execute("SELECT * FROM plan_shares WHERE plan_id=?", (pid,)).fetchone())
        c.execute("DELETE FROM plan_unshares")

    assert shared_docs.save_private(db, pid, now=NOW + 2) == doc_id
    assert library.text(doc_id) == text
    assert doc["versions"].count(1) == 1
    assert doc["versions"].count(library_number) == (1 if approved_while_shared else 0)


@pytest.mark.variant("A share saves its owed latest version when the plan's agent was removed: the same save path, "
                     "but with no agent row for the background guard to find.")
def test_a_share_saves_the_owed_latest_version_after_its_agent_is_removed(db, session, library):
    pid = new_plan(db, "v_00000000000a", "First")
    assert shared_docs.save_private(db, pid, now=NOW)
    revise(db, pid, 2, "Second")
    with db.tx() as c:
        c.execute("DELETE FROM agents WHERE id=?", (ROOT,))
    shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW + 1)
    [doc_id] = library.docs
    assert library.text(doc_id) == "Second"


def test_a_cancelled_plan_whose_lost_create_landed_shares_that_document(db, session, library):
    pid = new_plan(db, "v_00000000000a", "First")
    library.lose_reply = True          # the create lands, but its answer never arrives
    assert shared_docs.save_private(db, pid, now=NOW) is None
    [doc_id] = library.docs
    later = NOW + shared_docs.CLAIM_FOR + 1
    library.down = auth.TransportError("offline")
    assert shared_docs.save_private(db, pid, now=later) is None
    library.down = None
    with db.tx() as c:
        c.execute("UPDATE plans SET state='cancelled' WHERE id=?", (pid,))
    shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=later + shared_docs.CLAIM_FOR + 1)
    assert list(library.docs) == [doc_id]
    assert shared_docs.link(db, pid)["local_rev"] == 1
    assert shared_docs._saved(db, pid)["claimed_at"] is None


@pytest.mark.variant("older direct shares have no save row, so deletion must prevent the first background upload")
def test_deleting_a_share_from_before_private_saves_keeps_it_out_of_the_library(db, session, library):
    pid = new_plan(db, "v_00000000000a", "First")
    shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW)
    [doc_id] = library.docs
    db.conn.execute("DELETE FROM plan_library_saves WHERE plan_id=?", (pid,))
    del library.docs[doc_id]
    assert shared_docs.release_deleted(db, [doc_id]) == [pid]
    assert shared_docs.save_owed(db, now=NOW + 1) == 0
    assert not library.docs


def test_the_pass_saves_every_plan_private_at_its_latest_version(db, session, library):
    drafting = new_plan(db, "v_00000000000a", "Presets per org.")
    asked = new_plan(db, "v_00000000000b", "Cache for an hour.")
    plans.ask_for_approval(db, asked, 1, approval=PERSON_IN_APP, now=NOW)
    plans.start_draft(db, asked, author="person", now=NOW)
    revise(db, asked, 3, "Cache for a day.")            # its new draft stays here: version 1 is what's saved

    assert shared_docs.sync_open(db, now=NOW) == 0      # nothing shared to sync, every plan saved
    assert shared_docs.sync_open(db, now=NOW) == 0      # and nothing saved twice

    assert sorted(library.docs) == sorted([doc_of(db, drafting), doc_of(db, asked)])
    assert {d["scope"]["kind"] for d in library.docs.values()} == {"user"}
    assert all(not d["scopes"] for d in library.docs.values())
    assert library.text(doc_of(db, drafting)) == "Presets per org."
    assert library.text(doc_of(db, asked)) == "Cache for an hour."
    assert [m for m, _ in library.calls].count("POST") == 2


def test_a_share_opens_the_same_document_the_plan_was_saved_to(db, session, library, monkeypatch):
    from brindle.daemon import routes_read

    pid = new_plan(db, "v_00000000000a", "Presets per org.")
    saved = shared_docs.save_private(db, pid, now=NOW)

    shared_docs.share(db, pid, {"kind": "group", "id": "t_1"}, now=NOW)

    assert list(library.docs) == [saved]
    assert library.docs[saved]["scopes"] == [{"kind": "group", "id": "t_1"}]
    assert shared_docs.link(db, pid)["doc_id"] == doc_of(db, pid) == saved

    # Older Libraries return no version history. The author's approval request
    # and version picker still have the local versions after repeated revisions.
    monkeypatch.setattr(routes_read, "own_scope", lambda repo: {"id": library.account.sub})
    monkeypatch.setattr(shared_docs, "signed_in", lambda store=None: library.account)
    for rev in range(2, 8):
        revise(db, pid, rev, f"Proposal {rev}")
        plans.ask_for_approval(db, pid, rev, approval=PERSON_IN_APP, now=NOW + rev)
    [listed] = routes_read._with_plan_repos(db, [{"doc_id": saved, "kind": "investigation"}], None)
    assert listed["kind"] == "design"
    assert listed["local_versions"] == [{"version": n, "rev": n + 1} for n in range(6, 0, -1)]


def test_late_listing_success_keeps_the_newer_fallback(library):
    from brindle.service.errors import ServiceError

    def listing(fetch):
        return library_listings._kept_listing(SimpleNamespace(query_params={}), ("user", ()), fetch)

    def delayed():
        # B starts and completes while A is still waiting for its response.
        assert listing(lambda: ["B"]) == ["B"]
        return ["A"]

    def unavailable():
        raise ServiceError("unavailable", "offline", 503)

    assert listing(delayed) == ["A"]
    assert listing(unavailable) == ["B"]


def test_the_library_list_shows_a_saved_open_plan_once_as_its_draft(db, session, library):
    from starlette.testclient import TestClient

    from brindle.daemon.app import build_app

    token = "t" * 43
    app = TestClient(build_app(token), headers={"Authorization": f"Bearer {token}"})
    saved = new_plan(db, "v_00000000000a", "Presets per org.")
    plans.ask_for_approval(db, saved, 1, approval=PERSON_IN_APP, now=NOW)          # its version 1
    private = shared_docs.save_private(db, saved, now=NOW)
    gone = new_plan(db, "v_00000000000b", "Cache for an hour.")                    # saved, then gone from the Library
    with db.tx() as c:
        c.execute("UPDATE plans SET library_doc_id='missing' WHERE id=?", (gone,))
    assert list(library.docs) == [private]

    got = app.get("/v1/analysis-docs", params={"drafts": "true", "scope": "user"})
    body = got.json()

    assert got.status_code == 200
    assert {d["doc_id"] for d in body["docs"]} == {saved, gone}        # the plan's id, so the app opens its session
    by_id = {d["doc_id"]: d for d in body["docs"]}
    assert by_id[saved]["draft"]["session"] == ROOT and by_id[saved]["latest_version"] == 1
    assert "draft" in by_id[gone] and "private_copy" not in by_id[saved]


@pytest.mark.parametrize("outage", [
    pytest.param("unreachable", id="library-unreachable", marks=pytest.mark.variant(
        "a transport error from the Library must leave the plan owed and unblocked, not raise through ask or build")),
    pytest.param("lookup-fails", id="lookup-fails",
                 marks=pytest.mark.variant("a failed lookup is unknown: read as 'none there' it would make a second doc")),
    pytest.param("no-library", id="account-has-no-library",
                 marks=pytest.mark.variant("an account without the Library must leave the plan owed, not raise")),
])
def test_a_plan_stays_local_while_the_library_is_down_and_the_next_pass_saves_it(db, session, library, outage):
    pid = new_plan(db, "v_00000000000a", "Presets per org.")
    library.docs["old"] = {"scope": {"kind": "user", "id": "me"}, "heads": [],          # an earlier approval's copy
                           "source": {"kind": "goal", "ref": pid, "session": ROOT}, "scopes": []}
    account = library.account
    if outage == "unreachable":
        library.down = auth.TransportError("no route to the Library")
    elif outage == "lookup-fails":
        library.lookup_status = 503
    else:
        library.account = None

    assert shared_docs.save_private(db, pid, now=NOW) is None
    # A plan with no reviewers is never held by its save: ask, approve and build all go through.
    v = plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP, now=NOW)["version"]
    plans.approve_version(db, pid, v, approval=PERSON_IN_APP, now=NOW)
    plans.build(db, pid, v, approval=PERSON_IN_APP, now=NOW)
    assert doc_of(db, pid) is None and list(library.docs) == ["old"]

    library.down, library.lookup_status, library.account = None, 200, account
    shared_docs.sync_open(db, now=NOW)

    assert list(library.docs) == ["old"] and doc_of(db, pid) == "old"     # adopted: still one document
    assert library.text("old") == "Presets per org."
