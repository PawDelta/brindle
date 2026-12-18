"""A shared plan's @brindle question is saved once and reaches the supervisor once,
whichever answer along the way is lost."""

import copy
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import UUID

import pytest

from brindle.pro import doc_questions, shared_docs, shared_reader
from brindle.pro.auth import TransportError
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401
from test_plans import session  # noqa: F401
from test_shared_reader import DESIGN, DOC, ROUTE, SECTION, app, lib  # noqa: F401

TEXT = "@brindle why these workers?"
ASKS = {"comment": {"anchor": SECTION}, "reply": {"parent": 1}}


@pytest.fixture(autouse=True)
def delivery_jobs(monkeypatch):
    """Deliveries a read starts in the background: none runs unless the test runs it."""
    jobs = []
    monkeypatch.setattr(shared_reader, "_spawn_delivery", jobs.append)
    return jobs


class Website:
    """The Library's comment write with its replay rule: a key an author used before saves nothing."""

    def __init__(self, lib, keyed=True):
        self.lib, self.keyed, self.keys = lib, keyed, set()
        self.lose, self.arrives = 0, True       # answers to lose, and whether those writes are saved
        self.save = lib.calls.routes[f"POST {DESIGN}/comments"]
        lib.calls.routes[f"POST {DESIGN}/comments"] = self.comment
        lib.calls.routes[f"GET {DESIGN}"] = lambda *_: (200, self.view())

    def view(self):
        return {**self.lib.view(), "features": ["comment_idempotency"] if self.keyed else []}

    def comment(self, form, headers):
        assert not ("parent" in form and "question" in form)    # the website refuses the flag on a reply
        key = form.get("idempotency_key")
        assert self.keyed or key is None
        if (self.arrives or not self.lose) and (key is None or key not in self.keys):
            status, answer = self.save({k: v for k, v in form.items() if k != "idempotency_key"}, headers)
            if status != 200:
                return status, answer
            self.keys.add(key)
        if self.lose:
            self.lose -= 1
            raise TransportError("connection lost", network="offline")
        return 200, self.view()

    def teammate_posts(self, ask):
        """A teammate writes the same words in the same place."""
        self.save({"rev": self.lib.rev, "text": TEXT, **ask, **({} if "parent" in ask else {"question": True})}, {})
        self.items(ask)[-1]["author"] = "u_other"

    def items(self, ask):
        return self.lib.threads[0]["replies"] if "parent" in ask else self.lib.threads

    def mine(self, ask):
        return [item["id"] for item in self.items(ask) if item["author"] == "user_1" and item["text"] == TEXT]


@pytest.fixture
def asker(db, lib, session):
    """This account's running supervisor, on a design with one thread already."""
    boss, _ = session
    doc_questions.remember_session(db, boss, owner="user_1")
    lib.comment({"rev": 1, "anchor": SECTION, "text": "Please review this."}, {})
    return boss


def _ask(db, boss, ask, **extra):
    repo = db.get_workspace(boss.workspace_id).repo_root
    return {"rev": 1, "text": TEXT, "question": True, "repo": repo, "client_id": str(UUID(int=1)), **ask, **extra}


def _asked(db):
    return [tuple(row) for row in db.conn.execute("SELECT thread_id, state FROM doc_questions")]


@pytest.mark.parametrize("ask,keyed,lost", [
    pytest.param("comment", True, "app", marks=pytest.mark.variant("the app lost our answer, so its second send must not ask twice")),
    pytest.param("comment", True, "website", marks=pytest.mark.variant("the key finds the question the first send saved")),
    pytest.param("comment", True, "exit", marks=pytest.mark.variant("the next pass delivers what the last daemon saved")),
    pytest.param("reply", True, "app", marks=pytest.mark.variant("a reply's question is flagged only on this machine")),
    pytest.param("reply", True, "website", marks=pytest.mark.variant("a keyed replay of a reply is found in its thread")),
    pytest.param("reply", True, "exit", marks=pytest.mark.variant("a reply left by the last daemon is still a question")),
    pytest.param("comment", False, "app", marks=pytest.mark.variant("without keys the first answer names the question")),
    pytest.param("comment", False, "exit", marks=pytest.mark.variant("without keys the next pass has the id from the first answer")),
    pytest.param("reply", False, "app", marks=pytest.mark.variant("without keys a reply's id comes from its thread")),
    pytest.param("reply", False, "exit", marks=pytest.mark.variant("without keys a reply left by the last daemon has its id")),
])
def test_a_replayed_question_is_saved_and_delivered_once(app, db, lib, asker, monkeypatch, ask, keyed, lost):
    website, ask = Website(lib, keyed), ASKS[ask]
    body, before = _ask(db, asker, ask), db.pending_count(asker.id)
    if lost == "website":
        website.lose = 1
    with monkeypatch.context() as fault:
        if lost == "exit":      # the daemon is gone before the task it runs after its answer
            fault.setattr(doc_questions, "after_reply", lambda **_: None)
        assert app.post(f"{ROUTE}/comments", json=body).is_success
    website.teammate_posts(ask)
    if lost == "exit":
        assert not _asked(db)
        shared_docs.sync_open(db)       # nobody sends it again: the app had its answer
    assert app.post(f"{ROUTE}/comments", json=body).is_success
    shared_docs.sync_open(db)

    saved, = website.mine(ask)
    assert _asked(db) == [(saved, "sent")]
    assert db.pending_count(asker.id) == before + 1


@pytest.mark.parametrize("ask,saved,elsewhere", [
    pytest.param("reply", False, True, marks=pytest.mark.variant("another device's identical reply must not be taken for the lost one")),
    pytest.param("comment", False, True, marks=pytest.mark.variant("another device's identical thread must not be taken for the lost one")),
    pytest.param("reply", True, False, marks=pytest.mark.variant("one plausible saved reply is no proof that it is this question, so it isn't dispatched")),
    pytest.param("reply", False, False, marks=pytest.mark.variant("a lost send may still arrive, so it isn't sent again")),
])
def test_a_question_lost_by_a_library_without_keys_is_left_unconfirmed(app, db, lib, asker, delivery_jobs, ask, saved, elsewhere):
    website, ask = Website(lib, keyed=False), ASKS[ask]
    body, before = _ask(db, asker, ask), db.pending_count(asker.id)
    website.lose, website.arrives = 1, saved
    item, = app.post(f"{ROUTE}/comments", json=body).json()["outbox"]
    assert item["state"] == "waiting"
    if elsewhere:
        website.save({"rev": 1, "text": TEXT, **ask, **({} if "parent" in ask else {"question": True})}, {})
    there = website.mine(ask)

    for _ in range(2):
        item, = app.post(f"{ROUTE}/comments", json=body).json()["outbox"]
        assert item["state"] == "unconfirmed" and item["body"]["question"]
        app.get(ROUTE)          # a read offers its view as evidence for what is unconfirmed
        delivery_jobs.pop()()
        shared_docs.sync_open(db)
    assert website.mine(ask) == there
    assert not _asked(db) and db.pending_count(asker.id) == before
    assert app.get(ROUTE).json()["outbox"][0]["state"] == "unconfirmed"


@pytest.mark.variant("a second delivery during the first must leave it alone, not start a second supervisor")
def test_a_question_being_delivered_is_not_delivered_again(app, db, lib, asker, monkeypatch):
    website, before, starts = Website(lib), db.pending_count(asker.id), []
    started, release = Event(), Event()
    body = _ask(db, asker, ASKS["comment"], repo=None)      # no repo: a supervisor is started for it

    def start(*_):
        starts.append(1)
        started.set()
        assert release.wait(5)
        return asker

    monkeypatch.setattr(doc_questions, "_start", start)
    first = []
    with monkeypatch.context() as fault:
        fault.setattr(doc_questions, "after_reply", lambda **kwargs: first.append(kwargs))
        assert app.post(f"{ROUTE}/comments", json=body).is_success
    question, = website.mine(ASKS["comment"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        running = pool.submit(doc_questions.after_reply, **first[0])
        try:
            assert started.wait(5)
            second = pool.submit(lambda: app.post(f"{ROUTE}/comments", json=body).is_success)
            assert second.result(5)
            shared_docs.sync_open(db)
            assert _asked(db) == [(question, "starting")]
            assert db.pending_count(asker.id) == before
        finally:
            release.set()
        running.result()
    shared_docs.sync_open(db)
    assert len(starts) == 1
    assert _asked(db) == [(question, "sent")]
    assert db.pending_count(asker.id) == before + 1


@pytest.mark.variant("a daemon that ends while delivering must leave the question to the next one, not half claimed")
def test_a_question_cut_short_in_delivery_is_delivered_by_the_next_pass(app, db, lib, asker, monkeypatch):
    website, before, left = Website(lib), db.pending_count(asker.id), []

    def ends(*args, **kwargs):
        raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(doc_questions, "after_reply", lambda **kwargs: left.append(kwargs))
        app.post(f"{ROUTE}/comments", json=_ask(db, asker, ASKS["comment"]))
    with monkeypatch.context() as fault:
        fault.setattr(type(db), "enqueue", ends)
        fault.setattr(type(db), "enqueue_held", ends)
        with pytest.raises(SystemExit):
            doc_questions.after_reply(**left[0])
    assert db.pending_count(asker.id) == before
    shared_docs.sync_open(db)
    shared_docs.sync_open(db)
    assert db.pending_count(asker.id) == before + 1
    assert _asked(db) == [(website.mine(ASKS["comment"])[0], "sent")]


@pytest.mark.variant("a plan the asker can no longer read must not be fetched again on every pass")
def test_a_question_on_a_plan_taken_away_is_given_up(app, db, lib, asker, monkeypatch):
    website, reads = Website(lib), []
    with monkeypatch.context() as fault:
        fault.setattr(doc_questions, "after_reply", lambda **_: None)
        app.post(f"{ROUTE}/comments", json=_ask(db, asker, ASKS["comment"]))

    def taken_away(*_):
        reads.append(1)
        return 403, {"error": "forbidden"}

    lib.calls.routes[f"GET {DESIGN}"] = taken_away
    for _ in range(2):
        shared_docs.sync_open(db)
    assert len(reads) == 1
    assert _asked(db) == [(website.mine(ASKS["comment"])[0], "unavailable")]


@pytest.mark.variant("the same account asking the same words elsewhere: the replay can't tell them apart, so it guesses neither")
def test_a_replay_that_cannot_tell_its_question_apart_asks_nobody(app, db, lib, asker):
    website, ask = Website(lib), ASKS["comment"]
    website.lose = 1
    body, before = _ask(db, asker, ask), db.pending_count(asker.id)
    app.post(f"{ROUTE}/comments", json=body)
    website.save({"rev": 1, "text": TEXT, "question": True, **ask}, {})
    item, = app.post(f"{ROUTE}/comments", json=body).json()["outbox"]
    shared_docs.sync_open(db)
    either = website.mine(ask)
    assert len(either) == 2
    assert item["state"] == "unconfirmed" and item["body"]["maybe_threads"] == either
    assert not _asked(db) and db.pending_count(asker.id) == before

    # Asked again in the same words: that one is delivered, and is not a copy of the lost one.
    design = app.post(f"{ROUTE}/comments", json={**body, "client_id": str(UUID(int=2))}).json()
    again = website.mine(ask)[-1]
    assert _asked(db) == [(again, "sent")] and again not in either
    for shown in (design, app.get(ROUTE).json()):
        lost = next(i for i in shown["outbox"] if i["client_id"] == body["client_id"])
        assert lost["state"] == "unconfirmed" and lost["body"]["maybe_threads"] == either


@pytest.mark.variant("the plan was revised before the replay, so the saved question's passage has moved")
def test_a_replay_finds_its_question_after_the_passage_moved(app, db, lib, asker):
    website = Website(lib)
    website.lose = 1
    anchor = {"kind": "text", "section": "summary", "start": 0, "end": 7, "quote": "Workers"}
    body, before = _ask(db, asker, {"anchor": anchor}), db.pending_count(asker.id)
    app.post(f"{ROUTE}/comments", json=body)
    lib.rev = 2
    lib.threads[-1]["anchor"].update(start=20, end=27, state="moved")
    assert app.post(f"{ROUTE}/comments", json=body).is_success
    assert _asked(db) == [(lib.threads[-1]["id"], "sent")]
    assert db.pending_count(asker.id) == before + 1


@pytest.mark.parametrize("lost", [
    pytest.param("app", marks=pytest.mark.variant("the app lost our answer, so the visual must not be answered twice")), pytest.param("website", marks=pytest.mark.variant("the visual is answered once its question is found again"))])
def test_a_replayed_ask_for_a_visual_is_answered_once(app, db, lib, asker, lost):
    website, before = Website(lib), db.pending_count(asker.id)
    website.lose = int(lost == "website")
    body = _ask(db, asker, ASKS["comment"], text="@brindle show me the visual")
    assert app.post(f"{ROUTE}/comments", json=body).is_success
    assert app.post(f"{ROUTE}/comments", json=body).is_success
    shared_docs.sync_open(db)
    _, question = copy.deepcopy(lib.threads)
    assert len(question["replies"]) == 1
    assert db.pending_count(asker.id) == before


@pytest.mark.variant("an older app names no submission: two sends are two questions, each delivered")
def test_a_question_without_a_client_id_is_still_delivered(app, db, lib, asker):
    website, before = Website(lib), db.pending_count(asker.id)
    body = _ask(db, asker, ASKS["reply"], client_id=None)
    for _ in range(2):
        assert app.post(f"{ROUTE}/comments", json=body).is_success
    assert _asked(db) == [(i, "sent") for i in website.mine(ASKS["reply"])]
    assert db.pending_count(asker.id) == before + 2
