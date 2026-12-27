"""Kept docs retain append-only, checksummed versions after source pruning."""

import json
import os
import shutil
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from brindle import agents, bus, plan_docs, plans, visuals, visual_offers
from brindle.daemon.app import build_app
from brindle.db import Agent, DB, Workspace
from brindle.service.errors import ServiceError


@pytest.fixture
def kept_session(db, tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setattr(visual_offers, "consume", lambda c, root, kind: None)
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: True)
    repo = tmp_path / "repo"
    ws = Workspace("ws1", str(repo), "main", "main", "main", None, str(repo), None, "brindle-ws1", time.time())
    db.add_workspace(ws)
    boss = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "%1", None, time.time(),
                 headless=1)
    db.add_agent(boss)
    return ws, boss


@pytest.fixture
def client():
    from starlette.testclient import TestClient

    with TestClient(build_app("t" * 43), headers={"Authorization": f"Bearer {'t' * 43}"}) as c:
        yield c


@pytest.mark.variant("every version still reads back after its source page is pruned and its session deleted")
def test_kept_visual_versions_outlive_pruning_and_session(db, kept_session, monkeypatch):
    ws, boss = kept_session
    monkeypatch.setattr(visuals, "KEEP_REVISIONS", 5)
    current = visuals.publish(db, boss, "Board", "<p>revision 1</p>")
    visuals.keep(db, current["id"])
    with db.tx() as c:
        c.execute("DELETE FROM kept_visual_versions WHERE visual_id=?", (current["id"],))
    expected = ["<p>revision 1</p>"]
    for number in range(2, 56):
        text = f"<p>revision {number}</p>"
        visuals.publish(db, boss, "Board", text, visual_id=current["id"])
        expected.append(text)

    assert [item["rev"] for item in visuals.kept_versions(db, current["id"])] == list(range(55, 0, -1))
    for rev, content in enumerate(expected, 1):
        assert visuals.kept_page(db, current["id"], rev).decode() == content
    db.delete_workspace(ws.id)
    for rev, content in enumerate(expected, 1):
        assert visuals.kept_page(db, current["id"], rev).decode() == content


@pytest.mark.variant("a small edit to a large page is saved as the change, not as another whole page")
def test_small_kept_edit_stores_only_its_change(db, kept_session):
    ws, boss = kept_session
    original = "<p>" + ("unchanged paragraph\n" * 1000) + "old</p>"
    current = visuals.publish(db, boss, "Large", original)
    visuals.keep(db, current["id"])
    # An older bookmark can be the only surviving copy of its revision.
    db.conn.execute("DELETE FROM kept_visual_versions WHERE visual_id=?", (current["id"],))
    visuals.page_path(ws.repo_root, boss.id, current["id"], 1).unlink()
    revised = original[:-6] + "new</p>"
    visuals.publish(db, boss, "Large", revised, visual_id=current["id"])

    payloads = db.conn.execute("SELECT payload FROM kept_visual_versions WHERE visual_id=? ORDER BY rev",
                               (current["id"],)).fetchall()
    assert len(payloads[0]["payload"]) == len(original)
    assert len(payloads[1]["payload"]) < 100
    assert visuals.kept_page(db, current["id"], 1).decode() == original
    assert visuals.kept_page(db, current["id"], 2).decode() == revised


@pytest.mark.variant("read across commit and promotion, including a stage moved just before opening it")
@pytest.mark.parametrize("stop_at", ["before-commit", "after-commit", "after-move", "while-reading"])
def test_interrupted_refresh_keeps_the_original_revision(db, kept_session, monkeypatch, client, stop_at):
    ws, boss = kept_session
    visual_id = visuals.publish(db, boss, "First", "<p>one</p>")["id"]
    answer = {"option": "A", "note": "original answer", "at": time.time(), "attachments": []}
    db.conn.execute("UPDATE visuals SET answer=? WHERE id=?", (json.dumps(answer), visual_id))
    visuals.keep(db, visual_id)
    path = visuals.kept_page(db, visual_id)
    db.conn.execute("DELETE FROM kept_visual_versions WHERE visual_id=?", (visual_id,))
    first_source = visuals.page_path(ws.repo_root, boss.id, visual_id, 1)

    class EngineStopped(BaseException):
        pass

    real_write = visuals._write_atomic
    real_tx = db.tx
    real_replace = Path.replace

    def stop_after_stage(target, data):
        real_write(target, data)
        if target.parent == path.parent:
            raise EngineStopped

    @contextmanager
    def stop_after_commit():
        with real_tx() as c:
            yield c
            new_bookmark = c.execute("SELECT rev FROM kept_visuals WHERE id=?", (visual_id,)).fetchone()[0] == 2
        if new_bookmark:
            raise EngineStopped

    def stop_after_move(staged, target):
        real_replace(staged, target)
        if target == path:
            raise EngineStopped

    with monkeypatch.context() as m:
        if stop_at == "before-commit":
            m.setattr(visuals, "_write_atomic", stop_after_stage)
        elif stop_at in {"after-commit", "while-reading"}:
            m.setattr(db, "tx", stop_after_commit)
        else:
            m.setattr(Path, "replace", stop_after_move)
        with pytest.raises(EngineStopped):
            visuals.publish(db, boss, "Second", "<p>two</p>", visual_id=visual_id)

    reopened = DB(db.path)
    try:
        committed = stop_at != "before-commit"
        url = f"/v1/kept-visuals/{visual_id}"
        with monkeypatch.context() as m:
            if stop_at == "while-reading":
                staged = visuals.kept_page(reopened, visual_id)
                read = Path.read_bytes

                def move_before_open(target):
                    if target == staged:
                        target.replace(path)
                    return read(target)

                m.setattr(Path, "read_bytes", move_before_open)
            assert client.get(f"{url}/html").content == (b"<p>two</p>" if committed else b"<p>one</p>")
        assert visuals.get_kept(reopened, visual_id)["rev"] == (2 if committed else 1)
        if committed:
            assert client.get(f"{url}/versions").json()["current_rev"] == 2
        details = client.get(url).json()
        assert details["title"] == ("Second" if committed else "First")
        if committed:
            assert details.get("answer") is None
        else:
            assert {key: details["answer"][key] for key in answer} == answer
        assert path.read_bytes() == (b"<p>two</p>" if stop_at in {"after-move", "while-reading"} else b"<p>one</p>")
        visuals.refresh_stale_kept(reopened)
        assert path.read_bytes() == b"<p>two</p>"
        assert list(path.parent.iterdir()) == [path]
        assert visuals.kept_page(reopened, visual_id, 1) == b"<p>one</p>"
        assert visuals.kept_page(reopened, visual_id, 2) == b"<p>two</p>"

        monkeypatch.setattr(visuals, "KEEP_REVISIONS", 1)
        visuals.publish(reopened, boss, "Board", "<p>three</p>", visual_id=visual_id)
        assert not first_source.exists()
        assert not visuals.page_path(ws.repo_root, boss.id, visual_id, 2).exists()
        assert visuals.kept_page(reopened, visual_id, 1) == b"<p>one</p>"
        assert visuals.kept_page(reopened, visual_id, 2) == b"<p>two</p>"
    finally:
        reopened.conn.close()


@pytest.mark.slow("exercise a kept write with a denied source-file prune")
def test_source_prune_failure_does_not_fail_a_committed_keep(db, kept_session, monkeypatch):
    ws, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.publish(db, boss, "Board", "<p>two</p>", visual_id=current["id"])
    monkeypatch.setattr(visuals, "KEEP_REVISIONS", 1)
    old_source = visuals.page_path(ws.repo_root, boss.id, current["id"], 1)
    real_unlink = Path.unlink

    def fail_old_source(path, *args, **kwargs):
        if path == old_source:
            raise PermissionError("source revision is read-only")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_old_source)

    visuals.keep(db, current["id"])

    assert visuals.get_kept(db, current["id"])["rev"] == 2
    assert [row["rev"] for row in visuals.kept_versions(db, current["id"])] == [2, 1]
    assert visuals.kept_page(db, current["id"], 1).decode() == "<p>one</p>"
    assert old_source.is_file()
    monkeypatch.setattr(Path, "unlink", real_unlink)
    visuals.refresh_stale_kept(db)
    assert not old_source.exists()


@pytest.mark.variant("a denied file removal rolls back the bookmark and its history")
@pytest.mark.parametrize("denied", [False, True], ids=["removed", "open-file"])
def test_unkeep_deletes_kept_versions(db, kept_session, monkeypatch, denied):
    _, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.keep(db, current["id"])
    visuals.publish(db, boss, "Board", "<p>two</p>", visual_id=current["id"])

    if denied:
        path = visuals.kept_page(db, current["id"])
        unlink = Path.unlink

        def deny_open_file(target, *args, **kwargs):
            if target == path:
                raise PermissionError(target)
            return unlink(target, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", deny_open_file)
        with pytest.raises(PermissionError):
            visuals.unkeep(db, current["id"])
        assert visuals.get_kept(db, current["id"])["rev"] == 2
        assert visuals.kept_page(db, current["id"], read=True) == b"<p>two</p>"
        assert [row["rev"] for row in visuals.kept_versions(db, current["id"])] == [2, 1]
        return

    visuals.unkeep(db, current["id"])
    assert db.conn.execute("SELECT COUNT(*) FROM kept_visual_versions WHERE visual_id=?", (current["id"],)).fetchone()[0] == 0


@pytest.mark.variant("a first Keep the engine died in leaves a file no row names, which must go with the session")
def test_removing_session_cleans_up_an_interrupted_first_keep(db, kept_session, monkeypatch):
    ws, boss = kept_session
    vid = visuals.publish(db, boss, "Board", "<p>one</p>")["id"]
    folder = visuals.kept_path(ws.repo_root, vid).parent
    write = visuals._write_atomic

    class EngineStopped(BaseException):
        pass

    def stop_after_stage(target, data):
        write(target, data)
        if target.parent == folder:
            raise EngineStopped

    monkeypatch.setattr(visuals, "_write_atomic", stop_after_stage)
    with pytest.raises(EngineStopped):
        visuals.keep(db, vid)
    assert list(folder.iterdir())
    assert db.delete_workspace(ws.id)
    assert not list(folder.iterdir())


def test_keep_succeeds_when_stage_row_cleanup_is_busy(db, kept_session, monkeypatch):
    _, boss = kept_session
    vid = visuals.publish(db, boss, "Board", "<p>one</p>")["id"]
    path = visuals.kept_path(visuals.get(db, vid)["repo_root"], vid)
    replace = Path.replace
    other = DB(db.path)
    held = []

    def move_then_hold_writer(staged, target):
        result = replace(staged, target)
        if target == path:
            other.conn.execute("BEGIN IMMEDIATE")
            held.append(target)
        return result

    for conn in (db.conn, other.conn):      # neither connection waits for the other
        conn.execute("PRAGMA busy_timeout(0)")
    try:
        with monkeypatch.context() as m:
            m.setattr(Path, "replace", move_then_hold_writer)
            visuals.keep(db, vid)
    finally:
        other.conn.close()
    assert held == [path]

    assert visuals.kept_page(db, vid, read=True) == b"<p>one</p>"
    visuals.refresh_stale_kept(db)
    assert visuals.kept_page(db, vid) == path


@pytest.mark.variant("reading a kept doc must not wait on the lock a deletion holds")
def test_kept_reads_can_finish_during_plan_deletion(db, kept_session, client, monkeypatch):
    _, boss = kept_session
    vid = _new_plan(db, boss)
    visuals.keep(db, vid)
    acquire = visuals.filelock.acquire

    def acquire_without_waiting(fd, *, shared=False, blocking=True):
        return acquire(fd, shared=shared, blocking=False)

    db_path = Path(db.path).resolve()
    lock = db_path.with_name(f".{db_path.name}.kept-visuals") / f"{vid}.lock"
    # Plan deletion holds this file lock while deleting the Library copy.
    with visuals.filelock.locked(lock):
        monkeypatch.setattr(visuals.filelock, "acquire", acquire_without_waiting)
        url = f"/v1/kept-visuals/{vid}"
        assert b"Safe" in client.get(f"{url}/html").content
        assert client.get(f"{url}/versions").json()["current_rev"] == 1


@pytest.mark.variant("an Unkeep and Keep part-way through a read must not serve another version in its place")
def test_kept_page_does_not_substitute_an_earlier_version_after_rekeep(db, kept_session):
    ws, boss = kept_session
    vid = visuals.publish(db, boss, "Board", "<p>one</p>")["id"]
    visuals.keep(db, vid)
    visuals.publish(db, boss, "Board", "<p>two</p>", visual_id=vid)
    visuals.publish(db, boss, "Board", "<p>three</p>", visual_id=vid)
    visuals.page_path(ws.repo_root, boss.id, vid, 2).unlink()
    writer = DB(db.path)

    def replace_archive(sql):
        if "kept_visual_versions" in sql and "payload" in sql:
            visuals.unkeep(writer, vid)
            visuals.keep(writer, vid)

    db.conn.set_trace_callback(replace_archive)
    try:
        with pytest.raises(ServiceError) as error:
            visuals.kept_page(db, vid, 2)
        assert error.value.http_status == 404
    finally:
        db.conn.set_trace_callback(None)
        writer.conn.close()
    assert [item["rev"] for item in visuals.kept_versions(db, vid)] == [3, 1]


@pytest.mark.variant("a doc kept before versions existed gains its first one without its text changing")
@pytest.mark.parametrize("remove_session", [False, True])
def test_matching_pre_version_bookmark_backfills_its_available_archive(db, kept_session, remove_session):
    ws, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>still current</p>")
    visuals.keep(db, current["id"])
    db.conn.execute("DELETE FROM kept_visual_versions WHERE visual_id=?", (current["id"],))

    if remove_session:
        db.delete_workspace(ws.id)
        assert not visuals.page_path(ws.repo_root, boss.id, current["id"], 1).parent.exists()
    else:
        visuals.refresh_stale_kept(db)

    assert [(item["rev"], item["saved"]) for item in visuals.kept_versions(db, current["id"])] == [(1, True)]
    assert visuals.kept_page(db, current["id"], 1).decode() == "<p>still current</p>"


@pytest.mark.variant("a revision that could not be saved must outlive pruning until it is")
@pytest.mark.parametrize("remove_session", [False, True])
def test_unarchived_revisions_survive_pruning_until_recovery(db, kept_session, monkeypatch, remove_session):
    ws, boss = kept_session
    monkeypatch.setattr(visuals, "KEEP_REVISIONS", 2)
    current = visuals.publish(db, boss, "Board", "<p>revision 1</p>")
    visuals.keep(db, current["id"])
    with db.tx() as c:
        c.execute("DELETE FROM kept_visual_versions WHERE visual_id=?", (current["id"],))

    def no_kept_directory(repo_root):
        raise OSError("kept store unavailable")

    with monkeypatch.context() as m:
        m.setattr(visuals, "kept_root", no_kept_directory)
        for number in range(2, 6):
            visuals.publish(db, boss, "Board", f"<p>revision {number}</p>", visual_id=current["id"])
        source = visuals.page_path(ws.repo_root, boss.id, current["id"], 1)
        assert source.is_file()
        if remove_session:
            assert db.delete_workspace(ws.id)
            assert source.is_file()
            rmtree = shutil.rmtree

            def fail_partway(directory, *args, **kwargs):
                m.setattr(shutil, "rmtree", rmtree)
                source.unlink()
                raise OSError("busy")

    if remove_session:
        with monkeypatch.context() as m:
            m.setattr(shutil, "rmtree", fail_partway)
            visuals.refresh_stale_kept(db)
        assert not source.exists() and source.parent.exists()

    visuals.refresh_stale_kept(db)
    assert [item["rev"] for item in visuals.kept_versions(db, current["id"])] == [5, 4, 3, 2, 1]
    if remove_session:
        assert not source.parent.exists()
        assert db.conn.execute("SELECT 1 FROM visuals WHERE id=?", (current["id"],)).fetchone() is None
    else:
        assert not visuals.page_path(ws.repo_root, boss.id, current["id"], 3).exists()
        assert visuals.page_path(ws.repo_root, boss.id, current["id"], 4).is_file()
        visuals.publish(db, boss, "Board", "<p>revision 6</p>", visual_id=current["id"])
        assert not visuals.page_path(ws.repo_root, boss.id, current["id"], 4).exists()
    assert visuals.kept_page(db, current["id"], 4).decode() == "<p>revision 4</p>"


@pytest.mark.variant("recover a lost committed stage while the old final file is still present")
@pytest.mark.parametrize("pending", [False, True], ids=["missing-final", "missing-stage"])
def test_stale_kept_refresh_repairs_missing_file_and_metadata(db, kept_session, monkeypatch, pending):
    _, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.keep(db, current["id"])
    path = visuals.kept_page(db, current["id"])
    expected = "<p>one</p>"
    if pending:
        expected = "<p>two</p>"

        def destination_open(staged, target):
            raise PermissionError(target)

        with monkeypatch.context() as m:
            m.setattr(Path, "replace", destination_open)
            visuals.publish(db, boss, "Board", expected, visual_id=current["id"])
        staged = visuals.kept_page(db, current["id"])
        assert staged.read_text(encoding="utf-8") == expected
        assert path.read_text(encoding="utf-8") == "<p>one</p>"
        staged.unlink()
        with pytest.raises(ServiceError) as error:
            visuals.kept_page(db, current["id"], read=True)
        assert error.value.code == "not_found"
    else:
        path.unlink()
    assert visuals.kept_history(db, current["id"])["current_rev"] is None
    db.conn.execute("UPDATE visuals SET title='Renamed', answer=? WHERE id=?",
                    ('{"option":"A","note":"updated"}', current["id"]))

    visuals.refresh_stale_kept(db)

    assert path.read_text(encoding="utf-8") == expected
    kept = visuals.get_kept(db, current["id"])
    assert kept["title"] == "Renamed" and json.loads(kept["answer"]) == {"option": "A", "note": "updated"}
    assert [item["rev"] for item in visuals.kept_versions(db, current["id"])] == ([2, 1] if pending else [1])


def _new_plan(db, boss):
    def start_plan(c, visual_id, rev):
        c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at)"
                  " VALUES (?,?,?,'Safe','[]','[]','open',10,10)", (visual_id, boss.id, rev))
        plan_docs.insert_revision(c, visual_id, rev, "person", "proposal", "Safe", [], "Safe", [], [], None, [], 10)

    return visuals.publish(db, boss, "Plan", "<p>Safe</p>", kind="plan", extra=start_plan)["id"]


def _edit_plan(db, visual_id, markdown):
    with db.tx() as c:
        c.execute("UPDATE plans SET rev=2, markdown=? WHERE id=?", (markdown, visual_id))
        c.execute("UPDATE visuals SET rev=2 WHERE id=?", (visual_id,))
        plan_docs.insert_revision(c, visual_id, 2, "person", "edit", markdown, [], markdown, [], [], None, [], 20)


def test_kept_writing_plan_archives_its_first_proposal(db, kept_session):
    _, boss = kept_session
    visual_id = plans.begin(db, boss.id)
    visuals.keep(db, visual_id)
    path = visuals.kept_page(db, visual_id)
    assert visuals.kept_versions(db, visual_id) == []

    plans.propose(db, boss, "First proposal", plan_id=visual_id)

    assert [item["rev"] for item in visuals.kept_versions(db, visual_id)] == [1]
    assert b"First proposal" in path.read_bytes()
    assert visuals.kept_page(db, visual_id, 1) == path.read_bytes()

    visuals.unkeep(db, visual_id)
    plans.ask_for_approval(db, visual_id, 1, asked_by=plan_docs.SUPERVISOR)
    plans.start_draft(db, visual_id, author=plan_docs.PERSON)
    visuals.keep(db, visual_id)
    assert [item["rev"] for item in visuals.kept_versions(db, visual_id)] == [2, 1]
    assert visuals.kept_page(db, visual_id, 2) == visuals.kept_page(db, visual_id, 1)
    db.conn.execute("DELETE FROM kept_visual_versions WHERE visual_id=? AND rev=2", (visual_id,))
    visuals.refresh_stale_kept(db)
    assert visuals.kept_page(db, visual_id, 2) == path.read_bytes()


@pytest.mark.variant("a live draft at the same revision must not overwrite the only copy of the approved text")
@pytest.mark.parametrize("refused", [False, True], ids=["safe-draft", "refused-draft"])
def test_legacy_plan_bookmark_survives_same_revision_draft(db, kept_session, monkeypatch, refused):
    _, boss = kept_session
    visual_id = _new_plan(db, boss)
    visuals.keep(db, visual_id)
    path = visuals.kept_page(db, visual_id)
    original = path.read_bytes()
    db.conn.execute("DELETE FROM kept_visual_versions WHERE visual_id=?", (visual_id,))
    db.conn.execute("DELETE FROM plan_revisions WHERE plan_id=?", (visual_id,))

    draft_text = "api_key = Zq8vR2mK7pX4tL9wB3nY6cH1" if refused else "Safe live edit"

    class Draft:
        def sections(self):
            return {plan_docs.LEDE: draft_text}

    monkeypatch.setattr(plan_docs, "draft", lambda db, p: Draft())
    reopened = DB(db.path)
    real_replace = Path.replace

    def check_archive_before_replace(staged, target):
        if target == path:
            assert visuals.kept_page(reopened, visual_id, 1) == original
        return real_replace(staged, target)

    monkeypatch.setattr(Path, "replace", check_archive_before_replace)
    try:
        visuals.keep(db, visual_id, refresh=True)
        assert visuals.kept_page(reopened, visual_id, 1) == original
        if refused:
            assert path.read_bytes() == original
        else:
            assert draft_text.encode() in path.read_bytes()
    finally:
        reopened.conn.close()


def test_secret_revision_is_listed_without_replacing_saved_page(db, kept_session, monkeypatch):
    ws, boss = kept_session
    refused = "api_key = Zq8vR2mK7pX4tL9wB3nY6cH1"
    board_id = visuals.publish(db, boss, "Board", "<p>Safe</p>")["id"]
    visuals.keep(db, board_id)
    visuals.page_path(ws.repo_root, boss.id, board_id, 2).write_text(f"<p>{refused}</p>", encoding="utf-8")
    db.conn.execute("UPDATE visuals SET rev=2 WHERE id=?", (board_id,))

    visual_id = _new_plan(db, boss)
    visuals.keep(db, visual_id)
    _edit_plan(db, visual_id, refused)
    visuals.refresh_stale_kept(db)

    assert [(row["rev"], row["saved"]) for row in visuals.kept_versions(db, board_id)] == [(2, False), (1, True)]
    assert visuals.kept_page(db, board_id).read_bytes() == b"<p>Safe</p>"

    history = visuals.kept_history(db, visual_id)
    assert [(item["rev"], item["saved"]) for item in history["versions"]] == [(2, False), (1, True)]
    assert history["current_rev"] == 1
    assert "Safe" in visuals.kept_page(db, visual_id).read_text(encoding="utf-8")
    with pytest.raises(ServiceError):
        visuals.kept_page(db, visual_id, 2)

    def events():
        return bus.tail(db, kinds=("visual.kept",))

    before = events()
    visuals.refresh_stale_kept(db)
    visuals.refresh_kept(db, visual_id)
    assert events() == before

    class SafeDraft:
        def sections(self):
            return {plan_docs.LEDE: "Safe live edit"}

    monkeypatch.setattr(plan_docs, "draft", lambda db, p: SafeDraft())
    visuals.refresh_stale_kept(db)
    assert "Safe live edit" in visuals.kept_page(db, visual_id).read_text(encoding="utf-8")
    assert visuals.kept_history(db, visual_id)["current_rev"] is None
    assert len(events()) == len(before) + 1
    visuals.refresh_kept(db, visual_id)
    assert len(events()) == len(before) + 1

    # Discard rolls back the plan revision while the visual card keeps its sequence.
    monkeypatch.setattr(plan_docs, "draft", lambda db, p: None)
    with db.tx() as c:
        plan_docs.discard_draft_revisions(c, visual_id, 1, 30)
        c.execute("UPDATE plans SET rev=1, markdown='Safe' WHERE id=?", (visual_id,))
    visuals.refresh_stale_kept(db)
    assert visuals.kept_history(db, visual_id)["current_rev"] == 1
    assert len(events()) == len(before) + 2
    visuals.refresh_stale_kept(db)
    assert len(events()) == len(before) + 2

    # A live edit of an already saved revision has its own content.
    monkeypatch.setattr(plan_docs, "draft", lambda db, p: SafeDraft())
    visuals.refresh_stale_kept(db)
    assert visuals.kept_history(db, visual_id)["current_rev"] is None
    draft_page = visuals.kept_page(db, visual_id).read_bytes()
    archived_page = visuals.kept_page(db, visual_id, 1)
    assert b"Safe live edit" in draft_page and b"Safe live edit" not in archived_page

    class RefusedDraft:
        def sections(self):
            return {plan_docs.LEDE: refused}

    monkeypatch.setattr(plan_docs, "draft", lambda db, p: RefusedDraft())
    visuals.refresh_kept(db, visual_id)
    assert visuals.kept_page(db, visual_id).read_bytes() == draft_page
    assert visuals.kept_page(db, visual_id, 1) == archived_page
    assert visuals.kept_history(db, visual_id)["current_rev"] is None
    db.delete_workspace(ws.id)
    assert not visuals.page_path(ws.repo_root, boss.id, board_id, 2).parent.exists()


def test_backfilled_versions_use_source_dates(db, kept_session):
    ws, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visual_id = current["id"]
    visuals.keep(db, visual_id)
    bookmark = visuals.kept_page(db, visual_id)
    os.utime(bookmark, (100, 100))
    db.conn.execute("DELETE FROM kept_visual_versions WHERE visual_id=?", (visual_id,))
    visuals.page_path(ws.repo_root, boss.id, visual_id, 1).unlink()
    for rev, at in [(2, 200), (3, 300)]:
        source = visuals.page_path(ws.repo_root, boss.id, visual_id, rev)
        source.write_text(f"<p>{rev}</p>", encoding="utf-8")
        os.utime(source, (at, at))
    db.conn.execute("UPDATE visuals SET rev=3 WHERE id=?", (visual_id,))

    visuals.refresh_stale_kept(db)

    assert [(item["rev"], item["at"]) for item in visuals.kept_versions(db, visual_id)] == [
        (3, 300), (2, 200), (1, 100),
    ]
    os.utime(bookmark, (400, 400))
    db.conn.execute("DELETE FROM kept_visual_versions WHERE visual_id=? AND rev=3", (visual_id,))
    visuals.refresh_stale_kept(db)
    assert visuals.kept_versions(db, visual_id)[0]["at"] == 300

    plan_id = _new_plan(db, boss)
    _edit_plan(db, plan_id, "Revised")
    visuals.keep(db, plan_id)
    assert [(item["rev"], item["at"]) for item in visuals.kept_versions(db, plan_id)] == [(2, 20), (1, 10)]

    # Pre-release archives stored the time of Keep. Their saved deltas survive the upgrade.
    with db.tx() as c:
        c.execute("ALTER TABLE kept_visuals DROP COLUMN refused_checksum")
        c.execute("UPDATE kept_visual_versions SET at=400")
    reopened = DB(db.path)
    try:
        assert [item["at"] for item in visuals.kept_versions(reopened, visual_id)] == [None, None, None]
        assert [item["at"] for item in visuals.kept_versions(reopened, plan_id)] == [20, 10]
        assert visuals.kept_page(reopened, visual_id, 2) == b"<p>2</p>"
    finally:
        reopened.conn.close()


def test_first_keep_of_a_secret_page_fails_without_a_bookmark(db, kept_session):
    ws, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>safe</p>")
    page = visuals.page_path(ws.repo_root, boss.id, current["id"], 1)
    page.write_text("<p>api_key = Zq8vR2mK7pX4tL9wB3nY6cH1</p>", encoding="utf-8")

    with pytest.raises(ServiceError) as error:
        visuals.keep(db, current["id"])

    assert (error.value.code, error.value.http_status) == ("secret", 400)
    assert visuals.kept(db) == []
    assert db.conn.execute("SELECT 1 FROM kept_visual_versions").fetchone() is None
    assert visuals.get(db, current["id"])["kept_at"] is None
    assert not visuals.kept_path(ws.repo_root, current["id"]).exists()


def test_version_routes_return_exact_revisions_after_session_removal(db, kept_session, client):
    ws, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.publish(db, boss, "Board", "<p>two</p>", visual_id=current["id"])
    source = visuals.page_path(ws.repo_root, boss.id, current["id"], 1)
    original = source.read_bytes()
    source.unlink()
    visuals.keep(db, current["id"])
    source.write_bytes(original)
    visuals.refresh_stale_kept(db)
    db.delete_workspace(ws.id)

    versions = client.get(f"/v1/kept-visuals/{current['id']}/versions")
    assert versions.status_code == 200
    assert versions.json()["current_rev"] == 2
    items = versions.json()["versions"]
    assert [item["rev"] for item in items] == [2, 1]
    assert all(set(item) == {"rev", "at", "by", "saved"} and isinstance(item["at"], (int, float))
               and item["saved"] is True for item in items)
    assert client.get(f"/v1/kept-visuals/{current['id']}/html?rev=1").text == "<p>one</p>"
    assert client.get(f"/v1/kept-visuals/{current['id']}/html?rev=2").text == "<p>two</p>"


def test_kept_pages_obey_visuals_feature_gate(db, kept_session, client, monkeypatch):
    _, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.keep(db, current["id"])
    visuals.publish(db, boss, "Board", "<p>two</p>", visual_id=current["id"])
    monkeypatch.setenv("BRINDLE_VISUALS", "off")

    response = client.get(f"/v1/kept-visuals/{current['id']}/html?rev=1")
    latest = client.get(f"/v1/kept-visuals/{current['id']}/html")

    assert response.status_code == 404
    assert latest.status_code == 404


def test_kept_page_rejects_invalid_revision_numbers(db, kept_session, client):
    _, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.keep(db, current["id"])
    url = f"/v1/kept-visuals/{current['id']}/html"

    results = {rev: client.get(url, params={"rev": rev}).status_code
               for rev in ("", "0", "-1", "١", "²", str(2**63), "9" * 5000)}
    assert results == dict.fromkeys(results, 400)
    assert client.get(url, params={"rev": str(2**63 - 1)}).status_code == 404


def test_invalid_kept_ids_do_not_create_lock_files(db):
    db_path = Path(db.path).resolve()
    lock_dir = db_path.with_name(f".{db_path.name}.kept-visuals")

    for operation in (visuals.keep, visuals.unkeep):
        for visual_id in ("../../outside", "v_000000000000"):
            with pytest.raises(Exception):
                operation(db, visual_id)

    assert not lock_dir.exists()


@pytest.mark.variant("an Unkeep waiting on a refresh whose commit fails still removes every file")
def test_failed_kept_row_commit_leaves_the_file_for_unkeep(db, kept_session, monkeypatch):
    _, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.keep(db, current["id"])
    visuals.publish(db, boss, "Board", "<p>two</p>", visual_id=current["id"])
    path = visuals.kept_page(db, current["id"])
    path.write_bytes(b"<p>one</p>")
    db.conn.execute("UPDATE visuals SET title='Changed' WHERE id=?", (current["id"],))
    before = b"<p>one</p>"
    db.conn.execute("CREATE TRIGGER fail_kept_version BEFORE UPDATE ON kept_visuals"
                    " BEGIN SELECT RAISE(ABORT, 'test write failure'); END")
    db_path = Path(db.path).resolve()
    lock = db_path.with_name(f".{db_path.name}.kept-visuals") / f"{current['id']}.lock"
    started = threading.Event()
    finished = threading.Event()
    other = DB(db.path)
    real_write = visuals._write_atomic

    def remove_after_lock():
        started.set()
        visuals.unkeep(other, current["id"])
        finished.set()

    thread = threading.Thread(target=remove_after_lock)
    def write_then_check(staged, data):
        real_write(staged, data)
        assert path.read_bytes() == before
        with pytest.raises(BlockingIOError):
            with visuals.filelock.locked(lock, blocking=False):
                pass
        thread.start()
        assert started.wait()

    monkeypatch.setattr(visuals, "_write_atomic", write_then_check)

    with pytest.raises(Exception):
        visuals.keep(db, current["id"], refresh=True)
    thread.join()
    other.conn.close()

    assert finished.is_set()
    assert not path.exists()
    assert not list(path.parent.iterdir())
    assert db.conn.execute("SELECT 1 FROM kept_visuals WHERE id=?", (current["id"],)).fetchone() is None
