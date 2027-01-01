import json
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from brindle import agents, bus, claude_scratch, git, identity_lock, mcp_server, plans, providers, visual_offers, visuals
from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace
from brindle.pro import doc_questions, shared_docs
from brindle.service import inbox
from brindle.service.errors import ServiceError

TOKEN = "t" * 43
AUTH = {"Authorization": f"Bearer {TOKEN}"}
OPTIONS = [{"id": "A", "label": "Tag first"}, {"id": "B", "label": "Gate on CI"}]
SECRET = "api_key = " + "Zq8vR2mK7pX4tL9w" + "B3nY6cH1"   # secret-shaped, not a real one
REAL_CONSUME = visual_offers.consume


@pytest.fixture
def session(db, tmp_path, monkeypatch):
    """A supervisor (headless, so a message is queued in the db) and its worker."""
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    # These tests exercise page storage and revisions; consent is covered in test_visual_offers.
    monkeypatch.setattr(visual_offers, "consume", lambda c, root, kind: None)
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: True)
    repo = tmp_path / "repo"
    ws = Workspace("ws1", str(repo), "main", "main", "main", None, str(repo), None, "brindle-ws1", time.time())
    db.add_workspace(ws)
    boss = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "%1", None, time.time(),
                 headless=1)
    worker = Agent("w1", ws.id, "developer", "claude", "boss", "assign", "processing", "%2", None, time.time())
    db.add_agent(boss)
    db.add_agent(worker)
    return ws, boss, worker


@pytest.fixture
def client():
    with TestClient(build_app(TOKEN), headers=AUTH) as c:
        yield c


def test_docs_list_leaves_out_page_html(db, session, client, monkeypatch):
    _, boss, worker = session
    html = ('<fieldset data-choice="release" data-question="When?">'
            '<button data-option="A">Today</button><button data-option="B">Tomorrow</button>'
            '</fieldset>')
    visual = visuals.publish(db, worker, "Release", html)

    listed = client.get(f"/v1/sessions/{boss.id}/visuals")
    assert listed.status_code == 200
    row, = listed.json()
    assert row["id"] == visual["id"]
    assert row["choices"][0]["id"] == "release"
    assert row.get("inline_html") is None
    assert "<fieldset" not in listed.text

    path = f"/v1/visuals/{row['id']}/r/{row['rev']}"
    page = client.get(path)
    assert page.status_code == 200
    assert page.text == html

    monkeypatch.setattr(identity_lock, "locked_by", lambda root: "other@example.com" if root == boss.id else None)
    locked = client.get(path)
    assert locked.status_code == 403
    assert locked.json()["error"]["code"] == "locked"


@pytest.mark.parametrize("declared", [True, pytest.param(False, marks=pytest.mark.variant(
    "HTML-only groups must be discovered and validated without a choices argument"))])
def test_inline_choices_deliver_every_group_once(db, session, client, declared):
    _, boss, worker = session
    groups = [{"id": gid, "question": question, "options": OPTIONS}
              for gid, question in [("sharing", "Access?"), ("layout", "Layout?")]]
    html = "".join(f'<fieldset data-choice="{g["id"]}" data-question="{g["question"]}">'
                   '<button data-option="A">Tag first</button><button data-option="B">Gate on CI</button>'
                   '</fieldset>' for g in groups)
    v = visuals.publish(db, worker, "Design", html, **({"choices": groups} if declared else {}))
    visuals.mark_read(db, v["id"], 1)
    assert [row["id"] for row in visuals.inbox_pending(db, None)] == [v["id"]]
    for invalid in [{"sharing": "A"}, {"sharing": "A", "layout": "unknown"}]:
        assert client.post(f"/v1/visuals/{v['id']}/answer", json={"rev": 1, "picks": invalid}).status_code == 400
    assert visuals.get(db, v["id"])["answer"] is None
    picks = {"sharing": "A", "layout": "B"}
    response = client.post(f"/v1/visuals/{v['id']}/answer",
                           json={"rev": 1, "picks": picks, "note": "Keep it simple"})
    assert response.status_code == 200
    assert response.json()["answer"]["picks"] == picks
    assert visuals.get(db, v["id"])["answer"]["picks"] == picks
    bodies = [r["body"] for r in db.conn.execute("SELECT body FROM inbox WHERE agent_id=?", (boss.id,))]
    assert len(bodies) == 1
    assert all(text in bodies[0] for text in ["sharing", "Access?", "Tag first", "layout", "Layout?", "Gate on CI", "Keep it simple"])
    assert client.post(f"/v1/visuals/{v['id']}/answer", json={"rev": 1, "picks": picks}).status_code == 409


@pytest.mark.parametrize("caller,html,options,enabled,refused", [
    pytest.param("w1", "<p>ok</p>", OPTIONS, True, None, marks=pytest.mark.variant(
        "a worker's requested visual must be stored in its supervisor's session")),
    # A named id: pytest puts a test's id in an environment variable, which Windows caps at 32767 characters.
    pytest.param("w1", "x" * (visuals.MAX_BYTES + 1), None, True, "too_big", id="too-big"),
    ("w1", "<p>ok</p>", [{"id": "A", "label": "a"}, {"id": "A", "label": "b"}], True, "invalid"),
    ("w1", f"<p>{SECRET}</p>", None, True, "secret"),
    (None, "<p>ok</p>", None, True, "invalid"),
    pytest.param("w1", "<p>ok</p>", None, False, "not_enabled", marks=pytest.mark.variant(
        "the environment kill switch must refuse publication without leaving a visual row")),
])
def test_publish_refuses_each_bad_page(db, session, monkeypatch, caller, html, options, enabled, refused):
    ws, boss, worker = session
    if not enabled:
        monkeypatch.setenv("BRINDLE_VISUALS", "0")
    who = db.get_agent(caller) if caller else None
    if refused:
        with pytest.raises(ServiceError) as e:
            visuals.publish(db, who, "Release flow", html, "Which flow?" if options else None, options)
        assert e.value.code == refused
        assert db.conn.execute("SELECT COUNT(*) FROM visuals").fetchone()[0] == 0
        return
    v = visuals.publish(db, who, "Release flow", html, "Which flow?", options)
    # A worker publishes into its supervisor's session, in a folder git ignores.
    assert (v["root_id"], v["by_agent"], v["rev"]) == ("boss", "w1", 1)
    assert visuals.page_path(ws.repo_root, "boss", v["id"], 1).read_text() == html
    assert (visuals.store_root(ws.repo_root) / ".gitignore").exists()


def test_publish_visual_from_a_file(db, session, tmp_path, monkeypatch):
    ws, boss, worker = session
    worktree = tmp_path / "worker"
    worktree.mkdir()
    db.conn.execute("UPDATE workspaces SET path=? WHERE id=?", (str(worktree), ws.id))
    db.conn.commit()
    monkeypatch.setenv("BRINDLE_AGENT_ID", boss.id)
    # Platform temp roots may be aliases, such as macOS /tmp -> /private/tmp.
    temp_alias = tmp_path / "temp-alias"
    temp_alias.symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(temp_alias))
    scratchpad = (tmp_path / claude_scratch.folder_name() / claude_scratch.project_names(str(worktree))[0]
                  / "session" / "scratchpad")
    scratchpad.mkdir(parents=True)
    page = worktree / "page.html"
    html = '<p>café</p><img src="data:image/png;base64,aGk=">'
    page.write_text(html, encoding="utf-8")
    scratch_page = scratchpad / "page.html"
    scratch_page.write_text(html, encoding="utf-8")
    inside_link = worktree / "inside.html"
    inside_link.symlink_to(page)

    monkeypatch.setattr(visual_offers, "consume", REAL_CONSUME)
    for source in (page, scratch_page, inside_link.relative_to(worktree)):
        visual_offers.person_spoke(db, boss, "show this page", typed=True)
        mcp_server.publish_visual("Page", html_path=str(source), asked="show this page")
        v = visuals.for_session(db, boss.id)[-1]
        assert visuals.page_path(ws.repo_root, boss.id, v["id"], 1).read_text(encoding="utf-8") == html

    outside = tmp_path / "outside.html"
    outside.write_text("outside", encoding="utf-8")
    repo_page = Path(ws.repo_root) / "page.html"
    repo_page.write_text("other checkout", encoding="utf-8")
    escaped = worktree / "escaped.html"
    escaped.symlink_to(outside)
    scratch_escape = scratchpad / "escaped.html"
    scratch_escape.symlink_to(outside)
    outside_session = tmp_path / "outside-session"
    outside_scratchpad = outside_session / "scratchpad"
    outside_scratchpad.mkdir(parents=True)
    outside_scratch_page = outside_scratchpad / "page.html"
    outside_scratch_page.write_text("outside scratchpad", encoding="utf-8")
    linked_session = scratchpad.parent.parent / "linked-session"
    linked_session.symlink_to(outside_session, target_is_directory=True)
    real_read = Path.read_text

    def guarded_read(path, *args, **kwargs):
        assert path.resolve() not in (outside.resolve(), repo_page.resolve(), outside_scratch_page.resolve(),
                                     tmp_path / "outside-project" / "session" / "scratchpad" / "page.html"), \
            "outside file must never be read"
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read)
    for source in (outside, escaped, scratch_escape, repo_page, linked_session / "scratchpad" / "page.html"):
        with pytest.raises(ToolError):
            mcp_server.publish_visual("Page", html_path=str(source), asked="show this page")
    # The project ancestor can redirect scratchpad discovery too.
    project = scratchpad.parent.parent
    moved_project = tmp_path / "outside-project"
    project.rename(moved_project)
    project.symlink_to(moved_project, target_is_directory=True)
    with pytest.raises(ToolError):
        mcp_server.publish_visual("Page", html_path=str(scratch_page), asked="show this page")
    project.unlink()
    moved_project.rename(project)
    for kwargs in ({}, {"html": html, "html_path": str(page)}):
        with pytest.raises(ToolError):
            mcp_server.publish_visual("Page", **kwargs)
    for source in (worktree / "missing.html", worktree):
        with pytest.raises(ToolError):
            mcp_server.publish_visual("Page", html_path=str(source))
    page.write_bytes(b"\xff")
    with pytest.raises(ToolError):
        mcp_server.publish_visual("Page", html_path=str(page))
    for content, code in (("x" * (visuals.MAX_BYTES + 1), "too_big"), (SECRET, "secret")):
        page.write_text(content, encoding="utf-8")
        with pytest.raises(ToolError) as refused:
            mcp_server.publish_visual("Page", html_path=str(page))
        assert refused.value.__cause__.code == code
    page.write_text(html, encoding="utf-8")
    with pytest.raises(ToolError) as refused:
        mcp_server.publish_visual("Page", html_path=str(page))
    assert refused.value.__cause__.code == "visual_request_required"
    monkeypatch.delenv("BRINDLE_AGENT_ID")
    monkeypatch.setattr(mcp_server, "_caller", lambda db: (None, ws))
    with pytest.raises(ToolError):
        mcp_server.publish_visual("Page", html_path=str(page))
    assert len(visuals.for_session(db, boss.id)) == 3


def test_note_only_answers_reach_the_supervisor(db, session, client):
    _, boss, worker = session
    for via_route in (False, True):
        question = "Which rollout?" if via_route else "Which flow?"
        v = visuals.publish(db, worker, "Release flow", "<p>flow</p>", question, OPTIONS)
        for option, note in ((None, "  "), ("unknown", "Another flow"), (None, SECRET)):
            with pytest.raises(ServiceError):
                visuals.answer(db, v["id"], 1, option, note)
        if via_route:
            response = client.post(f"/v1/visuals/{v['id']}/answer", json={"rev": 1, "note": "  Stage it first  "})
            assert response.status_code == 200
            answered = response.json()
        else:
            answered = visuals.answer(db, v["id"], 1, None, "  Stage it first  ")
        assert answered["answer"]["option"] is None
        assert answered["answer"]["note"] == "Stage it first"
        assert not answered.get("unread", False)
        if via_route:
            fresh = visuals.publish(db, worker, "Release flow", "<p>flow</p>", question, OPTIONS)
            assert fresh["id"] != v["id"]
            assert [i.visual_id for i in inbox.items(db, None, panes={}) if i.kind == "visual"] == [fresh["id"]]
            visuals.dismiss(db, fresh["id"], fresh["rev"])
            shown = visuals.publish(db, worker, "Release flow", "<p>flow</p>", question, OPTIONS)
            assert shown["id"] not in (fresh["id"], v["id"])
            assert [i.visual_id for i in inbox.items(db, None, panes={}) if i.kind == "visual"] == [shown["id"]]
    bodies = [r["body"] for r in db.conn.execute("SELECT body FROM inbox WHERE agent_id=?", (boss.id,))]
    answers = [body for body in bodies if "Stage it first" in body]
    assert len(answers) == 2


@pytest.mark.variant("a legacy dismissal on revision two survives upgrade without hiding revision three")
def test_legacy_visual_dismissal_on_an_existing_revision(db, session):
    _, boss, worker = session
    visual = visuals.publish(db, worker, "Rollout", "<p>First design.</p>", "Which design?", OPTIONS)
    db.conn.execute("UPDATE visuals SET rev=2 WHERE id=?", (visual["id"],))

    def pending():
        return [item for item in inbox.items(db, None, panes={}) if item.visual_id == visual["id"]]

    [card] = pending()
    db.conn.execute("INSERT INTO inbox_dismissed (key) VALUES (?)", (inbox._dismiss_key(card, legacy=True),))
    assert pending() == []
    revised = visuals.publish(db, worker, "Rollout", "<p>Third design.</p>", "Which design?", OPTIONS,
                              visual_id=visual["id"])
    assert [item.visual_rev for item in pending()] == [revised["rev"]]


@pytest.mark.parametrize("revise", [pytest.param(True, marks=pytest.mark.variant(
    "a new revision of an older visual must use its publication time, not the visual's creation time"))])
def test_person_message_closes_only_earlier_prompts_in_its_session(db, session, monkeypatch, revise):
    ws, boss, worker = session
    clock = [100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    other = Agent("other", ws.id, "supervisor", "claude", None, "interactive", "idle", "%3", None, 100,
                  headless=1)
    db.add_agent(other)
    prompt = visuals.publish(db, worker, "Release", "<p>x</p>", "Which?", OPTIONS)
    untouched = visuals.publish(db, other, "Other", "<p>x</p>", "Which?", OPTIONS)
    clock[0] = 200.0
    agents.send_message(db, boss.id, "Tag first", person=True)
    closed = visuals.get(db, prompt["id"])
    assert closed["dismissed_rev"] == closed["rev"]
    assert closed["answer"] is None
    assert visuals.to_dto(db, closed)["answered_in_chat"] is True
    events = db.conn.execute("SELECT payload FROM events WHERE kind='visual.dismissed' AND root_id=?",
                             (boss.id,)).fetchall()
    assert {"visual": prompt["id"], "rev": closed["rev"], "visual_rev": closed["rev"]} in [
        json.loads(event["payload"]) for event in events]
    assert [v["id"] for v in visuals.inbox_pending(db, None)] == [untouched["id"]]
    assert db.conn.execute("SELECT body FROM inbox WHERE agent_id=? ORDER BY id DESC", (boss.id,)).fetchone()[0] \
        == "Tag first"

    clock[0] = 300.0
    later = visuals.publish(db, worker, "Release", "<p>new</p>", "Which now?", OPTIONS,
                            visual_id=prompt["id"] if revise else None)
    clock[0] = 400.0
    # A delayed CLI report of the same message must preserve the newer publication.
    visual_offers.person_spoke(db, boss, "Tag first", cli_prompt=True, said_at=200.0)
    assert {v["id"] for v in visuals.inbox_pending(db, None)} == {untouched["id"], later["id"]}
    assert visuals.to_dto(db, visuals.get(db, later["id"]))["answered_in_chat"] is False


@pytest.mark.parametrize("said,folds", [
    pytest.param("a", True, marks=pytest.mark.variant("a bare option id is a pick")),
    pytest.param("A.", True, marks=pytest.mark.variant("case and punctuation around a bare id are ignored")),
    pytest.param("option b", True, marks=pytest.mark.variant("\"option <id>\" is a pick")),
    pytest.param("None, keep exploring", True, marks=pytest.mark.variant(
        "a whole label with its comma is a pick, the boundary of the longer sentence below")),
    pytest.param("i was answering", False, marks=pytest.mark.variant(
        "the reported bug: an ordinary chat message folded the open decision")),
    pytest.param("IT STILL SAYS ANSWERED IN CHAT", False, marks=pytest.mark.variant(
        "a shouted complaint about the fold must not fold")),
    pytest.param("a combo of B and C", False, marks=pytest.mark.variant(
        "a sentence naming several option ids is not a pick")),
    pytest.param("what about the inbox link", False, marks=pytest.mark.variant(
        "label words in a question about the topic are not a pick")),
    pytest.param("ignore", False, marks=pytest.mark.variant("a single unrelated word is not a pick")),
    pytest.param("None, keep exploring for now", False, marks=pytest.mark.variant(
        "a longer sentence holding a whole label is not a pick")),
])
def test_chat_folds_an_open_decision_only_when_the_whole_message_picks_an_option(db, session, monkeypatch,
                                                                                said, folds):
    _, boss, worker = session
    monkeypatch.setattr(time, "time", lambda: 200.0)
    options = [{"id": "a", "label": "Inbox + link A: readable path on pawdelta.com"},
               {"id": "b", "label": "None, keep exploring"}, {"id": "c", "label": "Something else"}]
    v = visuals.publish(db, worker, "Links", "<p>x</p>", "Which link?", options)
    monkeypatch.setattr(time, "time", lambda: 300.0)

    agents.send_message(db, boss.id, said, person=True)

    assert visuals.to_dto(db, visuals.get(db, v["id"]))["answered_in_chat"] is folds
    # Folded or not, the message itself reaches the supervisor.
    assert db.conn.execute("SELECT body FROM inbox WHERE agent_id=? ORDER BY id DESC", (boss.id,)).fetchone()[0] \
        == said


@pytest.mark.variant("a prompt holding brindle's delivery isn't the person's words, even when it matches a label")
def test_a_cli_prompt_carrying_a_brindle_delivery_never_folds_a_decision(db, session, monkeypatch):
    _, boss, worker = session
    monkeypatch.setattr(time, "time", lambda: 200.0)
    body = "Worker w1 finished: tests pass."
    prompt = f"{body} Ship it"
    # A label the whole prompt matches exactly, brindle's delivery and the person's words together.
    options = [{"id": "a", "label": prompt}, {"id": "b", "label": "None, keep exploring"}]
    v = visuals.publish(db, worker, "Ship", "<p>x</p>", "Ship?", options)
    monkeypatch.setattr(time, "time", lambda: 300.0)
    mid = db.enqueue("boss", body, "w1")
    db.record_pane_delivery(mid, "boss", json.dumps(
        {"message_id": mid, "pane": "@0", "server": agents.server_of(db.get_agent("boss")),
         "provider": "claude", "body": body, "lead": "brindle delivered this message:",
         "stage": "body", "stopped": True}))

    agents.handle_hook(db, "boss", "prompt-submit", {"prompt": prompt})
    assert visuals.to_dto(db, visuals.get(db, v["id"]))["answered_in_chat"] is False

    # The person's own exact pick through the same hook still folds it.
    agents.handle_hook(db, "boss", "prompt-submit", {"prompt": "b"})
    assert visuals.to_dto(db, visuals.get(db, v["id"]))["answered_in_chat"] is True


@pytest.mark.variant("the answer's own person-marked notification to the supervisor must not fold it as chat")
def test_unrelated_chat_and_visual_answer_delivery_do_not_fold_open_decisions(db, session, monkeypatch):
    _, boss, worker = session
    monkeypatch.setattr(time, "time", lambda: 200.0)
    first = visuals.publish(db, worker, "Release", "<p>x</p>", "Which label?", OPTIONS)

    visual_offers.person_spoke(db, boss, "I have a question", typed=True)
    assert visuals.get(db, first["id"])["dismissed_rev"] == 0

    # The answer notification is system generated, although send_message marks
    # it as person-delivered so it reaches the waiting supervisor immediately.
    visuals.answer(db, first["id"], 1, "A")
    answered = visuals.get(db, first["id"])
    assert answered["answered_in_chat_rev"] == 0
    assert answered["answer"] is not None


def test_dismiss_tells_the_agent_once_clears_the_inbox_and_a_new_revision_asks_again(db, session, client, monkeypatch):
    _, boss, worker = session
    answered = visuals.publish(db, worker, "Answered", "<p>x</p>", "Which?", OPTIONS)
    visuals.answer(db, answered["id"], 1, "A")
    v = visuals.publish(db, worker, "Release flow", "<p>flow</p>", "Which flow?", OPTIONS)
    assert [i for i in inbox.items(db, None, panes={}) if i.kind == "visual"]
    def notices(agent):
        return db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id=?", (agent,)).fetchone()[0]

    before = (notices(worker.id), notices(boss.id))

    response = client.post(f"/v1/visuals/{v['id']}/dismiss", json={"rev": 1})
    assert response.status_code == 200
    # The worker that published it stops waiting; its supervisor's session hears too.
    assert (notices(worker.id), notices(boss.id)) == (before[0] + 1, before[1] + 1)
    assert not [i for i in inbox.items(db, None, panes={}) if i.kind == "visual"]
    assert v["id"] in [x["id"] for x in visuals.for_session(db, "boss")]

    # A repeat, and an already answered revision, are safe no-ops that tell nobody.
    assert client.post(f"/v1/visuals/{v['id']}/dismiss", json={"rev": 1}).status_code == 200
    assert client.post(f"/v1/visuals/{answered['id']}/dismiss", json={"rev": 1}).status_code == 200
    assert (notices(worker.id), notices(boss.id)) == (before[0] + 1, before[1] + 1)
    assert visuals.get(db, answered["id"])["answer"]["option"] == "A"

    visuals.publish(db, worker, "Release flow", "<p>flow 2</p>", "Which flow?", OPTIONS, visual_id=v["id"])
    assert [(i.visual_id, i.visual_rev) for i in inbox.items(db, None, panes={}) if i.kind == "visual"] == [(v["id"], 2)]

    # A supervisor that can't be told doesn't undo the publisher's dismissal or make a repeat re-tell it.
    real = agents.flush

    def send(db_, to, *args, **kwargs):
        if to == "boss":
            raise ServiceError("paused", "the session is paused", 409)
        return real(db_, to, *args, **kwargs)

    monkeypatch.setattr(agents, "flush", send)
    b = notices(boss.id)
    w = notices(worker.id)
    for _ in range(2):
        assert client.post(f"/v1/visuals/{v['id']}/dismiss", json={"rev": 2}).status_code == 200
    assert notices(worker.id) == w + 1
    assert notices(boss.id) == b + 1
    assert not [i for i in inbox.items(db, None, panes={}) if i.kind == "visual"]


@pytest.mark.parametrize("close", ["answer", pytest.param("dismiss", marks=pytest.mark.variant(
    "dismissing the visual also closes its bound question"))])
def test_open_choice_visual_is_the_one_place_to_answer_its_sessions_question(db, session, close):
    from brindle import autopilot

    _, boss, worker = session
    db.add_autopilot(boss.id)
    ref = autopilot.need_user(db, boss.id, "Which flow?", ask=True)
    v = visuals.publish(db, worker, "Release flow", "<p>flow</p>", "Which flow?", OPTIONS, question_ref=ref)

    def kinds():
        return [i.kind for i in inbox.items(db, None, panes={}) if i.root_id == boss.id]

    assert "visual" in kinds() and "question" not in kinds()
    visuals.answer(db, v["id"], 1, "A") if close == "answer" else visuals.dismiss(db, v["id"], 1)
    assert "question" not in kinds()


def test_question_ref_still_links_after_the_person_asks_to_see_the_question(db, session):
    """Typing "visualize please" closed the open question as if it answered it, so showing it was refused."""
    from brindle import autopilot

    ws, boss, _ = session
    db.add_autopilot(boss.id)
    ref = autopilot.need_user(db, boss.id, "Which flow?", ask=True)
    occurrence, scope, _ = json.loads(db.mark(boss.id, autopilot._ACTIVE_QUESTION))
    db.set_mark(boss.id, autopilot._ACTIVE_QUESTION, json.dumps([occurrence, scope, {}]))    # open since before an update
    autopilot.user_spoke(db, boss, "visualize please", complete=True)

    v = visuals.publish(db, boss, "Release flow", "<p>flow</p>", "Which flow?", OPTIONS, question_ref=ref,
                        asked="visualize please")

    assert db.get_autopilot(boss.id).question == "Which flow?"      # open again, in the visual only
    assert [i.kind for i in inbox.items(db, None, panes={}) if i.root_id == boss.id] == ["visual"]
    # The agent only knows the first reference: for a repeat whose reply was lost, and after more typing.
    for typed in ("make it bigger", "please"):
        again = visuals.publish(db, boss, "Release flow", "<p>flow</p>", "Which flow?", OPTIONS, question_ref=ref,
                                asked="visualize please")
        assert (again["id"], again["rev"]) == (v["id"], 1)
        assert [i.kind for i in inbox.items(db, None, panes={}) if i.root_id == boss.id] == ["visual"]
        autopilot.user_spoke(db, boss, typed, complete=True)
    visuals.publish(db, boss, "Release flow", "<p>bigger</p>", "Which flow?", OPTIONS, visual_id=v["id"], question_ref=ref)
    visuals.answer(db, v["id"], 2, "A")
    with pytest.raises(ServiceError, match="no longer available"):      # really answered: stays closed
        visuals.publish(db, boss, "Release flow", "<p>again</p>", "Which flow?", OPTIONS, question_ref=ref,
                        asked="visualize please")
    ref = autopilot.need_user(db, boss.id, "Which flow?", ask=True)
    with db.tx() as c:
        c.execute("UPDATE workspaces SET branch='other' WHERE id=?", (boss.workspace_id,))
    autopilot.user_spoke(db, boss, "do something else", complete=True)
    with pytest.raises(ServiceError, match="no longer available"):      # asked about the other branch's work
        visuals.publish(db, boss, "Release flow", "<p>again</p>", "Which flow?", OPTIONS, question_ref=ref,
                        asked="visualize please")
    with db.tx() as c:
        c.execute("UPDATE workspaces SET branch=? WHERE id=?", (ws.branch, ws.id))
    resets = time.time() + 3600
    db.update_autopilot(boss.id, state="usage_paused", usage_resets_at=resets)
    with pytest.raises(ServiceError, match="no longer available"):      # would end the pause without its resume
        visuals.publish(db, boss, "Release flow", "<p>again</p>", "Which flow?", OPTIONS, question_ref=ref,
                        asked="visualize please")
    assert db.get_autopilot(boss.id).state == "usage_paused"
    db.update_autopilot(boss.id, state="running", usage_resets_at=None)
    autopilot.set_goal(db, boss.id, "Something else", [("Page", "false", None)], replace=True)
    with pytest.raises(ServiceError, match="no longer available"):      # would block the new goal
        visuals.publish(db, boss, "Release flow", "<p>again</p>", "Which flow?", OPTIONS, question_ref=ref,
                        asked="visualize please")
    ref = autopilot.need_user(db, boss.id, "Which flow?", ask=True)
    v = visuals.publish(db, boss, "Release flow", "<p>last</p>", "Which flow?", OPTIONS, question_ref=ref)
    autopilot.user_spoke(db, boss, "never mind", complete=True)
    visuals.dismiss(db, v["id"], 1)
    with pytest.raises(ServiceError, match="no longer available"):      # dismissed after typing: stays closed
        visuals.publish(db, boss, "Release flow", "<p>last</p>", "Which flow?", OPTIONS, question_ref=ref)
    ref = autopilot.need_user(db, boss.id, "Which flow?", ask=True)
    card, = [i for i in inbox.items(db, None, panes={}) if i.root_id == boss.id]
    autopilot.user_spoke(db, boss, "never mind", complete=True)
    inbox.dismiss_item(db, card.model_dump())
    with pytest.raises(ServiceError, match="no longer available"):      # nor by its Inbox card
        visuals.publish(db, boss, "Release flow", "<p>last</p>", "Which flow?", OPTIONS, question_ref=ref)


@pytest.mark.variant("a repeated publish between reading the visual and claiming its answer")
def test_question_ref_answer_settles_a_question_asked_again_meanwhile(db, session, monkeypatch):
    from brindle import autopilot

    _, boss, _ = session
    db.add_autopilot(boss.id)
    ref = autopilot.need_user(db, boss.id, "Which flow?", ask=True)
    shown = dict(title="Release flow", html="<p>flow</p>", question="Which flow?", options=OPTIONS, question_ref=ref,
                 asked="visualize please")
    v = visuals.publish(db, boss, **shown)
    autopilot.user_spoke(db, boss, "visualize please", complete=True)
    real = visuals._answer_attachments

    def published_again(*args):
        visuals.publish(db, boss, **shown)
        return real(*args)

    monkeypatch.setattr(visuals, "_answer_attachments", published_again)
    visuals.answer(db, v["id"], 1, "A")

    assert autopilot.inbox_question(db, boss.id) is None

    # And one published while the answer is on its way to the agent.
    shown["question_ref"] = autopilot.need_user(db, boss.id, "Which flow?", ask=True)
    v = visuals.publish(db, boss, **shown)
    autopilot.user_spoke(db, boss, "visualize please", complete=True)
    send = agents.send_answer

    def published_while_sending(*args, **kwargs):
        with pytest.raises(ServiceError, match="on its way"):
            visuals.publish(db, boss, **{**shown, "html": "<p>bigger</p>"}, visual_id=v["id"])
        return send(*args, **kwargs)

    monkeypatch.setattr(visuals, "_answer_attachments", real)
    monkeypatch.setattr(agents, "send_answer", published_while_sending)
    visuals.answer(db, v["id"], 1, "A")
    assert autopilot.inbox_question(db, boss.id) is None and visuals.get(db, v["id"])["rev"] == 1

    # And one published while they dismiss it.
    shown["question_ref"] = autopilot.need_user(db, boss.id, "Which flow?", ask=True)
    v = visuals.publish(db, boss, **shown)
    autopilot.user_spoke(db, boss, "visualize please", complete=True)
    monkeypatch.setattr(visuals, "_unlocked", lambda root_id: db.conn.in_transaction or visuals.publish(db, boss, **shown))
    visuals.dismiss(db, v["id"], 1)
    assert autopilot.inbox_question(db, boss.id) is None


def test_answer_attachments_reach_receiver_and_kept_visual(db, session, client, tmp_path, monkeypatch):
    ws, boss, worker = session
    receiving = tmp_path / "receiving"
    receiving.mkdir()
    db.conn.execute("UPDATE workspaces SET path=? WHERE id=?", (str(receiving), ws.id))
    db.conn.commit()
    monkeypatch.setattr(git, "exclude", lambda *args: None)
    v = visuals.publish(db, worker, "Flow", "<p>flow</p>", "Which?", OPTIONS)
    [dto] = client.get(f"/v1/sessions/{boss.id}/visuals").json()
    assert (dto["answer_agent_id"], dto["accepts_files"]) == (boss.id, True)
    paths = []
    for name in ("diagram.png", "notes.txt"):
        uploaded = client.post(f"/v1/agents/{dto['answer_agent_id']}/attachments",
                               json={"name": name, "data_base64": "aGk="})
        assert uploaded.status_code == 200, uploaded.text
        paths.extend(uploaded.json()["paths"])
    client.post(f"/v1/visuals/{v['id']}/keep")
    response = client.post(f"/v1/visuals/{v['id']}/answer",
                           json={"rev": 1, "option": "A", "attachments": paths})
    assert response.status_code == 200
    names = [Path(path).name for path in paths]
    assert response.json()["answer"]["attachments"] == names
    assert visuals.get(db, v["id"])["answer"]["attachments"] == names
    assert client.get(f"/v1/kept-visuals/{v['id']}").json()["answer"]["attachments"] == names
    client.post(f"/v1/visuals/{v['id']}/keep")
    assert client.get("/v1/kept-visuals").json()[0]["answer"]["attachments"] == names
    [body] = [r["body"] for r in db.conn.execute("SELECT body FROM inbox WHERE agent_id=?", (boss.id,))]
    # As the receiver's CLI pastes them: quoted, a Windows path's backslashes escaped.
    assert all(providers.PROVIDERS[boss.provider].format_attachment(path) in body for path in paths)


def test_answer_attachments_refused_before_claim(db, session, client, tmp_path):
    _, boss, worker = session
    folder = tmp_path / "repo" / ".brindle" / "attachments"
    folder.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    path = folder / "file.txt"
    path.write_text("uploaded")
    v = visuals.publish(db, worker, "Flow", "<p>flow</p>", "Which?", OPTIONS)

    def refused(paths):
        response = client.post(f"/v1/visuals/{v['id']}/answer",
                               json={"rev": 1, "option": "A", "attachments": paths})
        assert response.status_code == 400, paths
        assert visuals.get(db, v["id"])["answer"] is None
        assert db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id=?", (boss.id,)).fetchone()[0] == 0

    # Outside, traversal, a directory, missing, a scalar in place of the list, a non-path item.
    for paths in ([str(outside)], [str(folder / ".." / ".." / ".." / outside.name)], [str(folder)],
                  [str(folder / "absent")], str(path), [42]):
        refused(paths)
    # An uploaded path linked to an outside file.
    path.unlink()
    path.symlink_to(outside)
    refused([str(path)])
    path.unlink()
    path.write_text("uploaded")
    # The attachments folder itself points outside.
    folder.rename(tmp_path / "moved")
    folder.symlink_to(tmp_path / "moved", target_is_directory=True)
    refused([str(path)])
    folder.unlink()
    (tmp_path / "moved").rename(folder)
    # A provider that takes no files.
    db.update_agent(boss.id, provider="shell")
    [dto] = client.get(f"/v1/sessions/{boss.id}/visuals").json()
    assert dto["accepts_files"] is False
    refused([str(path)])


def test_visual_ready_notice_and_answers_for_the_revision_on_screen(db, session, client,
                                                                  monkeypatch):
    ws, boss, worker = session
    ready = visuals.publish(db, worker, "Release flow", "<p>flow</p>")
    for rev in (1, 2):
        if rev == 2:
            visuals.publish(db, worker, "Revised flow", "<p>revision</p>", visual_id=ready["id"])
        assert [i.visual_id for i in inbox.items(db, ws.repo_root, panes={}) if i.kind == "visual"] == [ready["id"]]
        assert not [i for i in inbox.items(db, "other-repo", panes={}) if i.kind == "visual"]
        assert client.post(f"/v1/visuals/{ready['id']}/read").json()["unread"] is False
        assert not [i for i in inbox.items(db, None, panes={}) if i.kind == "visual"]
    assert len(bus.tail(db, kinds=("visual.read",), repo_root=ws.repo_root)) == 2
    # r1's read lands after r2 was published: r2 hasn't been seen, so its notice stands.
    late = visuals.publish(db, worker, "Late", "<p>1</p>")
    visuals.publish(db, worker, "Late", "<p>2</p>", visual_id=late["id"])
    assert client.post(f"/v1/visuals/{late['id']}/read", json={"rev": 0}).status_code == 400
    assert client.post(f"/v1/visuals/{late['id']}/read", json={"rev": 1}).json()["unread"] is True
    assert [i.visual_id for i in inbox.items(db, None, panes={}) if i.kind == "visual"] == [late["id"]]
    assert client.post(f"/v1/visuals/{late['id']}/read", json={"rev": 2}).json()["unread"] is False
    monkeypatch.setenv("BRINDLE_AGENT_ID", worker.id)
    mcp_server.publish_visual("Release flow", "<p>r1</p>", "Which flow?", OPTIONS)
    [v] = [v for v in client.get(f"/v1/sessions/{boss.id}/visuals").json() if v["id"] not in (ready["id"], late["id"])]
    assert (v["rev"], v["unread"], v["by"]) == (1, True, "w1")
    [item] = [i for i in inbox.items(db, None, panes={}) if i.kind == "visual"]
    assert (item.visual_id, item.root_id) == (v["id"], boss.id)
    assert client.post(f"/v1/visuals/{v['id']}/read").json()["unread"] is False
    assert [i.visual_id for i in inbox.items(db, None, panes={}) if i.kind == "visual"] == [v["id"]]
    # Each read says whether its visual still waits in the Inbox: the app drops the card at once if not.
    assert [(e["payload"]["visual_rev"], e["payload"]["pending"]) for e in bus.tail(db, kinds=("visual.read",))] == [
        (1, False), (2, False), (2, True), (2, False), (1, True)]
    assert client.post(f"/v1/visuals/{v['id']}/keep").json()["kept"] is True     # r1 is kept

    # A new revision arrives while r1 is on screen: r1's answer is refused, not read against r2.
    mcp_server.publish_visual("Release flow", "<p>r2</p>", "Which flow now?",
                              [{"id": "B", "label": "Gate"}, {"id": "C", "label": "Two"}], v["id"])
    stale = client.post(f"/v1/visuals/{v['id']}/answer", json={"rev": 1, "option": "B"})
    assert stale.status_code == 409 and stale.json()["error"]["rev"] == 2

    # A note that looks like a secret is refused before anything is recorded or sent.
    leak = client.post(f"/v1/visuals/{v['id']}/answer", json={"rev": 2, "option": "C", "note": SECRET})
    assert leak.status_code == 400 and leak.json()["error"]["code"] == "secret"
    assert SECRET not in leak.text
    got = client.post(f"/v1/visuals/{v['id']}/answer", json={"rev": 2, "option": "C", "note": "ship it"})
    assert got.status_code == 200 and got.json()["answer"]["option"] == "C"
    again = client.post(f"/v1/visuals/{v['id']}/answer", json={"rev": 2, "option": "B"})
    assert again.status_code == 409 and again.json()["error"]["code"] == "answered"
    [body] = [r["body"] for r in db.conn.execute("SELECT body FROM inbox WHERE agent_id=?", (boss.id,))]
    assert f"answered visual {v['id']} (r2): option C" in body and "ship it" in body
    assert not [i for i in inbox.items(db, None, panes={}) if i.kind == "visual"]
    assert "answered: option C" in mcp_server.list_visuals()
    # The copy kept at r1 followed to r2, and took its answer.
    assert "<p>r2</p>" in visuals.kept_page(db, v["id"]).read_text(encoding="utf-8")
    assert client.get(f"/v1/kept-visuals/{v['id']}").json()["answer"]["option"] == "C"


@pytest.mark.variant("real incident: a status board the person asked for was refused on every update (0.6.3, Nov 10)")
def test_asked_visual_updates_without_a_new_request(db, session, monkeypatch):
    ws, boss, worker = session
    monkeypatch.setattr(visual_offers, "consume", REAL_CONSUME)
    visual_offers.person_spoke(db, boss, "render as you go", typed=True)
    v = visuals.publish(db, boss, "Status", "<p>r1</p>", asked="render as you go")
    # The board the person asked for stays the supervisor's to update, with no new quote.
    assert visuals.publish(db, boss, "Status", "<p>r2</p>", visual_id=v["id"])["rev"] == 2
    assert visuals.publish(db, boss, "Status", "<p>r3</p>", visual_id=v["id"])["rev"] == 3
    for who, vid in ((boss, None), (worker, v["id"])):
        with pytest.raises(ServiceError) as refused:
            visuals.publish(db, who, "Other", "<p>no</p>", visual_id=vid)
        assert refused.value.code == "visual_request_required"


@pytest.mark.variant("publication race: another publisher writes r2 between the first publisher's checks and write")
def test_a_revision_published_meanwhile_keeps_its_page(db, session, monkeypatch):
    ws, boss, worker = session
    v = visuals.publish(db, boss, "First", "<p>r1</p>")
    real = visuals._private_dir
    interleaved = []

    def winner_publishes_first(path):
        # Between the loser's checks and its write, another publisher's r2 lands.
        if not interleaved:
            interleaved.append(None)
            interleaved[0] = visuals.publish(db, worker, "Winner", "<p>winner</p>", visual_id=v["id"])
        return real(path)

    monkeypatch.setattr(visuals, "_private_dir", winner_publishes_first)
    loser = visuals.publish(db, boss, "Later", "<p>later</p>", visual_id=v["id"])
    assert (interleaved[0]["rev"], loser["rev"]) == (2, 3)
    assert visuals.page_path(ws.repo_root, boss.id, v["id"], 2).read_text() == "<p>winner</p>"
    assert visuals.page_path(ws.repo_root, boss.id, v["id"], 3).read_text() == "<p>later</p>"


def test_a_visual_can_be_revised_past_the_old_cap_and_old_pages_are_pruned(db, session, monkeypatch):
    ws, boss, _ = session
    monkeypatch.setattr(visuals, "KEEP_REVISIONS", 5)
    v = visuals.publish(db, boss, "Board", "<p>r1</p>")
    for n in range(2, 26):
        v = visuals.publish(db, boss, "Board", f"<p>r{n}</p>", visual_id=v["id"])
    assert v["rev"] == 25
    kept = [n for n in range(1, 26) if visuals.page_path(ws.repo_root, boss.id, v["id"], n).exists()]
    assert kept == [21, 22, 23, 24, 25]
    with pytest.raises(ServiceError) as e:
        visuals.page(db, v["id"], "3")
    assert e.value.code == "not_found"


@pytest.mark.variant("a full disk must not undo the published revision or damage the earlier copy")
def test_a_kept_copy_that_cannot_be_updated_leaves_the_revision_and_the_earlier_copy(db, session, monkeypatch):
    _, boss, _ = session
    v = visuals.publish(db, boss, "Board", "<p>r1</p>")
    visuals.keep(db, v["id"])

    def full(repo_root):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(visuals, "kept_root", full)
        assert visuals.publish(db, boss, "Board", "<p>r2</p>", visual_id=v["id"])["rev"] == 2
    assert visuals.get_kept(db, v["id"])["rev"] == 1
    assert visuals.kept_page(db, v["id"]).read_text(encoding="utf-8") == "<p>r1</p>"
    visuals.refresh_stale_kept(db)      # the daemon's next pass, with room again
    assert visuals.kept_page(db, v["id"]).read_text(encoding="utf-8") == "<p>r2</p>"


def test_failed_answer_removes_the_claim_from_a_concurrently_kept_copy(db, session, monkeypatch):
    _, boss, _ = session
    v = visuals.publish(db, boss, "Flow", "<p>flow</p>", "Which?", OPTIONS)

    def fail(*args, **kwargs):
        visuals.keep(db, v["id"])
        raise ServiceError("paused", "session paused", 409)

    monkeypatch.setattr(agents, "send_message", fail)
    with pytest.raises(ServiceError):
        visuals.answer(db, v["id"], 1, "A")
    assert visuals.get(db, v["id"])["answer"] is None
    assert visuals.get_kept(db, v["id"])["answer"] is None


@pytest.mark.variant("Keep races answers, revisions and Unkeep at the writer transaction boundary")
@pytest.mark.parametrize("interleaved", ["answer", "revision", "unkeep", "late_keep"])
def test_keep_reads_and_copies_after_acquiring_the_write_lock(db, session, monkeypatch, interleaved):
    from brindle.db import DB

    _, boss, _ = session
    v = visuals.publish(db, boss, "Flow", "<p>first</p>", "Which?", OPTIONS)
    visuals.keep(db, v["id"])
    other = DB()
    tx = db.tx

    @contextmanager
    def preempted():
        monkeypatch.setattr(db, "tx", tx)
        if interleaved == "answer":
            visuals.answer(other, v["id"], 1, "A")
        elif interleaved == "revision":
            visuals.publish(other, boss, "New flow", "<p>second</p>", "Which?", OPTIONS, visual_id=v["id"])
        elif interleaved == "unkeep":
            visuals.unkeep(other, v["id"])
        with tx() as c:
            yield c
        if interleaved == "late_keep":
            visuals.keep(other, v["id"])

    monkeypatch.setattr(db, "tx", preempted)
    try:
        current = (visuals.unkeep if interleaved == "late_keep" else visuals.keep)(db, v["id"])
        kept = visuals.get_kept(db, v["id"])
        assert kept["rev"] == current["rev"]
        assert visuals.kept_to_dto(kept)["answer"] == visuals.to_dto(db, current)["answer"]
        assert visuals.kept_page(db, v["id"]).read_bytes() == visuals.page(db, v["id"], str(current["rev"])).read_bytes()
    finally:
        other.conn.close()


def test_removing_a_session_deletes_its_visuals_but_not_the_kept_one(db, session, client):
    ws, boss, worker = session
    kept = visuals.publish(db, boss, "Keep me", "<p>kept</p>")
    gone = visuals.publish(db, boss, "Drop me", "<p>gone</p>")
    # A session named with something secret-shaped: Keep refuses before writing anything.
    db.update_agent(boss.id, name=SECRET)
    leak = client.post(f"/v1/visuals/{kept['id']}/keep")
    assert leak.status_code == 400 and leak.json()["error"]["code"] == "secret" and SECRET not in leak.text
    assert client.get("/v1/kept-visuals").json() == []
    assert not visuals.kept_path(ws.repo_root, kept["id"]).exists()
    db.update_agent(boss.id, name=None)
    assert client.post(f"/v1/visuals/{kept['id']}/keep").json()["kept"] is True
    client.post(f"/v1/visuals/{gone['id']}/keep")
    assert client.delete(f"/v1/visuals/{gone['id']}/keep").json()["kept"] is False

    db.delete_workspace(ws.id)

    assert db.conn.execute("SELECT COUNT(*) FROM visuals").fetchone()[0] == 0
    assert not visuals.page_path(ws.repo_root, boss.id, gone["id"], 1).exists()
    assert client.get(f"/v1/sessions/{boss.id}/visuals").status_code == 404
    [listed] = client.get("/v1/kept-visuals").json()
    assert (listed["id"], listed["title"], listed["from_session_name"]) == (kept["id"], "Keep me", "boss")
    assert client.get(f"/v1/kept-visuals/{kept['id']}").json() == listed
    page = client.get(f"/v1/kept-visuals/{kept['id']}/html")
    assert page.text == "<p>kept</p>" and "default-src 'none'" in page.headers["content-security-policy"]


@pytest.mark.parametrize("ref,rev,status", [
    pytest.param("own", "1", 200, marks=pytest.mark.variant("serving a stored visual must apply the restrictive CSP")),
    pytest.param("own", "2", 404, marks=pytest.mark.variant("a nonexistent revision must not serve the latest page")),
    pytest.param("v_000000000000", "1", 404, marks=pytest.mark.variant("an unknown visual identity must not expose another stored page")),
    pytest.param("%2e%2e", "1", 404, marks=pytest.mark.variant("a path step out of the store")),
    pytest.param("own", "1.html", 404, marks=pytest.mark.variant("a file name instead of a revision")),
])
def test_a_page_is_served_only_for_known_revisions_and_with_the_csp(db, session, client, ref, rev, status):
    ws, boss, worker = session
    v = visuals.publish(db, boss, "Page", "<p>page</p>")
    got = client.get(f"/v1/visuals/{v['id'] if ref == 'own' else ref}/r/{rev}")
    assert got.status_code == status
    if status == 200:
        assert got.text == "<p>page</p>"
        assert got.headers["content-security-policy"] == visuals.CSP


@pytest.fixture
def linked_from(db, session, tmp_path, monkeypatch):
    """A second session of the signed-in account ("me"), whose chat links to the first one's visuals."""
    ws, boss, _ = session
    repo = str(tmp_path / "other-repo")
    db.add_workspace(Workspace("ws2", repo, "main", "main", "main", None, repo, None, "brindle-ws2", time.time()))
    source = Agent("reader", "ws2", "supervisor", "claude", None, "interactive", "idle", "%3", None, time.time(),
                   headless=1)
    db.add_agent(source)
    monkeypatch.setattr(shared_docs, "account", lambda store=None: "me")
    for root in (boss, source):
        doc_questions.remember_session(db, root, owner="me")
    return source


@pytest.mark.parametrize("ended", [
    pytest.param(False, marks=pytest.mark.variant("the feature: a link to a kept visual in another live session opens")),
    pytest.param(True, marks=pytest.mark.variant("removing a session drops its account record; its plan still names it")),
    pytest.param("linker", marks=pytest.mark.variant("removed session wrote no plan: only the reader's plan keeps it")),
])
def test_linked_visual_opens_from_another_of_the_persons_sessions(db, session, client, linked_from, ended):
    ws, boss, _ = session
    v = visuals.publish(db, boss, "Sketch", "<p>sketch</p>", "Which?", OPTIONS)
    visuals.keep(db, v["id"])
    if ended:       # the plan its session leaves behind keeps the visual, and says whose it is
        author = linked_from if ended == "linker" else boss
        plans.propose(db, author, f"# Plan\n\n[Sketch](brindle://visual/{v['id']})")
        db.delete_workspace(ws.id)

    got = client.get(f"/v1/visuals/{v['id']}/linked", params={"session": linked_from.id})

    assert got.status_code == 200
    assert got.json() == visuals.to_dto(db, visuals.get(db, v["id"]))
    assert (got.json()["session"], got.json()["kept"]) == (boss.id, True)


@pytest.mark.parametrize("case", [pytest.param(case, marks=pytest.mark.variant(why)) for case, why in {
    "source missing": "a request that names no session must not skip the source check",
    "source unknown": "an id no session here has",
    "source owner unknown": "a session with no recorded account must not count as the reader's",
    "source owner differs": "another account's session on this machine",
    "target owner unknown": "a visual whose session has no recorded account",
    "target owner differs": "a visual in another account's session",
    "signed out": "no account must not match a session with no recorded account",
    "source locked": "the source belongs to another Claude identity",
    "target locked": "the lock's own 403 would say the visual exists and whose it is",
    "kept by another account's plan": "a removed session's plan names another account",
}.items()])
def test_linked_visual_refusals_do_not_say_the_visual_exists(db, session, client, linked_from, monkeypatch, case):
    ws, boss, worker = session
    v = visuals.publish(db, boss, "Sketch", "<p>sketch</p>")
    params = {"session": linked_from.id}
    changed = boss.id if case.startswith("target") else linked_from.id
    if case == "source missing":
        params = {}
    elif case == "source unknown":
        params = {"session": "nobody"}
    elif case.endswith("owner unknown"):
        db.conn.execute("DELETE FROM supervisor_accounts WHERE agent_id=?", (changed,))
    elif case.endswith("owner differs"):
        db.conn.execute("UPDATE supervisor_accounts SET owner='other' WHERE agent_id=?", (changed,))
    elif case == "signed out":
        monkeypatch.setattr(shared_docs, "account", lambda store=None: None)
        db.conn.execute("DELETE FROM supervisor_accounts")
    elif case.endswith("locked"):
        monkeypatch.setattr(identity_lock, "locked_by", lambda root: "Acme" if root == changed else None)
    else:
        db.conn.execute("UPDATE supervisor_accounts SET owner='other' WHERE agent_id=?", (boss.id,))
        plans.propose(db, boss, f"# Plan\n\n[Sketch](brindle://visual/{v['id']})")
        db.delete_workspace(ws.id)
        assert visuals.get(db, v["id"])["id"] == v["id"]

    refused = client.get(f"/v1/visuals/{v['id']}/linked", params=params)
    never_existed = client.get("/v1/visuals/v_000000000000/linked", params=params)

    assert refused.status_code == never_existed.status_code == 404
    assert refused.json()["error"]["code"] == "not_found"
    assert refused.json() == never_existed.json()


@pytest.mark.variant("incident: staff build 96 shipped visuals hidden because nothing set the old opt-in flag")
def test_visuals_are_on_unless_switched_off(monkeypatch):
    # The staff build shipped with visuals hidden: nothing set the old opt-in flag.
    monkeypatch.delenv("BRINDLE_VISUALS", raising=False)
    assert visuals.enabled()
    monkeypatch.setenv("BRINDLE_VISUALS", "0")
    assert not visuals.enabled()


@pytest.mark.variant("a live MCP connection must receive tool-list changes when visuals are disabled")
def test_the_visuals_setting_flips_the_feature_and_every_running_agents_tools_live(monkeypatch):
    import asyncio

    from mcp import Client

    from brindle import config

    monkeypatch.delenv("BRINDLE_VISUALS", raising=False)
    monkeypatch.delenv("BRINDLE_AGENT_ID", raising=False)
    async def tool_names(client):
        return {t.name for t in (await client.list_tools()).tools} & set(mcp_server.VISUAL_TOOLS)

    async def flow():
        async with Client(mcp_server.mcp) as client, client.listen(tools_list_changed=True) as events:
            assert await tool_names(client) == set(mcp_server.VISUAL_TOOLS)
            ticks = asyncio.Queue()

            waiting = asyncio.Event()

            async def wait(_):
                waiting.set()
                await ticks.get()
            watcher = asyncio.create_task(mcp_server._watch_visuals(wait))
            await waiting.wait()                  # the watcher has read the setting: on
            config.set_user("visuals_enabled", "off")
            assert not visuals.enabled()          # same process, no restart
            ticks.put_nowait(None)
            await asyncio.wait_for(anext(aiter(events)), 5)    # tools/list_changed arrived
            assert await tool_names(client) == set()
            config.set_user("visuals_enabled", "on")
            assert await tool_names(client) == set(mcp_server.VISUAL_TOOLS)
            watcher.cancel()
        monkeypatch.setenv("BRINDLE_VISUALS", "0")      # the override beats the setting
        assert not visuals.enabled()

    asyncio.run(flow())
