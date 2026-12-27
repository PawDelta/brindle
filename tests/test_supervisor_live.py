"""The supervisor writes live into a shared plan's draft: its changes are
worked out against the text it read (plans.read_draft), never against the
draft as it is when they land (plans.propose with a base)."""

import pytest

from brindle import plan_rebase, plans, visuals
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon import lifecycle
from brindle.plan_drafts import DraftReplica
from brindle.pro import shared_docs as sd
from brindle.service.errors import ServiceError
from pro_fixtures import backend, claims, fixed_identity, pro_env, sign, signing_key  # noqa: F401
from test_plans import session  # noqa: F401 - fixture
from test_shared_plan_docs import DOC, SUMMARY, TEAM, Relay, parts  # noqa: F401 - fixture

HOSTS = [{"id": "summary", "title": "Summary", "markdown": SUMMARY.replace("Workers", "Hosts")}]


@pytest.fixture
def sent_back(db, parts, session, monkeypatch):
    """A shared plan with a live draft, sent back to the supervisor, who has read it."""
    pid, lib, net = parts
    sd.share(db, pid, TEAM, **net)
    lib.open_draft()
    monkeypatch.setattr(sd, "relays", {DOC: Relay(lib)}, raising=False)
    sd.sync(db, pid, **net)
    plans.decide(db, pid, 1, False, note="Say where workers run.", approval=PERSON_IN_APP)
    read = plans.read_draft(db, session[0], pid)
    assert read["sections"][0]["markdown"] == SUMMARY
    return pid, lib, net, read["base"]


def _text(db, pid):
    return plans.to_dto(db, plans.get(db, pid))["sections"][0]["markdown"]


def test_a_sentence_added_after_the_supervisor_read_is_still_there_after_its_revision(db, session, sent_back):
    boss, _ = session
    pid, lib, net, base = sent_back
    lib.draft.insert("summary", len(SUMMARY), " It stays on.")     # a teammate types after the read
    sd.sync(db, pid, **net)
    with pytest.raises(ServiceError) as refused:                    # a write must name what it read
        plans.propose(db, boss, "# Cloud workers", sections=HOSTS, plan_id=pid)
    assert refused.value.code == "base_required"

    p = plans.propose(db, boss, "# Cloud workers", sections=HOSTS, plan_id=pid, base=base)
    both = "Hosts run on a machine the customer controls. It stays on."
    assert (_text(db, pid), p["rev"], p["state"], p["draft_write"]["suggested"]) == (both, 1, "open", 0)
    sd.sync(db, pid, **net)
    assert lib.draft.text("summary") == both
    # Its letters are under its own peer id, not this machine's.
    row = db.conn.execute("SELECT peer_id, supervisor_peer FROM plan_drafts").fetchone()
    assert row["supervisor_peer"] not in (None, row["peer_id"])
    assert lib.draft._doc.oplog_vv.get_last(row["supervisor_peer"]) is not None


def test_a_kept_copy_follows_what_is_typed_in_the_live_draft(db, sent_back, monkeypatch):
    pid, *_ = sent_back
    visuals.keep(db, pid)
    versions = visuals.kept_versions(db, pid)
    window = DraftReplica.open(db, DOC)
    window.insert("summary", 0, "Typed live. ")     # stored in the draft: no revision, no event

    def signed_out(db):
        raise RuntimeError("signed out")

    monkeypatch.setattr(sd, "sync_open", signed_out)
    monkeypatch.setattr(lifecycle, "_poll_review_queue", lambda: None)
    lifecycle._sync_shared_docs()

    assert "Typed live. " in visuals.kept_page(db, pid).read_text(encoding="utf-8")
    assert visuals.kept_versions(db, pid) == versions


def test_supervisor_rebase_runs_before_publish_and_refuses_a_stale_draft(db, session, sent_back, monkeypatch):
    pid, _, _, base = sent_back
    replica = DraftReplica.open(db, DOC)
    rebase = plan_rebase.rebase

    def concurrent_edit(before, local, remote):
        assert not db.conn.in_transaction
        result = rebase(before, local, remote)
        if before == SUMMARY:
            replica.insert("summary", 0, "Teammate: ")
        return result

    monkeypatch.setattr(plan_rebase, "rebase", concurrent_edit)
    visual_rev = visuals.get(db, pid)["rev"]
    with pytest.raises(ServiceError) as refused:
        plans.propose(db, session[0], "# Cloud workers", sections=HOSTS, plan_id=pid, base=base)

    assert refused.value.code == "stale"
    assert plans.get(db, pid)["state"] == "redirected"
    assert _text(db, pid) == "Teammate: " + SUMMARY
    assert visuals.get(db, pid)["rev"] == visual_rev


def _bases(db, pid):
    return [r["id"] for r in db.conn.execute("SELECT id FROM plan_draft_bases WHERE plan_id=? ORDER BY rowid", (pid,))]


@pytest.mark.parametrize("edit, code, meanwhile", [
    ({"op": "rewrite", "id": "summary", "markdown": "Hosts."}, "invalid", False),
    pytest.param({"op": "remove", "id": "nope"}, "invalid", False, marks=pytest.mark.variant(
        "a refusal that needs the draft read: a hand-over before the ids are checked would keep a base")),
    pytest.param({"op": "lede", "markdown": "x" * plans.MAX_MARKDOWN}, "too_big", False, marks=pytest.mark.variant(
        "a refusal only propose makes, after the draft is read: a hand-over before it would keep a base")),
    pytest.param({"op": "replace", "id": "summary", "markdown": HOSTS[0]["markdown"]}, "stale", True,
                 marks=pytest.mark.variant("a refusal inside the write itself: a base written with it must not stay")),
], ids=["an op that isn't one", "a section the draft doesn't have", "a plan grown too big",
        "a draft someone changes as it lands"])
def test_a_refused_edit_hands_over_no_new_base_of_the_draft(db, session, sent_back, monkeypatch, edit, code,
                                                            meanwhile):
    from brindle import plan_docs

    pid, _, _, base = sent_back
    while len(_bases(db, pid)) < plan_docs.MAX_BASES:    # as many as are kept: one more would push the first out
        plans.read_draft(db, session[0], pid)
    held = _bases(db, pid)
    assert held[0] == base
    if meanwhile:
        replica, rebase = DraftReplica.open(db, DOC), plan_rebase.rebase

        def concurrent_edit(before, local, remote):
            result = rebase(before, local, remote)
            replica.insert("summary", 0, "Teammate: ")
            return result

        monkeypatch.setattr(plan_rebase, "rebase", concurrent_edit)

    with pytest.raises(ServiceError) as refused:
        plans.edit(db, session[0], pid, [edit])

    assert refused.value.code == code
    assert _bases(db, pid) == held               # the base the supervisor holds is never pushed out
    assert plans.get(db, pid)["state"] == "redirected"


@pytest.mark.variant("the live draft's write publishes the title too: the same kept title as a solo plan's")
def test_an_edit_that_clears_a_live_drafts_lede_keeps_the_plans_title(db, session, sent_back):
    pid = sent_back[0]
    title = visuals.get(db, pid)["title"]

    plans.edit(db, session[0], pid, [{"op": "lede", "markdown": ""}])

    assert visuals.get(db, pid)["title"] == title


@pytest.mark.variant("a live edit that re-normalises sections it did not touch: their Markdown changes; fails on base")
def test_an_edit_leaves_draft_text_it_did_not_touch_as_it_is(db, session, sent_back):
    pid, lib, net, _ = sent_back
    lib.draft.insert("summary", 0, "  ")     # a teammate indents the summary: text an edit of the lede never touches
    sd.sync(db, pid, **net)

    plans.edit(db, session[0], pid, [{"op": "lede", "markdown": "# Cloud workers\n\nWhere they run."}])

    assert DraftReplica.open(db, DOC).text("summary") == "  " + SUMMARY


@pytest.mark.variant("an empty list of decisions was taken as none passed, so a draft dropped it unsaid")
def test_an_edit_that_clears_the_decisions_of_a_live_draft_says_it_wasnt_applied(db, session, sent_back):
    pid = sent_back[0]
    held = plans.get(db, pid)["decisions"]
    assert held

    p = plans.edit(db, session[0], pid, [{"op": "replace", "id": "summary", "markdown": HOSTS[0]["markdown"]}],
                   decisions=[])

    assert "decisions" in p["draft_write"]["not_applied"]
    assert plans.get(db, pid)["decisions"] == held


@pytest.fixture
def doc_template(request, monkeypatch):
    """The plan's doc template, set before the plan is made: None for the default, else its section titles."""
    from brindle import doc_templates

    if request.param:
        monkeypatch.setattr(doc_templates, "default_template", lambda fmt: {
            "id": "t", "name": "T", "default": True,
            "sections": [{"title": t, "kind": "text", "required": True} for t in request.param]})
    return request.param


@pytest.mark.parametrize("doc_template", [pytest.param(None, marks=pytest.mark.variant(
    "a plan that has Open questions: the kept decision re-anchored there was reported as changed decisions")),
    ["Context"]], indirect=True,
                         ids=["the default doc", "a template with no Open questions"])
def test_an_edit_that_passes_no_decisions_reports_none_changed_in_a_draft(db, session, doc_template, sent_back):
    from brindle import plan_docs

    pid = sent_back[0]
    held = plans.get(db, pid)["decisions"]
    sections = [s["id"] for s in plan_docs.revision(db, pid)["sections"]]
    assert held[0]["section"] == "summary"
    assert (plan_docs.OPEN_QUESTIONS in sections) == (doc_template is None)

    # Its decision is anchored to the section removed, so it would be re-anchored (to Open questions, which
    # a plan without one would be given): not the supervisor's change, in a draft that keeps its sections.
    p = plans.edit(db, session[0], pid, [{"op": "add", "id": "later", "title": "Later", "markdown": "Pick a region."},
                                         {"op": "remove", "id": "summary"}])

    notes = p["draft_write"]["not_applied"]
    assert "decisions" not in notes and len(notes) == 2      # the section it added, the one it removed: no more
    assert plans.get(db, pid)["decisions"] == held
    assert [s["id"] for s in plan_docs.revision(db, pid)["sections"]] == sections
    assert _bases(db, pid) == [sent_back[3]]     # an edit reads and writes in one call: it keeps no base


@pytest.mark.parametrize("sections, after", [
    (HOSTS, HOSTS[0]["markdown"]),
    ([{"id": "later", "title": "Later", "markdown": "Pick a region."}], ""),
], ids=["it rewrites the same words", "it drops the section"])
def test_a_supervisor_change_to_words_someone_also_changed_arrives_as_its_suggestion(
        db, session, sent_back, sections, after):
    boss, _ = session
    pid, lib, net, base = sent_back
    lib.draft.replace("summary", 0, len("Workers"), "Agents")      # a teammate rewrites the same word
    sd.sync(db, pid, **net)

    p = plans.propose(db, boss, "# Cloud workers", sections=sections, plan_id=pid, base=base)
    theirs = SUMMARY.replace("Workers", "Agents")
    assert (_text(db, pid), p["draft_write"]["applied"]) == (theirs, 0)
    [s] = [t for t in plans.to_dto(db, plans.get(db, pid))["threads"] if t["kind"] == "suggestion"]
    assert (s["author"], s["before"], s["after"]) == ("supervisor", theirs, after)
    # Teammates wrote those words: the suggestion reaches the Library, once.
    sd.sync(db, pid, **net)
    sd.sync(db, pid, **net)
    assert [(t["kind"], t["anchor"]["quote"], t["after"]) for t in lib.threads] == [("suggestion", theirs, after)]
