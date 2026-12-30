"""A plan as a design doc (brindle.plan_docs), through the daemon's routes:
revisions with sections and diagrams, anchored comment threads, suggestions
and direct edits, votes, and attachments, with assigns still held until the
person approves."""

import asyncio
import json
from uuid import uuid4

import conftest
import pytest
from starlette.testclient import TestClient

from brindle import agents, bus, mcp_server, plan_docs, plans, providers, spawn, visual_offers, visuals, wake
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon.app import build_app
from brindle.pro import doc_questions
from brindle.service import inbox
from brindle.service.errors import ServiceError
from test_plans import AUTH, DECISIONS, PLAN, TOKEN, messages, session, work  # noqa: F401 - fixture
from plan_drafts import waiting_draft

SUMMARY = "Workers run on a machine the customer controls. Code never passes through PawDelta."
QUOTE = "a machine the customer controls"
REAL_IS_ALIVE = agents.is_alive   # the session fixture replaces it
REAL_SILENT = wake.silent  # conftest disables silent delivery


async def _post_as_uvicorn_serves(app, path: str, body: dict, *, lost: bool = False) -> list[dict]:
    """One POST the way uvicorn serves it: once the response is complete,
    ``receive`` answers http.disconnect, so the daemon's Deadlines middleware
    has stopped the request's deadline before a background task runs.
    ``lost``: writing the response body fails, as when the client went away."""
    done = asyncio.Event()
    received: list[int] = []
    sent: list[dict] = []

    async def receive():
        received.append(1)
        if len(received) == 1:
            return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if lost and message["type"] == "http.response.body":
            raise OSError("the client went away")
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            done.set()
            loop = asyncio.get_running_loop()
            turn = loop.create_future()
            loop.call_soon(turn.set_result, None)
            await turn   # the listener takes the disconnect first, as it does under uvicorn
            assert spawn.current().stopped

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "headers": [(b"authorization", AUTH["Authorization"].encode()),
                         (b"content-type", b"application/json")],
             "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80)}
    await app(scope, receive, send)
    return sent


@pytest.mark.variant("drives the real ASGI route with a client disconnect after the reply: the expired-deadline handoff only shows up served this way")
def test_a_question_on_a_live_supervisors_plan_is_delivered_to_it(db, session, tmp_path, monkeypatch):
    """Regression (plan v_69a9d8236420): the question is delivered after the
    response is written, when the request's deadline is already stopped. The
    liveness check's tmux read was refused under it, so a live supervisor's
    plan got "couldn't start on this machine" and the supervisor nothing."""
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "# Cloud workers\n\nOne page.", sections=[
        {"id": "arch", "title": "Architecture", "kind": "mermaid", "markdown": "graph LR; app-->daemon"}], plan_id=waiting_draft(db))["id"]
    # The real liveness check, a tmux read through brindle.spawn, answered by a stand-in tmux: pane alive.
    fake_tmux = tmp_path / "tmux"
    if conftest._WINDOWS:     # a program: there is no sh to run a script. As psmux, it says which pane answers.
        fake_tmux = conftest._windows_program(
            fake_tmux, "import sys\npane = sys.argv[sys.argv.index('-t') + 1].replace(':.', '')\nprint(0, pane, sep='\\t')\n")
    else:
        fake_tmux.write_text("#!/bin/sh\necho 0\n")
        fake_tmux.chmod(0o755)
    monkeypatch.setenv("BRINDLE_TMUX_BIN", str(fake_tmux))
    monkeypatch.setattr(agents, "is_alive", REAL_IS_ALIVE)
    before = messages(db)

    question = {"rev": 1, "anchor": {"kind": "section", "section": "arch"}, "text": "was this supposed to render",
                "question": True, "submission_id": str(uuid4())}
    path = f"/v1/plans/{pid}/comments"
    # The first reply is lost after the comment is saved: nothing is sent, and the reader's
    # second submission delivers it.
    with pytest.raises(OSError):
        asyncio.run(_post_as_uvicorn_serves(build_app(TOKEN), path, question, lost=True))
    assert messages(db) == before
    assert asyncio.run(_post_as_uvicorn_serves(build_app(TOKEN), path, question))[0]["status"] == 200
    delivered = messages(db)
    assert len(delivered) > len(before) and question["text"] in delivered[-1]
    assert asyncio.run(_post_as_uvicorn_serves(build_app(TOKEN), path, question))[0]["status"] == 200
    assert messages(db) == delivered
    thread = plans.to_dto(db, plans.get(db, pid))["threads"][0]
    assert thread["question"] and not thread["replies"]
    plans.decide(db, pid, 1, False, approval=PERSON_IN_APP)
    verdict = messages(db)[-1]
    assert f"#{thread['id']}" in verdict and thread["text"] not in verdict


def test_question_can_be_replayed_if_daemon_exits_before_queueing(db, session, monkeypatch):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    question = "What runs on my machine?"
    tid = plan_docs.comment(db, pid, 1, {"kind": "section", "section": "lede"}, question, question=True)
    before = messages(db)
    pending = db.pending_count(boss.id)

    def exit_before_enqueue(*args, **kwargs):
        raise SystemExit

    with monkeypatch.context() as fault:
        fault.setattr(type(db), "enqueue", exit_before_enqueue)
        fault.setattr(type(db), "enqueue_held", exit_before_enqueue)
        with pytest.raises(SystemExit):
            doc_questions.after_reply(plan_id=pid, thread_id=tid)
    assert messages(db) == before

    doc_questions.after_reply(plan_id=pid, thread_id=tid)
    doc_questions.after_reply(plan_id=pid, thread_id=tid)
    assert db.pending_count(boss.id) == pending + 1
    assert question in messages(db)[-1]


@pytest.mark.variant("a reply must reach the supervisor whether it started the thread or answered in it")
@pytest.mark.parametrize("parent_kind", ["answer", "note", "unanswered"])
def test_person_reply_reaches_supervisor_and_skips_send_back(db, session, parent_kind, monkeypatch):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    path = f"/v1/plans/{pid}/comments"
    anchor = {"kind": "section", "section": "lede"}
    people_thread = plan_docs.comment(db, pid, 1, anchor, "A note between people.",
                                      author=plan_docs.TEAMMATE + "reviewer")
    if parent_kind == "note":
        supervisor_thread = plan_docs.comment(db, pid, 1, anchor, "A supervisor note.", author=plan_docs.SUPERVISOR)
    else:
        supervisor_thread = plan_docs.comment(db, pid, 1, anchor, "Which orgs?", question=True)
        if parent_kind == "answer":
            plans.reply(db, boss, pid, supervisor_thread, "All of them.")
    before = messages(db)
    pending = db.pending_count(boss.id)

    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        plain = client.post(path, json={"parent": people_thread, "text": "I read the note."})
        assert plain.status_code == 200
        assert messages(db) == before
        verdict = plan_docs.pending(db, plans.get(db, pid))
        assert any("I read the note." in line for line in verdict[0])

        follow_up = "Does that include new orgs?"
        reply = client.post(path, json={"parent": supervisor_thread, "text": follow_up})
        assert reply.status_code == 200

    assert db.pending_count(boss.id) == pending + 1
    assert plan_docs.pending(db, plans.get(db, pid)) == verdict
    assert any(follow_up in prompt and f"#{supervisor_thread}" in prompt and "reply_plan_thread" in prompt
               for prompt in messages(db)[len(before):])
    plans.reply(db, boss, pid, supervisor_thread, "Yes, new orgs count.")
    threads = plans.to_dto(db, plans.get(db, pid))["threads"]
    thread = next(t for t in threads if t["id"] == supervisor_thread)
    assert thread["replies"][-2]["question"]
    assert [(r["author"], r["text"]) for r in thread["replies"][-2:]] == [
        (plan_docs.PERSON, follow_up), (plan_docs.SUPERVISOR, "Yes, new orgs count."),
    ]

    # A reply that says @brindle brings the supervisor into a thread between people.
    before = messages(db)
    pending = db.pending_count(boss.id)
    asked = "@brindle is this settled?"
    ask = {"parent": people_thread, "text": asked, "question": True, "submission_id": str(uuid4())}
    with pytest.raises(OSError):
        asyncio.run(_post_as_uvicorn_serves(build_app(TOKEN), path, ask, lost=True))
    assert messages(db) == before
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        assert client.post(path, json=ask).status_code == 200
        delivered = messages(db)
        assert db.pending_count(boss.id) == pending + 1
        assert any(asked in prompt and f"#{people_thread}" in prompt for prompt in delivered[len(before):])
        replay = client.post(path, json=ask)
        assert replay.status_code == 200
        replies = next(t for t in replay.json()["threads"] if t["id"] == people_thread)["replies"]
        assert sum(reply["text"] == asked for reply in replies) == 1
    assert messages(db) == delivered
    plans.reply(db, boss, pid, people_thread, "Still reviewing.")
    # It went to the supervisor now: the next Send back doesn't hand it over again.
    assert plan_docs.pending(db, plans.get(db, pid)) == verdict

    # As with a question thread, one the supervisor couldn't take gets a note to ask again, and
    # Send back doesn't carry it.
    monkeypatch.setattr(agents, "is_alive", lambda agent: False)
    missed = "@brindle and this one?"
    refused = {"rev": 1, "anchor": anchor, "text": "Who owns the rollout?", "question": True,
               "submission_id": str(uuid4())}
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        assert client.post(path, json={"parent": people_thread, "text": missed, "question": True}).status_code == 200
        assert client.post(path, json={"parent": supervisor_thread, "text": "Any exceptions?"}).status_code == 200
        assert client.post(path, json=refused).status_code == 200
        # Submitted again: its refusal was its delivery, so no second note.
        assert client.post(path, json=refused).status_code == 200
    # Read after the replay's background work: its reply was built before that ran.
    threads = plans.to_dto(db, plans.get(db, pid))["threads"]
    asked = next(t for t in threads if t["text"] == refused["text"])
    assert [r["author"] for r in asked["replies"]] == ["system"]
    assert not asked["sent"]   # no verdict carried it
    for tid in (people_thread, supervisor_thread):
        replies = next(t for t in threads if t["id"] == tid)["replies"]
        assert [r["author"] for r in replies[-2:]] == [plan_docs.PERSON, "system"]
        assert replies[-1]["failed_question_id"] == replies[-2]["id"]
        assert not replies[-2]["sent"]
    assert plan_docs.pending(db, plans.get(db, pid)) == verdict


@pytest.mark.variant("resolving a comment hides its unsent replies until reopened, unlike accepting a suggestion")
def test_send_back_replies_after_resolve_and_reopen(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    thread = plan_docs.comment(db, pid, 1, {"kind": "section", "section": "s1"}, "Check scope.")
    reply = plan_docs.comment(db, pid, 1, None, "Include new orgs.", parent=thread)
    plan_docs.comment(db, pid, 1, None, "Delivery failed.", parent=thread, author="system")
    suggestion = plan_docs.suggest(db, pid, 1, "s1", 0, "", "Today, ")
    follow_up = plan_docs.comment(db, pid, 1, None, "Also update the rollout.", parent=suggestion)
    plan_docs.accept(db, pid, suggestion, 1)
    plan = plans.get(db, pid)

    plan_docs.resolve(db, pid, thread, author=plan_docs.PERSON)
    assert plan_docs.pending(db, plan)[2] == [follow_up]
    plan_docs.resolve(db, pid, thread, resolved=False, author=plan_docs.PERSON)
    assert plan_docs.pending(db, plan)[2] == [thread, reply, follow_up]


@pytest.mark.variant("a comment committed just before the verdict must reach the supervisor's wake prompt")
def test_send_back_comments_saved_before_the_verdict(db, session, monkeypatch):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    path = f"/v1/plans/{pid}"
    db.conn.execute("UPDATE agents SET headless=0 WHERE id=?", (boss.id,))
    monkeypatch.setattr(wake, "silent", REAL_SILENT)
    wake.arm_poke(boss.id)
    feedback = "Keep the presets private to each org."
    guard = plan_docs.revision_guard

    def finish_post(db, plan_id):
        # The comment request finishes while Send back is preparing its transaction.
        with TestClient(build_app(TOKEN), headers=AUTH) as other:
            posted = other.post(path + "/comments", json={
                "rev": 1, "anchor": {"kind": "section", "section": "lede"}, "text": feedback})
            assert posted.status_code == 200
        return guard(db, plan_id)

    first = "Explain how to migrate existing presets."
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        posted = client.post(path + "/comments", json={
            "rev": 1, "anchor": {"kind": "section", "section": "s1"}, "text": first})
        assert posted.status_code == 200
        monkeypatch.setattr(plan_docs, "revision_guard", finish_post)
        sent = client.post(path + "/decide", json={
            "rev": 1, "approved": False, "picks": {}, "comments": [], "note": ""})
        assert sent.status_code == 200
    assert wake.poke_path(boss.id).read_text()
    prompt, _ = wake.take(db, db.get_agent(boss.id))
    assert prompt.count(first) == 1
    assert prompt.count(feedback) == 1
    assert [t["sent"] for t in sent.json()["threads"]] == [True, True]


@pytest.mark.variant("regression: a revision must publish an event to the open plan reader; failed on base")
def test_supervisor_revision_notifies_the_open_plan_reader(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    cursor = db.conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]

    plans.decide(db, pid, 1, False, note="Please revise.", approval=PERSON_IN_APP)
    mcp_server.propose_plan(PLAN + "\n\nRevised.", plan_id=pid)

    events = bus.tail(db, cursor, kinds=("visual.plan_changed",), root_id="boss")
    assert [(event["payload"]["visual"], event["payload"]["rev"]) for event in events] == [(pid, 2)]
    assert [(item.kind, item.visual_kind) for item in inbox.items(db, None) if item.visual_id == pid] == [
        ("visual", "plan"),
    ]


def test_the_person_reviews_a_design_doc_through_the_routes(db, session, tmp_path):
    boss, started = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    with pytest.raises(ServiceError) as refused:
        plans.propose(db, boss, "# Cloud", sections=[{"title": "Flow", "kind": "svg",
                                                      "markdown": '<svg onload="steal()"></svg>'}])
    assert (refused.value.code, refused.value.http_status) == ("invalid", 400)
    drawing = '<svg viewBox="0 0 9 9"><use href="#r"/><rect id="r" width="4" fill="url(#g)"/></svg>'
    pid = plans.propose(db, boss, "# Cloud workers\n\nOne page.", DECISIONS, sections=[
        {"id": "summary", "title": "Summary", "markdown": SUMMARY},
        {"id": "arch", "title": "Architecture", "kind": "mermaid", "markdown": "graph LR; app-->daemon",
         "caption": "Figure 1"},
        {"id": "flow", "title": "Flow", "kind": "svg", "markdown": drawing},
    ], plan_id=waiting_draft(db))["id"]
    asyncio.run(mcp_server.assign("developer", "build it", **work(db)))
    folder =tmp_path / ".brindle" / "attachments"
    folder.mkdir(parents=True)
    (folder / "costs.png").write_bytes(b"png")
    costs = str(folder / "costs.png")

    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        def post(path, **body):
            return client.post(f"/v1/plans/{pid}{path}", json=body)

        got = client.get(f"/v1/plans/{pid}").json()
        assert [(s["id"], s["kind"]) for s in got["sections"]][:3] == [
            ("summary", "markdown"), ("arch", "mermaid"), ("flow", "svg")]
        assert got["sections"][1]["caption"] == "Figure 1" and got["can_edit"]
        # An SVG edit that would run or load something is refused, however it is spelled
        # (reviewer's probes: an animated href to an external image, an entity-encoded javascript URL).
        for probe in ('<svg xmlns="http://www.w3.org/2000/svg"><image><set attributeName="href" '
                      'to="https://example.invalid/pixel.png"/></image></svg>',
                      '<svg><a><animate attributeName="href" to="&#106;avascript:alert(1)"/></a></svg>',
                      '<svg><rect fill="u&#114;l(https://example.invalid/x)"/></svg>',
                      r'<svg><rect fill="u\72l(https://example.invalid/paint.svg#g)"/></svg>'):   # a CSS escape
            r = post("/edit", rev=1, section="flow", before=drawing, after=probe)
            assert r.status_code == 400, probe
        assert [r["rev"] for r in client.get(f"/v1/plans/{pid}").json()["revisions"]] == [1]

        # Comments on a text range, a diagram and a decision (with a file); a quote not in the text is refused.
        start = SUMMARY.index(QUOTE)
        post("/comments", rev=1, anchor={"kind": "text", "section": "summary", "start": start, "quote": QUOTE},
             text="Does a rented VM count?")
        post("/comments", rev=1, anchor={"kind": "diagram", "section": "arch"}, text="Label the arrows.")
        post("/comments", rev=1, anchor={"kind": "decision", "decision": "d1", "option": "repo"}, text="Repo first.",
             attachments=[costs])
        assert post("/comments", rev=1, anchor={"kind": "text", "section": "summary", "quote": "not there"},
                    text="?").status_code == 409
        text_t, diagram_t, decision_t = (t["id"] for t in client.get(f"/v1/plans/{pid}").json()["threads"])
        post("/comments", parent=text_t, text="Any machine they hold the keys to.")
        post(f"/threads/{diagram_t}/resolve")

        # Suggestions and a direct edit: each change the person makes is a new revision.
        # Insertions are placed by the text around them: one whose surroundings the edit
        # changes conflicts, one past the edit moves with its text.
        post("/suggestions", rev=1, section="summary", start=0, before="", after="Today, ")
        post("/suggestions", rev=1, section="summary", start=SUMMARY.index("."), before="", after=" at all",
             text="Clearer.")
        post("/suggestions", rev=1, section="summary", start=0, before="Workers", after="Hosts")
        assert post("/edit", rev=1, section="summary", start=0, before="Workers run",
                    after="Workers always run").json()["rev"] == 2
        assert post("/edit", rev=1, section="summary", start=0, before="Workers", after="W").status_code == 409
        conflict, keep, drop = (t["id"] for t in client.get(f"/v1/plans/{pid}").json()["threads"][3:])
        assert post(f"/threads/{conflict}/accept", rev=2).status_code == 409
        post(f"/threads/{drop}/reject")
        got = post(f"/threads/{keep}/accept", rev=2).json()
        assert got["rev"] == 3 and got["sections"][0]["markdown"] == (
            "Workers always run on a machine the customer controls at all. Code never passes through PawDelta.")
        assert [(r["rev"], r["author"], r["source"]) for r in got["revisions"]] == [
            (1, "supervisor", "proposal"), (2, "person", "edit"), (3, "person", "suggestion")]
        assert client.get(f"/v1/plans/{pid}/revisions/1").json()["sections"][0]["markdown"] == SUMMARY
        threads = {t["id"]: t for t in got["threads"]}
        assert threads[text_t]["anchor"]["state"] == "moved"
        assert threads[text_t]["anchor"]["start"] == got["sections"][0]["markdown"].index(QUOTE)
        assert threads[text_t]["replies"][0]["text"] == "Any machine they hold the keys to."
        assert [threads[i]["status"] for i in (diagram_t, keep, drop)] == ["resolved", "accepted", "rejected"]
        assert threads[decision_t]["attachments"] == ["costs.png"]
        assert threads[text_t]["replies"][0]["sent"] is False

        # Confirming a decision shapes the verdict; Request changes carries the doc to the supervisor.
        got = post("/confirm", rev=3, decision="d1", option="repo").json()
        assert (got["decisions"][0]["votes"], got["decisions"][0]["confirmed"]) == ({"repo": ["person"]}, "repo")
        got = post("/decide", rev=3, approved=False, note="See the numbers.", attachments=[costs]).json()
        assert got["state"] == "redirected" and got["verdict"]["attachments"] == ["costs.png"]
        # The person's edits moved the plan to r3; its Inbox card is still at the visual's own revision.
        told = [e["payload"] for e in bus.tail(db, 0) if e["kind"] == "visual.answered"][-1]
        assert (told["rev"], told["visual_rev"]) == (3, visuals.get(db, pid)["rev"]) and told["visual_rev"] < 3
        assert got["verdict"]["picks"] == {"d1": "repo"}
        said = messages(db)[-1]
        assert "Does a rented VM count?" in said and "Repo first." in said
        assert providers.PROVIDERS["claude"].format_attachment(costs) in said   # the path as the CLI is told it
        assert "Label the arrows." not in said             # resolved: not carried
        assert said in mcp_server.read_messages()
        assert [t["sent"] for t in got["threads"]][:3] == [True, False, True]
        assert got["threads"][0]["replies"][0]["sent"] is True   # the verdict carried the reply too
        assert post("/edit", rev=3, section="summary", start=0, before="Workers", after="W").status_code == 409
        assert started == []

        # The supervisor's next revision; approving it releases the held assign.
        plans.propose(db, boss, "# Cloud workers", title="Cloud workers with quotas", plan_id=pid, base="r3", sections=[
            {"id": "summary", "title": "Summary", "markdown": got["sections"][0]["markdown"]}])
        history = client.get(f"/v1/plans/{pid}").json()["revisions"]
        assert [(r["rev"], r["title"]) for r in history] == [
            (1, "Cloud workers"), (2, "Cloud workers"), (3, "Cloud workers"), (4, "Cloud workers with quotas"),
        ]
        assert post("/decide", rev=4, approved=True).json()["state"] == "approved"
    assert started == ["build it"]


def test_a_plan_from_before_revisions_stays_readable_and_keeps_its_history(db, session):
    """Plans with missing revision rows or titles retain the current visual's
    title when an edit or a supervisor proposal replaces the revision."""
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    title = "Per-team presets"
    pid = mcp_server.propose_plan(PLAN, title=title, plan_id=waiting_draft(db)).split()[2]
    db.conn.execute("DELETE FROM plan_revisions")          # as an older brindle left it
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        def section(rev, n):
            return client.get(f"/v1/plans/{pid}/revisions/{rev}").json()["sections"][n]["markdown"]

        got = client.get(f"/v1/plans/{pid}").json()
        assert [s["id"] for s in got["sections"]][:2] == ["s1", "s2"] and [r["rev"] for r in got["revisions"]] == [1]
        got = client.post(f"/v1/plans/{pid}/edit", json={"rev": 1, "section": "s2", "before": "Two workers.",
                                                           "after": "Three workers."}).json()
        assert [(r["rev"], r["title"]) for r in got["revisions"]] == [(1, title), (2, title)]
        assert (section(1, 1), section(2, 1)) == ("Two workers.", "Three workers.")

        db.conn.execute("DELETE FROM plan_revisions WHERE plan_id=? AND rev=1", (pid,))
        db.conn.execute("UPDATE plan_revisions SET title=NULL WHERE plan_id=? AND rev=2", (pid,))
        assert client.get(f"/v1/plans/{pid}").json()["revisions"][0]["title"] == title
        earliest = client.get(f"/v1/plans/{pid}/revisions/2/changes")
        assert earliest.status_code == 200
        retained = earliest.json()
        assert retained["revision"]["sections"][1]["markdown"] == "Three workers."
        assert retained["previous"] is None and not retained["baseline_available"]
        assert retained["changes"] == []
        client.post(f"/v1/plans/{pid}/decide", json={"rev": 2, "approved": False, "note": "Fewer."})
        mcp_server.propose_plan(PLAN.replace("Two workers.", "One worker."), plan_id=pid)
        got = client.get(f"/v1/plans/{pid}").json()
        assert [(r["rev"], r["title"]) for r in got["revisions"]] == [(2, title), (3, "Org presets")]
        assert (section(2, 1), section(3, 1)) == ("Three workers.", "One worker.")
        assert client.get(f"/v1/plans/{pid}/revisions/2/changes").json()["revision"]["rev"] == 2
        assert client.get(f"/v1/plans/{pid}/revisions/3/changes").json()["previous"]["rev"] == 2
        db.conn.execute("UPDATE plan_revisions SET rev=4 WHERE plan_id=? AND rev=3", (pid,))
        db.conn.execute("UPDATE plans SET rev=4 WHERE id=?", (pid,))
        assert client.get(f"/v1/plans/{pid}/revisions/4/changes").json()["previous"]["rev"] == 2
