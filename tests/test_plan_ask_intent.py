import subprocess
import threading
import time
from concurrent.futures import wait
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from brindle import agents, bus, cli, intent, mcp_server, pidctl, plans, visual_offers
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon import holds
from brindle.db import DB, Agent, Workspace
from brindle.mcp_server import ToolError
from plan_drafts import waiting_draft

PLAN = "# Fixes\n\nOne page.\n\n## Goal\n\nFix them all.\n\n## Split\n\nTwo workers."


def model(answer, meanwhile=None):
    """A fake model client that answers ``answer`` (or raises it) and records each prompt.
    ``meanwhile()`` runs while the call is out, before it answers."""
    calls = []

    def ask(prompt, budget):
        calls.append(prompt)
        if meanwhile:
            meanwhile()
        if isinstance(answer, BaseException):
            raise answer
        return answer

    ask.calls = calls
    return ask


@pytest.fixture
def session(db, tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    monkeypatch.setattr(holds, "app_connected", lambda: True)
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: True)
    ws = Workspace("ws1", str(tmp_path), "main", "main", "main", None, str(tmp_path), None, "brindle-ws1", time.time())
    db.add_workspace(ws)
    boss = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "%1", None, time.time(),
                 headless=1)
    db.add_agent(boss)
    return boss


def say(db, boss, *texts):
    for text in texts:
        visual_offers.person_spoke(db, boss, text, typed=True)


def proposed(plan=PLAN) -> bool:
    try:
        mcp_server.propose_plan(plan, plan_id=waiting_draft(DB()))
    except ToolError as e:
        assert e.__cause__.code == "plan_request_required"
        return False
    return True


@pytest.mark.parametrize("said,answer,granted", [
    # The owner's refused asks: the regexes miss the first, so the model is asked when the plan is proposed.
    pytest.param(["ok so lets test the plan, please make a test one"], "1", True,
                 marks=pytest.mark.variant("refused ask the owner reported: the regexes miss it, the model grants it")),
    pytest.param(["ok so lets test the plan", "please make a test one"], "2", True,
                 marks=pytest.mark.variant("the plan is named only in an earlier message")),
    pytest.param(["ok then build me a fucking planning doc"], "0", True,
                 marks=pytest.mark.variant("refused ask the owner reported: the regexes grant it, no model needed")),
    pytest.param(["now lets make a plan to execute all these fixes"], "0", True,
                 marks=pytest.mark.variant("refused ask the owner reported, with a purpose clause after the plan")),
    ("the plan looks good", "0", False),
    # A cancel or a negation wins, whatever the model says.
    pytest.param(["don't write a plan"], "1", False, marks=pytest.mark.variant("a regex cancel keeps no words to grant")),
    (["we really need no planning doc for this one"], "1", False),
    pytest.param(["ok so lets test the plan, please make a test one with no external dependencies"], "1", True,
                 marks=pytest.mark.variant("a constraint in the ask is not a negation of it")),
    pytest.param(["ignore"], "1", False, marks=pytest.mark.variant("nothing named: no call, so no wrong grant")),
])
def test_plan_ask_intent(db, session, monkeypatch, said, answer, granted):
    monkeypatch.setattr(intent, "_ask", model(answer))
    say(db, session, *([said] if isinstance(said, str) else said))
    assert proposed() is granted


@pytest.mark.parametrize("failure,takes", [
    (subprocess.TimeoutExpired(["claude"], 3), 0.0),
    pytest.param("the plan, I think", 0.0, marks=pytest.mark.variant("a reply that isn't a message number")),
    pytest.param("1", intent.BUDGET_S + 0.5, marks=pytest.mark.variant("a right answer past the deadline")),
])
def test_a_failed_model_call_refuses_and_the_next_publish_asks_again(db, session, monkeypatch, failure, takes):
    clock = [100.0]
    monkeypatch.setattr(intent, "_clock", lambda: clock[0])
    monkeypatch.setattr(intent, "_ask", model(failure, meanwhile=lambda: clock.__setitem__(0, clock[0] + takes)))
    prefetch = intent.prefetch
    with monkeypatch.context() as setup:
        setup.setattr(intent, "prefetch", lambda *args: wait(prefetch(*args)))
        say(db, session, "ok so lets test the plan, please make a test one")
    with pytest.raises(ToolError) as refused:
        mcp_server.propose_plan(PLAN)
    assert refused.value.__cause__.code == "intent_unavailable"
    working = model("1")
    monkeypatch.setattr(intent, "_ask", working)
    assert proposed() and len(working.calls) == 1


def test_publish_first_failure_does_not_start_a_late_prefetch(db, session, monkeypatch):
    scheduled, release, finished = threading.Event(), threading.Event(), threading.Event()
    answer = intent._answer

    def ordered(turn, messages, kind, ask, deadline, warm):
        if not warm:
            return answer(turn, messages, kind, ask, deadline, warm)
        scheduled.set()
        try:
            assert release.wait(2)
            return answer(turn, messages, kind, ask, deadline, warm)
        finally:
            finished.set()

    failing = model(subprocess.TimeoutExpired(["claude"], intent.BUDGET_S))
    monkeypatch.setattr(intent, "_answer", ordered)
    monkeypatch.setattr(intent, "_ask", failing)
    say(db, session, "ok so lets test the plan, please make a test one")
    try:
        assert scheduled.wait(2)
        with pytest.raises(ToolError) as refused:
            mcp_server.propose_plan(PLAN)
        assert refused.value.__cause__.code == "intent_unavailable"
    finally:
        release.set()
    assert finished.wait(2)
    working = model("1")
    monkeypatch.setattr(intent, "_ask", working)
    assert proposed()
    assert len(failing.calls) == len(working.calls) == 1


@pytest.mark.variant("a key that shares a prefix with another in-flight key must not wait on it")
def test_prefetch_and_publish_do_not_wait_for_a_different_key_with_the_same_prefix(db, monkeypatch):
    plan_started, release = threading.Event(), threading.Event()
    visual_calls = []

    def digest(data):
        return SimpleNamespace(hexdigest=lambda: "ab" + ("1" if b'"visual"' in data else "2") * 62)

    def ask(prompt, budget):
        if "a planning doc" in prompt:
            plan_started.set()
            assert release.wait(5)
        else:
            visual_calls.append(prompt)
        return "1"

    monkeypatch.setattr(intent, "hashlib", SimpleNamespace(sha256=digest))
    monkeypatch.setattr(intent, "_ask", ask)
    turn = intent.Turn(db.path, "boss", 1)
    messages = ["please explain the plan and show that diagram"]
    [plan] = intent.prefetch(turn, messages, ["plan"])
    try:
        assert plan_started.wait(2)
        [visual] = intent.prefetch(turn, messages, ["visual"])
        assert visual.result(2) == 1
        assert intent.pick(messages, "visual", turn=turn, budget=2) == 0
        assert len(visual_calls) == 1
        assert not plan.done()
    finally:
        release.set()
        plan.result(2)


def test_publisher_reopens_a_cache_entry_culled_between_open_and_lock(db, monkeypatch):
    turn = intent.Turn(db.path, "boss", 1)
    messages = ["please help me build this plan"]
    assert intent.pick(messages, "plan", turn=turn, ask=model("1")) == 0
    [entry] = list(Path(db.path + ".intent").iterdir())
    now = entry.stat().st_mtime + visual_offers.FOLD + 1
    acquire = intent.filelock.acquire
    culled = False

    def cull_before_lock(slot, **how):
        nonlocal culled
        if not culled:
            culled = True
            intent.prune_cache(db.path, now)
            assert entry.exists() == pidctl.WINDOWS     # Windows can't remove a file the publisher has open
        acquire(slot, **how)

    monkeypatch.setattr(intent.filelock, "acquire", cull_before_lock)
    if pidctl.WINDOWS:     # the cull leaves the open entry, so the publisher goes on with what it holds
        assert intent.pick(messages, "plan", turn=turn, ask=model("0")) == 0
        return
    assert intent.pick(messages, "plan", turn=turn, ask=model("0")) is None
    assert intent.pick(messages, "plan", turn=turn, ask=model("1")) is None


@pytest.mark.variant("on Windows a cull that holds the entry open can't remove it: the stale entry must go once it is closed")
def test_the_cull_removes_a_stale_cache_entry_and_keeps_a_fresh_one(db):
    turn = intent.Turn(db.path, "boss", 1)
    assert intent.pick(["please help me build this plan"], "plan", turn=turn, ask=model("1")) == 0
    [entry] = list(Path(db.path + ".intent").iterdir())
    intent.prune_cache(db.path, entry.stat().st_mtime + visual_offers.FOLD - 1)
    assert entry.exists()
    intent.prune_cache(db.path, entry.stat().st_mtime + visual_offers.FOLD + 1)
    assert not entry.exists()


@pytest.mark.parametrize("stalled", [pytest.param(False, marks=pytest.mark.variant("a detached prefetch with no publisher waiting must still record its failure")), pytest.param(True, marks=pytest.mark.variant(
    "a detached helper must record its own deadline even while the classifier is still running"))])
def test_detached_prefetch_records_failure_without_a_publisher(db, session, monkeypatch, stalled):
    with monkeypatch.context() as setup:
        setup.setattr(intent, "prefetch", lambda *args: [])
        say(db, session, "ok so lets test the plan, please make a test one")
    turn = db.conn.execute("SELECT turn FROM visual_person_turns WHERE root_id=?", (session.id,)).fetchone()[0]
    started, release = threading.Event(), threading.Event()
    with monkeypatch.context() as helper:
        if stalled:
            clock = [100.0]
            result = intent._result

            def stall(prompt, budget):
                started.set()
                assert release.wait(2)
                return "1"

            def at_deadline(answer, deadline):
                assert started.wait(2)
                clock[0] = deadline
                return result(answer, deadline)

            helper.setattr(intent, "_clock", lambda: clock[0])
            helper.setattr(intent, "_ask", stall)
            helper.setattr(intent, "_result", at_deadline)
        else:
            helper.setattr(intent, "_ask", model(subprocess.TimeoutExpired(["claude"], intent.BUDGET_S)))
        try:
            cli.prefetch_intent_cmd(session.id, turn, "plan")
            recorded = Path(db.path).with_name("hooks.log").read_text()
            assert "WARNING" in recorded
            assert ("deadline" if stalled else "TimeoutExpired") in recorded
        finally:
            release.set()
    working = model("1")
    monkeypatch.setattr(intent, "_ask", working)
    with pytest.raises(ToolError) as refused:
        mcp_server.propose_plan(PLAN)
    assert refused.value.__cause__.code == "intent_unavailable"
    assert not working.calls


@pytest.mark.variant("the owner's case: a model answer that lands after typing still authorizes the later publish")
def test_slow_background_answer_authorizes_publish(db, session, monkeypatch):
    started = threading.Event()
    finish = threading.Event()
    clock = [100.0]
    monkeypatch.setattr(intent, "_clock", lambda: clock[0])

    def answer():
        started.set()
        assert finish.wait(2)
        clock[0] += 5

    fake = model("1", meanwhile=answer)
    monkeypatch.setattr(intent, "_ask", fake)
    say(db, session, "ok so lets test the plan, please make a test one")
    try:
        assert started.wait(1)
    finally:
        finish.set()
    assert proposed()
    assert len(fake.calls) == 1


@pytest.mark.variant("a message the model granted from must not grant a second plan")
def test_one_message_grants_one_plan(db, session, monkeypatch):
    gullible = model("1")
    monkeypatch.setattr(intent, "_ask", gullible)
    say(db, session, "ok so lets test the plan, please make a test one")
    assert proposed()
    pid = plans.holding(db, "boss")["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    assert not proposed()                                # the message was spent on the first plan
    assert len(gullible.calls) == 1


@pytest.mark.parametrize("newer", [
    pytest.param("never mind, drop the plan",
                 marks=pytest.mark.variant("a cancel while the call is out: the asking message is gone")),
    pytest.param("we really need no planning doc for this one",
                 marks=pytest.mark.variant("the asking message stays: only the turn check refuses the old answer")),
])
def test_a_message_sent_while_the_model_is_out_voids_its_answer(db, session, monkeypatch, newer):
    monkeypatch.setattr(intent, "prefetch", lambda *args: [])
    say(db, session, "ok so lets test the plan, please make a test one")
    # The person writes again while the model is still reading their ask.
    def meanwhile():
        other = DB(db.path)
        with closing(other.conn):
            say(other, session, newer)

    monkeypatch.setattr(intent, "_ask", model("1", meanwhile=meanwhile))
    assert not proposed()


class _AfterCandidates:
    """The DB connection, with ``hook(conn)`` run once right after the candidate messages are read."""

    def __init__(self, conn, hook):
        self._conn, self._hook = conn, hook

    def execute(self, sql, *args):
        cursor = self._conn.execute(sql, *args)
        if self._hook and sql.lstrip().startswith("SELECT id, words, source FROM visual_person_words"):
            rows = cursor.fetchall()
            hook, self._hook = self._hook, None
            hook(self._conn)
            return _Rows(rows)
        return cursor

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _Rows(list):
    def fetchall(self):
        return list(self)


@pytest.mark.variant("a race: a message between reading the candidates and the turn (fails on the pre-fix order)")
def test_a_message_recorded_after_the_candidates_are_read_voids_the_answer(db, session, monkeypatch):
    monkeypatch.setattr(intent, "prefetch", lambda *args: [])
    say(db, session, "ok so lets test the plan, please make a test one")

    def newer_message(conn):
        # Recorded the way person_spoke records one, after the call's messages were taken but before
        # a turn read that follows them: the model never sees it, so its turn must still count.
        visual_offers.take_turn(conn, "boss")
        visual_offers._keep_words(conn, "boss", "we really need no planning doc for this one")

    monkeypatch.setattr(intent, "_ask", model("1"))
    monkeypatch.setattr(db, "conn", _AfterCandidates(db.conn, newer_message))
    assert not intent.grant_from_recent(db, "boss", "plan")


@pytest.mark.parametrize("cancel,closes", [
    pytest.param("ignore", True, marks=pytest.mark.variant(
        "a bare cancel must close the standing plan draft, not only drop its grant")),
    pytest.param("drop the chart", False, marks=pytest.mark.variant("calling off a chart must spare the plan")),
])
def test_a_cancel_calls_off_the_plan_it_finds_standing(db, session, cancel, closes):
    say(db, session, "Make a planning doc.")
    assert plans.holding(db, "boss")["state"] == "writing"
    say(db, session, cancel)
    assert (plans.holding(db, "boss") is None) is closes    # its draft no longer holds work
    assert proposed() is not closes                         # and a proposal needs a new ask


@pytest.mark.variant("non-person text must never reach the model")
def test_only_typed_person_words_reach_the_model(db, session, monkeypatch):
    fake = model("1")
    monkeypatch.setattr(intent, "_ask", fake)
    agents.handle_hook(db, "boss", "prompt-submit",
                       {"prompt": agents.text_delivery("the plan doc is ready to build", "worker")})
    say(db, session, "ok so lets test the plan, please make a test one")
    assert proposed() and "worker" not in fake.calls[0] and "test one" in fake.calls[0]


def test_supervisor_revises_its_open_plan_without_a_new_ask(db, session):
    say(db, session, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    # r1 spent the person's ask; filling the template's empty sections is a revision, not a new doc.
    assert mcp_server.propose_plan(PLAN + "\n\n## Risks\n\nNone.", plan_id=pid).split()[2] == pid
    assert plans.get(db, pid)["rev"] == 2


def open_drafts(db) -> list[str]:
    return [r["id"] for r in db.conn.execute("SELECT id FROM plans WHERE state='writing' ORDER BY created_at, rowid")]


@pytest.mark.variant("a second request's text was written into the first one's draft")
def test_a_proposal_that_names_no_draft_is_refused_while_one_waits(db, session):
    say(db, session, "Make a planning doc for billing.", "Make another planning doc.")
    drafts = open_drafts(db)
    with pytest.raises(ToolError) as refused:
        mcp_server.propose_plan("# Search\n\n## Goal\n\nFind things.")
    assert refused.value.__cause__.code == "draft_waiting"
    assert all(d in str(refused.value) for d in drafts)     # the refusal lists what there is to fill
    assert open_drafts(db) == drafts                        # nothing was written into any of them
    assert mcp_server.propose_plan(PLAN, plan_id=drafts[-1]).split()[2] == drafts[-1]
    assert open_drafts(db) == drafts[:-1]


@pytest.mark.parametrize("answer,made", [
    pytest.param("1", True, marks=pytest.mark.variant("a new ask beside a draft must not be written into it")),
    pytest.param("0", False, marks=pytest.mark.variant("judged no new ask: the draft's permission isn't lent")),
])
def test_a_separate_plan_beside_a_waiting_draft_needs_its_own_ask(db, session, monkeypatch, answer, made):
    monkeypatch.setattr(intent, "_ask", model(answer))
    say(db, session, "Make a planning doc for billing.")
    [billing] = open_drafts(db)
    say(db, session, "Make the plan for search.")
    assert open_drafts(db) == [billing]
    try:
        written = mcp_server.propose_plan("# Search\n\n## Goal\n\nFind things.", plan_id="new").split()[2]
    except ToolError:
        written = None
    assert (written is not None) is made and written != billing
    assert open_drafts(db) == [billing] and plans.get(db, billing)["rev"] == 0


@pytest.mark.parametrize("meanwhile", [
    pytest.param("filled", marks=pytest.mark.variant("a race: a fill between a new ask and its draft lost the ask")),
    pytest.param("withdrawn", marks=pytest.mark.variant("a race: a withdrawal between a new ask and its draft lost it")),
])
def test_a_new_ask_gets_its_draft_when_another_closes_first(db, session, monkeypatch, meanwhile):
    say(db, session, "Make a planning doc for billing.")
    [billing] = open_drafts(db)
    begin = plans.begin

    def after_another(*args, **kwargs):     # between the ask's permission and its draft
        if meanwhile == "filled":
            mcp_server.propose_plan(PLAN, plan_id=billing)
        else:
            mcp_server.withdraw_plan(plan_id=billing)
        return begin(*args, **kwargs)

    monkeypatch.setattr(plans, "begin", after_another)
    say(db, session, "Make another planning doc.")
    [search] = open_drafts(db)
    assert search != billing


def test_a_failed_publication_leaves_no_permission_behind(db, session, monkeypatch):
    from brindle import doc_templates
    from brindle.service.errors import ServiceError

    monkeypatch.setattr(intent, "_ask", model("1"))
    say(db, session, "ok so lets test the plan, please make a test one")

    def fail(*args):
        raise ServiceError("unavailable", "the write failed", 503)

    with monkeypatch.context() as broken:
        broken.setattr(doc_templates, "start", fail)
        with pytest.raises(ToolError):
            mcp_server.propose_plan(PLAN)
    assert not db.conn.execute("SELECT 1 FROM visual_scoped_grants WHERE remaining>0").fetchone()
    assert proposed()       # the person's message is still theirs to spend


@pytest.mark.variant("a race: a proposal between the ask and its draft")
def test_a_proposal_before_the_draft_opens_is_told_to_name_it(db, session, monkeypatch):
    begin = plans.begin

    def after_a_proposal(*args, **kwargs):     # the supervisor proposes while the ask's draft is being opened
        monkeypatch.setattr(plans, "begin", begin)
        with pytest.raises(ToolError):
            mcp_server.propose_plan(PLAN)
        return begin(*args, **kwargs)

    monkeypatch.setattr(plans, "begin", after_a_proposal)
    say(db, session, "Make a planning doc.")
    assert len(open_drafts(db)) == 1      # one ask, one draft, opened once


@pytest.mark.variant("an approved plan in the session stopped a chat cancel reaching the new draft")
def test_a_chat_cancel_reaches_the_new_draft_after_an_approved_plan(db, session):
    say(db, session, "Make a planning doc.")
    built = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    plans.decide(db, built, 1, True, approval=PERSON_IN_APP, then_build=True)
    say(db, session, "Make another planning doc.")
    assert len(open_drafts(db)) == 1
    say(db, session, "Never mind, cancel the plan.")
    assert open_drafts(db) == [] and plans.get(db, built)["state"] == "approved"


@pytest.mark.variant("the classifier is down while a draft waits")
def test_an_unconfirmable_ask_leaves_the_waiting_draft_alone(db, session, monkeypatch):
    monkeypatch.setattr(intent, "_ask", model(None))
    say(db, session, "Make a planning doc for billing.")
    [billing] = open_drafts(db)
    say(db, session, "Write the plan for search.")
    with pytest.raises(ToolError) as refused:
        mcp_server.propose_plan("# Search\n\n## Goal\n\nFind things.", plan_id="new")
    assert refused.value.__cause__.code == "intent_unavailable"
    assert open_drafts(db) == [billing] and plans.get(db, billing)["rev"] == 0
    assert mcp_server.propose_plan(PLAN, plan_id=billing).split()[2] == billing


@pytest.mark.variant("restarts between a message's commit and its draft's: each ask survives on its own")
def test_a_restart_before_the_draft_opens_keeps_each_ask(db, session, monkeypatch):
    def gone(*args, **kwargs):      # the process exits between the message's commit and the draft's
        raise SystemExit

    with monkeypatch.context() as exiting:
        exiting.setattr(plans, "begin", gone)
        for text in ("Make a planning doc.", "Make another planning doc."):
            with pytest.raises(SystemExit):
                say(db, session, text)
    assert open_drafts(db) == []
    with pytest.raises(ToolError):      # opens each ask's draft, to be named
        mcp_server.propose_plan(PLAN)
    drafts = open_drafts(db)
    assert len(drafts) == 2
    for draft in drafts:
        mcp_server.propose_plan(PLAN, plan_id=draft)
    with pytest.raises(ToolError):      # once each
        mcp_server.propose_plan("# Unasked\n\n## Goal\n\nNobody asked.", plan_id="new")


@pytest.mark.parametrize("left_by", [
    pytest.param("a draft", marks=pytest.mark.variant("upgrade: a draft's stored grant")),
    pytest.param("a redirect", marks=pytest.mark.variant("upgrade: a Redirect's stored grant")),
    pytest.param("an unwritten ask", marks=pytest.mark.variant("upgrade: an ask nobody has written yet")),
])
def test_a_grant_stored_by_an_older_brindle_allows_only_what_was_unwritten(db, session, monkeypatch, left_by):
    from brindle import db as db_module

    if left_by != "an unwritten ask":
        say(db, session, "Make a planning doc.")
    if left_by == "a redirect":
        pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
        plans.decide(db, pid, 1, False, approval=PERSON_IN_APP)
    db.conn.execute("INSERT OR REPLACE INTO visual_scoped_grants VALUES ('boss',1,0,'plan')")
    before = open_drafts(db)
    db_module._set_up.pop(db.path)      # as the upgraded brindle's first open
    DB(db.path).conn.close()
    with pytest.raises(ToolError):
        mcp_server.propose_plan("# Other\n\n## Goal\n\nSomething else.", plan_id="new")
    assert (len(open_drafts(db)) > len(before)) is (left_by == "an unwritten ask")     # its draft, to name


@pytest.mark.variant("upgrade: asks recorded before they said whether they were a Yes")
def test_an_ask_table_without_its_offer_column_still_records_asks(db, session):
    from brindle import db as db_module

    db.conn.execute("ALTER TABLE visual_plan_asks DROP COLUMN offer")
    db_module._set_up.pop(db.path)      # as the upgraded brindle's first open
    DB(db.path).conn.close()
    say(db, session, "Make a planning doc.")
    assert len(open_drafts(db)) == 1


@pytest.mark.variant("an exit after the cancel was saved left its draft open to a proposal")
def test_a_saved_cancel_has_already_closed_its_draft(db, session, monkeypatch):
    say(db, session, "Make a planning doc.")
    [billing] = open_drafts(db)

    def gone(*args, **kwargs):      # the process exits right after the message's commit
        raise SystemExit

    monkeypatch.setattr(bus, "publish", gone)
    with pytest.raises(SystemExit):
        say(db, session, "Never mind, cancel the plan.")
    assert plans.get(db, billing)["state"] == "cancelled"


@pytest.mark.variant("an unrelated proposal spent the ask the person made for another plan")
def test_a_deferred_ask_is_not_spent_on_an_unrelated_proposal(db, session, monkeypatch):
    def judge(prompt, budget):      # says yes to any proposal it isn't told is about something else
        return "0" if "Payroll" in prompt else "1"

    monkeypatch.setattr(intent, "prefetch", lambda *args: [])
    monkeypatch.setattr(intent, "_ask", judge)
    say(db, session, "Make a planning doc for billing.", "Make the plan for search.")
    with pytest.raises(ToolError):
        mcp_server.propose_plan("# Payroll\n\n## Goal\n\nPay people.", plan_id="new")
    mcp_server.propose_plan("# Search\n\n## Goal\n\nFind things.", plan_id="new")
    assert len(plans.open_plans(db, "boss")) == 2


@pytest.mark.variant("a race: an old deferred draft and a newer ask")
def test_a_cancelled_ask_does_not_open_on_a_later_asks_behalf(db, session, monkeypatch):
    begin, held = plans.begin, []
    monkeypatch.setattr(plans, "begin", lambda *args, **kwargs: held.append((args, kwargs)))
    say(db, session, "Make a planning doc for billing.", "Never mind, cancel the plan.",
        "Make another planning doc.")
    cancelled, wanted = held
    assert begin(*cancelled[0], **cancelled[1]) is None
    assert begin(*wanted[0], **wanted[1])
    assert len(open_drafts(db)) == 1


def test_a_draft_opening_while_a_proposal_is_written_is_not_passed_by(db, session, monkeypatch):
    from brindle import doc_templates

    resolve = doc_templates.resolve

    def another_ask(**kwargs):      # after the proposal saw no draft, before it writes
        plans.begin(db, "boss")
        visual_offers._grant(db.conn, "boss", "plan")            # and leaves the proposal a permission
        return resolve(**kwargs)

    monkeypatch.setattr(doc_templates, "resolve", another_ask)
    with pytest.raises(ToolError) as refused:
        mcp_server.propose_plan(PLAN)
    assert refused.value.__cause__.code == "draft_waiting"
    assert [p["id"] for p in plans.open_plans(db, "boss")] == open_drafts(db)


def test_a_verdict_gone_stale_spends_no_other_drafts_permission(db, session, monkeypatch):
    monkeypatch.setattr(intent, "_ask", model("1"))
    say(db, session, "Make a planning doc for billing.", "Make the plan for search.")
    [billing] = open_drafts(db)
    check = intent.grant_from_recent

    def then_another_message(*args, **kwargs):
        grant = check(*args, **kwargs)
        say(db, session, "wait, hold on")
        return grant

    monkeypatch.setattr(intent, "grant_from_recent", then_another_message)
    with pytest.raises(ToolError):
        mcp_server.propose_plan("# Search\n\n## Goal\n\nFind things.", plan_id="new")
    assert open_drafts(db) == [billing] and [p["id"] for p in plans.open_plans(db, "boss")] == [billing]


@pytest.mark.parametrize("billing_then", [
    pytest.param("waiting", marks=pytest.mark.variant("a failed new ask must not overwrite the waiting draft")),
    pytest.param("filled", marks=pytest.mark.variant("filling another draft leaves the ask")),
    pytest.param("withdrawn", marks=pytest.mark.variant("withdrawing another draft leaves the ask")),
])
def test_a_failed_asks_draft_opens_at_the_next_proposal(db, session, monkeypatch, billing_then):
    from brindle import visuals

    say(db, session, "Make a planning doc for billing.")
    [billing] = open_drafts(db)

    def full(*args):
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(visuals, "_write_atomic", full)
        with pytest.raises(OSError):
            say(db, session, "Make another planning doc.")
    search = "# Search\n\n## Goal\n\nFind things."
    if billing_then == "filled":
        mcp_server.propose_plan(PLAN, plan_id=billing)
    elif billing_then == "withdrawn":
        mcp_server.withdraw_plan(plan_id=billing)
    with pytest.raises(ToolError):
        mcp_server.propose_plan(search, plan_id="new")
    [opened] = [d for d in open_drafts(db) if d != billing]
    assert mcp_server.propose_plan(search, plan_id=opened).split()[2] == opened
    assert open_drafts(db) == ([billing] if billing_then == "waiting" else [])
    with pytest.raises(ToolError):      # once only
        mcp_server.propose_plan("# Unasked\n\n## Goal\n\nNobody asked.", plan_id="new")


@pytest.mark.variant("a race: a newer ask lands while a cancel is applied")
def test_a_cancel_spares_a_draft_opened_after_it(db, session, monkeypatch):
    publish, newer = bus.publish, ["Make another planning doc."]

    def then_a_newer_ask(*args, **kwargs):     # between the cancel's commit and what it calls off
        publish(*args, **kwargs)
        if args[1] == "visual.offer_resolved" and newer:
            say(db, session, newer.pop())

    monkeypatch.setattr(bus, "publish", then_a_newer_ask)
    say(db, session, "Never mind, cancel the plan.")
    assert not newer and len(open_drafts(db)) == 1


@pytest.mark.parametrize("had_one", [
    pytest.param(False, marks=pytest.mark.variant(
        "an older cancel, read back from a transcript, reaches a draft asked for after it")),
    pytest.param(True, marks=pytest.mark.variant(
        "a newer draft stopped a late cancel reaching the one it was sent about")),
])
def test_a_late_reported_cancel_leaves_a_newer_draft(db, session, had_one):
    sent = time.time() - 5
    if had_one:
        visual_offers.person_spoke(db, session, "Make a planning doc.", typed=True, said_at=sent - 5)
    older = open_drafts(db)
    say(db, session, "Make another planning doc.")
    [newer] = [d for d in open_drafts(db) if d not in older]
    visual_offers.person_spoke(db, session, "Never mind, cancel the plan.", typed=True, said_at=sent)
    assert open_drafts(db) == [newer]


@pytest.mark.variant("a visual the classifier allowed spent the ask the person made for a plan")
def test_a_deferred_plan_ask_allows_no_visual(db, session, monkeypatch):
    from brindle import visuals
    from brindle.service.errors import ServiceError

    monkeypatch.setattr(intent, "prefetch", lambda *args: [])
    monkeypatch.setattr(intent, "_ask", model("1"))
    say(db, session, "Make a planning doc for billing.", "Make the plan for search.")
    with pytest.raises(ServiceError):
        visuals.publish(db, session, "Search", "<p>Search</p>")


@pytest.mark.variant("filling an older draft released the hold of a Yes whose own draft never opened")
def test_filling_an_older_draft_keeps_a_yes_without_its_draft(db, session, monkeypatch):
    from brindle import visuals

    db.add_autopilot("boss")
    db.update_autopilot("boss", goal="Billing")
    say(db, session, "Make a planning doc.")
    [older] = open_drafts(db)
    assert db.open_plan_offer("boss", "Billing", plans.OFFER_OPEN + "billing")

    def full(*args):
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(visuals, "_write_atomic", full)
        with pytest.raises(OSError):
            plans.answer_offer(db, "boss", "billing", True)
    mcp_server.propose_plan(PLAN, plan_id=older)
    # What task admission asks: work outside the older plan still waits on the Yes.
    assert plans.holding(db, "boss", "another-task") == {"offer": plans.OFFER_ACCEPTED}


@pytest.mark.variant("a replayed ask naming its subject was kept as a second, deferred ask")
def test_a_replayed_qualified_ask_allows_no_second_plan(db, session, monkeypatch):
    monkeypatch.setattr(intent, "prefetch", lambda *args: [])
    monkeypatch.setattr(intent, "_ask", model("1"))
    asked = time.time()
    for _ in range(2):
        visual_offers.person_spoke(db, session, "Make a planning doc for billing.", said_at=asked)
    [billing] = open_drafts(db)
    mcp_server.propose_plan(PLAN, plan_id=billing)
    with pytest.raises(ToolError):
        mcp_server.propose_plan("# Billing again\n\n## Goal\n\nInvoices.", plan_id="new")


@pytest.mark.variant("a proposal that named no ask spent the newest one, whichever it was about")
def test_a_proposal_names_the_ask_it_answers(db, session, monkeypatch):
    from brindle import visuals

    def full(*args):
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(visuals, "_write_atomic", full)
        with pytest.raises(OSError):
            say(db, session, "Make a planning doc for billing.")
    with pytest.raises(ToolError) as refused:
        mcp_server.propose_plan("# Search\n\n## Goal\n\nFind things.")
    assert refused.value.__cause__.code == "draft_waiting"
    [billing] = open_drafts(db)     # the ask has its draft now, for a proposal to name
    assert billing in str(refused.value) and plans.get(db, billing)["rev"] == 0


@pytest.mark.variant("a qualified ask the app didn't vouch for was never kept for the classifier to read")
def test_an_unvouched_qualified_ask_reaches_the_classifier(db, session, monkeypatch):
    monkeypatch.setattr(intent, "prefetch", lambda *args: [])
    monkeypatch.setattr(intent, "_ask", lambda prompt, budget: "1")
    say(db, session, "Make a planning doc.")
    visual_offers.person_spoke(db, session, "Make a planning doc for search.")     # native or web chat
    mcp_server.propose_plan("# Search\n\n## Goal\n\nFind things.", plan_id="new")
    assert len(plans.open_plans(db, "boss")) == 2


@pytest.mark.variant("another plan published first ended a waiting ask the classifier still had to read")
def test_a_qualified_ask_outlives_another_plans_draft(db, session, monkeypatch):
    monkeypatch.setattr(intent, "prefetch", lambda *args: [])
    monkeypatch.setattr(intent, "_ask", lambda prompt, budget: "1")
    say(db, session, "Make a planning doc.", "Make a plan for search.", "Make another plan.")
    assert len(open_drafts(db)) == 2
    for draft in open_drafts(db):
        mcp_server.propose_plan(PLAN, plan_id=draft)
    mcp_server.propose_plan("# Search\n\n## Goal\n\nFind things.", plan_id="new")
    assert len(plans.open_plans(db, "boss")) == 3
