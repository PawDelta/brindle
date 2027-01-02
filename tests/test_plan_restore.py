import copy
import os
import shutil
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from brindle import agents, plan_docs, plans, procs, visual_offers, visuals
from brindle import db as db_schema
from brindle.daemon.app import build_app
from brindle.db import DB
from brindle.pro import analysis_docs as ad
from brindle.pro import shared_docs, shared_reader
from brindle.service.errors import ServiceError
from pro_fixtures import backend, fixed_identity, pro_env, signing_key  # noqa: F401 - fixtures
from test_plans import AUTH, DECISIONS, TOKEN, asked, session  # noqa: F401 - fixture
from test_shared_plan_docs import DESIGN, DOC, TEAM, parts, sent  # noqa: F401 - fixture
from plan_drafts import waiting_draft


def test_restore_appends_a_copy_and_keeps_the_history_and_comments(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "# First title\n\nFirst overview\n\n## Plan\n\nOriginal.",
                        decisions=DECISIONS, ask="Review the first plan", title="First title", plan_id=waiting_draft(db))["id"]
    plans.propose(db, boss, "# Second title\n\n## Plan\n\nSecond.", plan_id=pid, title="Second title")
    visuals.keep(db, pid)
    assert [row["rev"] for row in visuals.kept_versions(db, pid)] == [2, 1]
    assert "First overview" in visuals.kept_page(db, pid, 1).decode("utf-8")
    assert "Second." in visuals.kept_page(db, pid, 2).decode("utf-8")
    plan_docs.edit(db, pid, 2, "s1", 0, "Second", "Third")
    # The kept copy follows an edit, which makes no page of its own, and the restore below.
    assert "Third." in visuals.kept_page(db, pid).read_text(encoding="utf-8")
    copied = visuals.kept_page(db, pid).stat().st_ino        # each write replaces the file
    thread = plan_docs.comment(db, pid, 3, {"kind": "section", "section": "s1"}, "Keep this comment.")
    assert visuals.kept_page(db, pid).stat().st_ino == copied    # a comment changes no text, so nothing is written
    earlier = [plan_docs.revision(db, pid, rev) for rev in (1, 2, 3)]

    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        response = client.post(f"/v1/plans/{pid}/restore", json={"rev": 3, "from_rev": 1})
        assert response.status_code == 200, response.text
        restored = response.json()
        duplicate = client.post(f"/v1/plans/{pid}/restore", json={"rev": 3, "from_rev": 1})
    assert duplicate.status_code == 409
    assert restored["rev"] == 4
    assert "Original." in visuals.kept_page(db, pid).read_text(encoding="utf-8")
    assert visuals.get_kept(db, pid)["title"] == "First title"
    assert [row["id"] for row in restored["threads"]] == [thread]
    assert [plan_docs.revision(db, pid, rev) for rev in (1, 2, 3)] == earlier
    latest = plan_docs.revision(db, pid, 4)
    p = plans.get(db, pid)
    for field in ("lede", "sections", "markdown", "decisions", "split", "ask", "title"):
        assert latest[field] == earlier[0][field]
    assert (p["markdown"], p["decisions"], p["split"], p["ask"], restored["title"]) == (
        earlier[0]["markdown"], earlier[0]["decisions"], earlier[0]["split"], earlier[0]["ask"], earlier[0]["title"])
    expected = {row["rev"]: plans._page(row["title"] or plans.get(db, pid)["title"], row["markdown"])
                for row in db.conn.execute("SELECT rev, title, markdown FROM plan_revisions WHERE plan_id=?", (pid,))}
    db.delete_workspace(boss.workspace_id)
    for rev, page in expected.items():
        assert visuals.kept_page(db, pid, rev).decode("utf-8") == page


@pytest.mark.variant("rejected or unapproved as-built text must not become a saved version")
def test_kept_plan_only_archives_as_built_text_after_approval(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "## Plan\n\nOriginal.", plan_id=waiting_draft(db))["id"]
    visuals.keep(db, pid)
    path = visuals.kept_page(db, pid)
    with db.tx() as c:
        c.executemany("INSERT INTO plan_revisions (plan_id, rev, author, source, lede, sections, markdown,"
                      " decisions, split, changed, created_at, discarded_at)"
                      " VALUES (?,?,'boss','as_built','','[]',?,'[]','[]','[]',1,?)",
                      [(pid, 2, "Rejected text.", 2), (pid, 3, "Text awaiting approval.", None)])

    copied = path.stat().st_ino
    visuals.refresh_stale_kept(db)
    after_refresh = path.stat().st_ino
    visuals.keep(db, pid)
    assert [row["rev"] for row in visuals.kept_versions(db, pid)] == [1]
    assert after_refresh == copied

    with db.tx() as c:
        c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, approved_at)"
                  " VALUES (?,2,3,'approved','person',1,2)", (pid,))
        c.execute("UPDATE plans SET rev=3, markdown='Text awaiting approval.' WHERE id=?", (pid,))
    visuals.refresh_stale_kept(db)

    assert [row["rev"] for row in visuals.kept_versions(db, pid)] == [3, 1]
    assert b"Text awaiting approval." in visuals.kept_page(db, pid, 3)


@pytest.mark.variant("deleting a plan while a linked visual refreshes must leave no kept file behind")
@pytest.mark.slow("exercise kept plan deletion against a concurrent refresh")
def test_kept_plan_deletion_waits_for_failed_refresh_compensation(db, session, monkeypatch):
    from brindle import signin_pause

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Show me a visual.")
    linked = visuals.publish(db, boss, "Linked", "<p>linked one</p>")
    visuals.keep(db, linked["id"])
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, f"## Plan\n\nOriginal. brindle://visual/{linked['id']}", plan_id=waiting_draft(db))["id"]
    assert linked["id"] in visuals.plan_visual_links(db.conn, pid)
    visuals.keep(db, pid)
    kept_plan = visuals.kept_page(db, pid)
    kept = visuals.kept_page(db, linked["id"])
    original = kept.read_bytes()
    with monkeypatch.context() as m:
        m.setattr(visuals, "refresh_kept", lambda *_: None)
        visuals.publish(db, boss, "Linked", "<p>linked two</p>", visual_id=linked["id"])
    changed = visuals.page(db, linked["id"], str(linked["rev"] + 1)).read_bytes()
    db.delete_workspace(boss.workspace_id)
    db.conn.execute("CREATE TRIGGER fail_kept_version BEFORE UPDATE ON kept_visuals"
                    " BEGIN SELECT RAISE(ABORT, 'test write failure'); END")
    monkeypatch.setattr(plans, "kept_owner_ok", lambda *_: True)
    monkeypatch.setattr(plans, "_kept_identity", lambda *, cached: None)
    monkeypatch.setattr(plans, "_kept_for_delete", lambda db_arg, plan_arg: plans._row(db_arg, plan_arg))
    monkeypatch.setattr(shared_docs, "account", lambda: None)
    monkeypatch.setattr(signin_pause, "recorded_identity", lambda *_: None)
    monkeypatch.setattr(signin_pause, "forget_removed_session", lambda *_: None)
    other = DB(db.path)
    lock_path = Path(db.path).resolve().with_name(f".{Path(db.path).name}.kept-visuals") / f"{linked['id']}.lock"
    attempt_checked = threading.Event()
    lock_was_held = []
    deleted = threading.Event()
    deletion_result = []
    deletion_error = []
    real_acquire = visuals.filelock.acquire
    real_release = visuals.filelock.release

    def tracked_acquire(fd, *, shared=False, blocking=True):
        info = os.fstat(fd if isinstance(fd, int) else fd.fileno())
        target = lock_path.stat()
        if (threading.current_thread().name == "plan-deletion" and blocking
                and (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino)):
            try:
                real_acquire(fd, blocking=False)
            except BlockingIOError:
                lock_was_held.append(True)
            else:
                lock_was_held.append(False)
                real_release(fd)
            attempt_checked.set()
        return real_acquire(fd, shared=shared, blocking=blocking)

    def delete_plan():
        try:
            deletion_result.append(plans.delete_kept(other, pid, lambda *_: None))
        except BaseException as error:
            deletion_error.append(error)
        finally:
            deleted.set()

    worker = threading.Thread(target=delete_plan, name="plan-deletion", daemon=True)
    real_write = visuals._write_atomic

    def stage_then_start_delete(path, data):
        real_write(path, data)
        if data == changed:
            assert kept.read_bytes() == original
            worker.start()
            assert attempt_checked.wait(5) or deleted.wait(5)

    monkeypatch.setattr(visuals.filelock, "acquire", tracked_acquire)
    monkeypatch.setattr(visuals, "_write_atomic", stage_then_start_delete)
    with pytest.raises(Exception):
        visuals.keep(db, linked["id"], refresh=True)
    worker.join(5)
    other.conn.close()

    assert not deletion_error, deletion_error
    assert lock_was_held == [True]
    assert not worker.is_alive()
    assert deleted.is_set() and not deletion_error and deletion_result == [{"deleted": pid}]
    assert not kept.exists()
    assert not kept_plan.exists()
    assert not list(kept.parent.iterdir())
    assert db.conn.execute("SELECT 1 FROM kept_visuals WHERE id=?", (pid,)).fetchone() is None


@pytest.mark.variant("shared linked visuals stay locked when eligibility expands before plan deletion")
@pytest.mark.slow("exercise linked visual cleanup after another plan stops referencing it")
@pytest.mark.parametrize("independent", [False, True])
def test_plan_deletion_locks_shared_links_before_library_delete(db, session, monkeypatch, independent):
    from brindle import signin_pause

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Show me a visual.")
    linked = visuals.publish(db, boss, "Linked", "<p>linked</p>")
    visuals.keep(db, linked["id"])
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    first = plans.propose(db, boss, f"## Plan\n\nFirst. brindle://visual/{linked['id']}", plan_id=waiting_draft(db))["id"]
    second = "v_aaaaaaaaaaaa"
    with db.tx() as c:
        c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, question, options, answer,"
                  " read_rev, dismissed_rev, answered_in_chat_rev, consented_by, kept_at, created_at, updated_at)"
                  " SELECT ?, root_id, repo_root, by_agent, kind, title, rev, question, options, answer, read_rev,"
                  " dismissed_rev, answered_in_chat_rev, consented_by, kept_at, created_at, updated_at"
                  " FROM visuals WHERE id=?", (second, first))
        c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, decision, created_at,"
                  " updated_at, ask, approval_notice, library_doc_id, owner) SELECT ?, root_id, rev, markdown,"
                  " decisions, split, state, decision, created_at, updated_at, ask, approval_notice, library_doc_id,"
                  " owner FROM plans WHERE id=?", (second, first))
        c.execute("INSERT INTO plan_revisions (plan_id, rev, author, source, title, lede, sections, markdown,"
                  " decisions, split, ask, changed, created_at, discarded_at) SELECT ?, rev, author, source, title,"
                  " lede, sections, markdown, decisions, split, ask, changed, created_at, discarded_at"
                  " FROM plan_revisions WHERE plan_id=?", (second, first))
    db.delete_workspace(boss.workspace_id)
    if independent:
        # The deleted plan belongs to another ended session. Its linked page has
        # an older bookmark whose source still needs to be backfilled.
        db.conn.execute("UPDATE plans SET root_id='other' WHERE id=?", (first,))
        db.conn.execute("UPDATE visuals SET root_id='other' WHERE id=?", (first,))
        db.conn.execute("DELETE FROM kept_visual_versions WHERE visual_id=?", (linked["id"],))
    monkeypatch.setattr(plans, "kept_owner_ok", lambda *_: True)
    monkeypatch.setattr(plans, "_kept_identity", lambda *, cached: None)
    monkeypatch.setattr(plans, "_kept_for_delete", lambda db_arg, plan_arg: plans._row(db_arg, plan_arg))
    monkeypatch.setattr(shared_docs, "account", lambda: None)
    monkeypatch.setattr(signin_pause, "recorded_identity", lambda *_: None)
    monkeypatch.setattr(signin_pause, "forget_removed_session", lambda *_: None)
    other = DB(db.path)
    real_lock = visuals.kept_mutation_lock
    locked_ids = []
    removed_second = []

    @contextmanager
    def remove_other_plan_after_lock(db_arg, visual_id):
        with real_lock(db_arg, visual_id):
            locked_ids.append(visual_id)
            if not removed_second:
                other.conn.execute("DELETE FROM plans WHERE id=?", (second,))
                removed_second.append(second)
            yield

    monkeypatch.setattr(visuals, "kept_mutation_lock", remove_other_plan_after_lock)
    copied = []

    def delete_library_copy(*args):
        assert locked_ids == sorted({first, linked["id"]})
        copied.append(True)

    result = plans.delete_kept(db, first, delete_library_copy)
    other.conn.close()

    assert result == {"deleted": first}
    assert copied == [True] and removed_second == [second]
    if independent:
        visuals.refresh_stale_kept(db)
        assert visuals.kept_page(db, linked["id"], 1).decode() == "<p>linked</p>"
    assert db.conn.execute("SELECT 1 FROM visuals WHERE id=?", (linked["id"],)).fetchone() is None
    assert bool(db.conn.execute("SELECT 1 FROM kept_visuals WHERE id=?", (linked["id"],)).fetchone()) == independent


def test_a_kept_plan_stays_where_it_was_kept_and_never_remakes_a_deleted_project(db, session, tmp_path):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "## Plan\n\nOriginal.", plan_id=waiting_draft(db))["id"]
    here = visuals.get(db, pid)["repo_root"]
    old = tmp_path / "old-project"
    old.mkdir()
    db.conn.execute("UPDATE visuals SET repo_root=? WHERE id=?", (str(old), pid))
    visuals.keep(db, pid)
    kept = visuals.kept_page(db, pid)
    db.conn.execute("UPDATE visuals SET repo_root=? WHERE id=?", (here, pid))      # the plan moves to another repo

    plan_docs.edit(db, pid, 1, "s1", 0, "Original", "Edited")
    assert visuals.kept_page(db, pid) == kept and "Edited." in kept.read_text(encoding="utf-8")

    shutil.rmtree(old)
    plan_docs.edit(db, pid, 2, "s1", 0, "Edited", "Again")
    visuals.refresh_stale_kept(db)
    assert not old.exists()

    old.mkdir()                             # back again: the copy catches up, and Unkeep takes it away
    visuals.refresh_stale_kept(db)
    assert "Again." in kept.read_text(encoding="utf-8")
    visuals.unkeep(db, pid)
    assert not kept.exists()


def test_restore_refuses_a_plan_with_a_cached_review_lock(db, session, monkeypatch):
    monkeypatch.setattr(shared_docs, "signed_in", lambda store=None: SimpleNamespace(sub="owner", org_id="org"))
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "## Plan\n\nOriginal.", plan_id=waiting_draft(db))["id"]
    plan_docs.edit(db, pid, 1, "s1", 0, "Original", "Edited")
    db.conn.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, local_rev, remote_rev) VALUES (?,?,?,?,?)",
                    (pid, DOC, "owner", 2, 2))
    shared_docs.remember_live_state(db, DOC, 2, "owner", 9.0)
    with pytest.raises(ServiceError) as refused:
        plan_docs.restore(db, pid, 2, 1)
    assert (refused.value.http_status, refused.value.code) == (409, "frozen")
    assert plan_docs.revision(db, pid)["rev"] == 2


@pytest.mark.variant("approvals must reset after a shared restore and the restore must not push twice")
def test_a_restored_shared_plan_syncs_as_a_new_revision_and_needs_new_sign_offs(db, parts):
    pid, library, net = parts
    shared_docs.share(db, pid, TEAM, reviewers=[{"sub": "user_1", "required": True}], **net)
    first = copy.deepcopy(library.content)
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    shared_docs.sync(db, pid, **net)
    asked(db, pid, **net)                                   # out for approval as version 1
    shared_docs.sign_off(db, pid, 2, **net)
    assert plans.gate(db, plans.get(db, pid))["signed"] == 1

    plans.start_draft(db, pid, author=plan_docs.PERSON)     # r3: version 1 is frozen
    shared_docs.sync(db, pid, **net)                        # the draft reaches the Library (Library r3)
    plan_docs.restore(db, pid, 3, 1, **net)
    asked(db, pid)                                          # the restored text out for approval as version 2
    assert plans.gate(db, plans.get(db, pid))["signed"] == 0
    assert (library.rev, library.content) == (4, first)
    assert not shared_docs.sync(db, pid, **net)["pushed"]
    assert plans.gate(db, plans.get(db, pid))["signed"] == 0


@pytest.mark.variant("a Library freeze not yet synced locally must still block restore")
def test_restore_refuses_a_library_freeze_that_hasnt_arrived_locally(db, parts, backend):
    pid, library, net = parts
    shared_docs.share(db, pid, TEAM, **net)
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    shared_docs.sync(db, pid, **net)
    backend.routes[f"GET {DESIGN}"] = lambda _body, _headers: (
        200, {**library.view(), "draft": {"base_rev": 2, "frozen": 3}, "rev": 3})

    with pytest.raises(ServiceError) as refused:
        plan_docs.restore(db, pid, 2, 1, **net)
    assert (refused.value.http_status, refused.value.code) == (409, "frozen")
    assert plan_docs.revision(db, pid)["rev"] == 2


def test_restore_racing_a_library_draft_keeps_both_histories_and_can_be_reconfirmed(db, parts, backend):
    pid, library, net = parts
    shared_docs.share(db, pid, TEAM, **net)
    original = copy.deepcopy(library.content)
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    shared_docs.sync(db, pid, **net)
    retained = [plan_docs.revision(db, pid, n) for n in (1, 2)]
    path = f"POST {DESIGN}/revisions"

    def open_draft(form, headers):
        library.open_draft()
        return library.revise(form, headers)

    backend.routes[path] = open_draft
    with pytest.raises(ServiceError) as refused:
        plan_docs.restore(db, pid, 2, 1, **net)
    assert (refused.value.http_status, refused.value.code) == (409, "live_draft")
    assert plan_docs.revision(db, pid) == retained[1]

    library.draft.insert("summary", 0, "Edited in Library: ")
    library.freeze()
    frozen_content = copy.deepcopy(library.content)
    get_path = f"GET {DESIGN}"
    read_design = backend.routes[get_path]
    backend.routes[get_path] = lambda _body, _headers: (
        200, {**library.view(), "draft": {"base_rev": 2, "frozen": library.rev}})
    shared_docs.sync(db, pid, **net)
    frozen = plan_docs.revision(db, pid)
    assert frozen["rev"] == 3
    assert frozen["sections"][0]["markdown"] == frozen_content["sections"][0]["markdown"]
    assert any(event["kind"] == "freeze" and event["version"] == 3
               for event in plan_docs.timeline(db, pid)["events"])
    assert not plans.to_dto(db, plans.get(db, pid))["threads"]

    library.draft = None
    backend.routes[get_path] = read_design
    backend.routes[path] = library.revise
    shared_docs.sync(db, pid, **net)
    assert not plans.gate(db, plans.get(db, pid))["live"]          # the freeze came in as version 1
    plans.start_draft(db, pid, author=plan_docs.PERSON)             # r4: version 1 is frozen
    shared_docs.sync(db, pid, **net)                                # the draft reaches the Library
    restored = plan_docs.restore(db, pid, 4, 1, **net)
    assert (restored["rev"], library.rev, library.content) == (5, 5, original)
    assert [plan_docs.revision(db, pid, n) for n in (1, 2, 3)] == [*retained, frozen]
    assert plans.to_dto(db, plans.get(db, pid))["sections"] == restored["sections"]


def test_restore_into_an_open_live_draft_goes_through_post_restore_when_offered(db, parts, backend):
    pid, library, net = parts
    shared_docs.share(db, pid, TEAM, **net)
    first = copy.deepcopy(library.content)
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    shared_docs.sync(db, pid, **net)
    library.open_draft()
    features = ["live_restore"]
    posted, moved = [], []
    backend.routes[f"GET {DESIGN}"] = lambda _body, _headers: (200, {**library.view(), "features": features})

    def restore(form, _headers):
        posted.append(form)
        if moved:
            return 409, {"error": "stale", "rev": library.rev}
        library.rev, library.content = library.rev + 1, copy.deepcopy(first)
        return 200, {**library.view(), "features": features}

    backend.routes[f"POST {DESIGN}/restore"] = restore
    shared_docs.sync(db, pid, **net)
    assert plans.to_dto(db, plans.get(db, pid))["live_restore"]     # a draft's, which has no gate

    moved.append(True)        # the Library moved on: reread, nothing changes here, and the user can try again
    with pytest.raises(ad.Refused) as stale:
        plan_docs.restore(db, pid, 2, 1, **net)
    assert (stale.value.status, stale.value.code) == (409, "stale")
    assert plan_docs.revision(db, pid)["rev"] == 2

    moved.clear()
    restored = plan_docs.restore(db, pid, 2, 1, **net)
    assert (restored["rev"], library.rev, library.content) == (3, 3, first)
    assert posted[-1] == {"rev": 2, "from_rev": 1}
    assert library.draft is not None            # the draft stays open: no revision was posted over it
    assert not sent(backend, f"POST {DESIGN}/revisions")[1:]

    features.clear()                             # a server without live_restore keeps the refusal
    with pytest.raises(ServiceError) as refused:
        plan_docs.restore(db, pid, 3, 1, **net)
    assert (refused.value.http_status, refused.value.code) == (409, "live_draft")


def test_live_restore_names_the_librarys_revision_not_the_local_number(db, parts, backend):
    pid, library, net = parts
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")      # local r2 is shared first: the Library's r1
    shared_docs.share(db, pid, TEAM, **net)
    shared = copy.deepcopy(library.content)
    assert (library.rev, shared_docs.link(db, pid)["local_rev"]) == (1, 2)
    plan_docs.edit(db, pid, 2, "summary", 0, "Hosts", "Servers")        # local r3: the Library's r2
    shared_docs.sync(db, pid, **net)
    # A share from before the link table: no rows. The next advance records the pair it leaves behind.
    db.conn.execute("DELETE FROM plan_share_revs")
    plan_docs.edit(db, pid, 3, "summary", 0, "Servers", "Machines")     # local r4: the Library's r3
    shared_docs.sync(db, pid, **net)
    held = shared_docs.link(db, pid)
    assert [shared_docs.library_rev(db, held, n) for n in (1, 2, 3, 4)] == [None, None, 2, 3]

    library.open_draft()
    posted = []
    backend.routes[f"GET {DESIGN}"] = lambda _body, _headers: (
        200, {**library.view(), "features": ["live_restore"]})

    def restore(form, _headers):
        posted.append(form)
        library.rev, library.content = library.rev + 1, copy.deepcopy(shared)
        return 200, {**library.view(), "features": ["live_restore"]}

    backend.routes[f"POST {DESIGN}/restore"] = restore
    shared_docs.sync(db, pid, **net)
    assert (library.rev, plans.get(db, pid)["rev"]) == (3, 4)

    with pytest.raises(ServiceError) as unsent:          # local r1 never reached the Library: nothing is written
        plan_docs.restore(db, pid, 4, 1, **net)
    assert (unsent.value.http_status, unsent.value.code) == (409, "not_in_library")
    assert posted == [] and plans.get(db, pid)["rev"] == 4

    plan_docs.restore(db, pid, 4, 3, **net)              # the previous head, local r3, is the Library's r2
    assert posted == [{"rev": 3, "from_rev": 2}]

    # Sharing it again makes a new Library document that reuses the numbers: the old links don't match it.
    old = shared_docs.link(db, pid)
    assert (shared_docs.library_rev(db, {**old, "local_rev": 0}, 3), old["doc_id"]) == (2, DOC)
    assert shared_docs.release_deleted(db, [DOC]) == [pid]
    assert shared_docs.save_owed(db, **net) == 0
    assert shared_docs.link(db, pid) is None
    library.draft = None
    again = "doc_2"
    for key, route in list(backend.routes.items()):     # the new document answers as the first did
        backend.routes[key.replace(DOC, again)] = route
    backend.routes["POST /analysis-docs"] = lambda form, headers: (
        library.create(form, headers)[0], {"id": again, "version": 1})
    shared_docs.share(db, pid, TEAM, **net)
    assert (library.rev, shared_docs.link(db, pid)["doc_id"], shared_docs.link(db, pid)["local_rev"]) == (1, again, 5)
    library.open_draft()
    shared_docs.sync(db, pid, **net)
    with pytest.raises(ServiceError) as reshared:        # local r3 was the old document's r2, not this one's r2
        plan_docs.restore(db, pid, 5, 3, **net)
    assert (reshared.value.http_status, reshared.value.code) == (409, "not_in_library")
    assert len(posted) == 1

    # On upgrade the current pair of every share is filled in.
    db.conn.execute("DELETE FROM plan_share_revs")
    db.conn.executescript(db_schema.SCHEMA)
    assert [tuple(r) for r in db.conn.execute("SELECT doc_id, local_rev, remote_rev FROM plan_share_revs")] == [
        (again, 5, 1)]


def test_change_requests_stay_in_history_from_the_librarys_durable_events(db, parts, backend):
    pid, library, net = parts
    shared_docs.share(db, pid, TEAM, **net)
    library.permissions["user_1"] = {"can_edit": True, "can_comment": True}
    # The request's thread is resolved and nobody is waiting on changes any more: only the event remains.
    asked = {"rev": 1, "by": "u_kai", "at": 7.0, "thread": 4}
    backend.routes[f"GET {DESIGN}"] = lambda _body, _headers: (200, {**library.view(), "change_requests": [asked]})
    shared_docs.sync(db, pid, **net)
    [row] = [e for e in plan_docs.timeline(db, pid)["events"] if e["kind"] == "changes"]
    assert (row["actor"], row["rev"], row["at"]) == (plan_docs.TEAMMATE + "u_kai", 1, 7.0)
    [read] = [e for e in shared_reader.timeline(DOC, **net)["events"] if e["kind"] == "changes"]
    assert (read["actor"], read["rev"], read["at"]) == ("u_kai", 1, 7.0)


def test_only_a_library_editor_can_restore_someone_elses_plan(db, parts, backend):
    pid, library, net = parts
    shared_docs.share(db, pid, TEAM, **net)
    first = copy.deepcopy(library.content)
    backend.routes[f"GET {DESIGN}/revisions/1"] = lambda _body, _headers: (200, first)
    library.rev = 2
    library.content["sections"][0]["markdown"] = "New version."
    library.permissions["user_1"] = {"can_edit": False, "can_comment": True}

    with pytest.raises(ServiceError) as refused:
        shared_reader.restore(DOC, 2, 1, **net)
    assert refused.value.http_status == 403
    assert library.rev == 2

    library.permissions["user_1"]["can_edit"] = True
    restored = shared_reader.restore(DOC, 2, 1, **net)
    assert restored["rev"] == 3
    assert library.content == first


def test_a_teammate_sees_live_restore_and_restores_into_a_live_draft_through_post_restore(db, parts, backend):
    pid, library, net = parts
    shared_docs.share(db, pid, TEAM, **net)
    first = copy.deepcopy(library.content)
    library.rev = 2
    library.content["sections"][0]["markdown"] = "New version."
    library.open_draft()
    library.permissions["user_1"] = {"can_edit": True, "can_comment": True}
    features = ["live_restore"]
    posted = []
    backend.routes[f"GET {DESIGN}/revisions/1"] = lambda _body, _headers: (200, first)
    backend.routes[f"GET {DESIGN}"] = lambda _body, _headers: (200, {**library.view(), "features": features})

    def restore(form, _headers):
        posted.append(form)
        library.rev, library.content = library.rev + 1, copy.deepcopy(first)
        return 200, {**library.view(), "features": features}

    backend.routes[f"POST {DESIGN}/restore"] = restore
    gate = shared_reader.read(DOC, **net)["gate"]
    assert gate["live"] and gate["live_restore"]
    shared_reader.restore(DOC, 2, 1, **net)
    assert posted == [{"rev": 2, "from_rev": 1}]


@pytest.mark.parametrize("dismiss", [
    pytest.param(False, marks=pytest.mark.variant("a live session must keep editing and syncing after a restore")),
    pytest.param(True, marks=pytest.mark.variant("dismissal after Library acceptance must keep the session closed")),
])
def test_restore_serializes_local_writes_and_records_an_accepted_revision_after_dismissal(
        db, parts, backend, monkeypatch, dismiss):
    pid, library, net = parts
    shared_docs.share(db, pid, TEAM, **net)
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    shared_docs.sync(db, pid, **net)
    previous = [plan_docs.revision(db, pid, rev) for rev in (1, 2)]
    root_id = plans.get(db, pid)["root_id"]
    blocked = []
    path = f"POST {DESIGN}/revisions"

    def revise_and_try_local_write(form, headers):
        result = library.revise(form, headers)
        other = DB(db.path)
        with closing(other.conn):
            for operation in (
                lambda: plan_docs.edit(other, pid, 2, "summary", 0, "Hosts", "Services"),
                lambda: shared_docs.sync(other, pid, **net),
                lambda: plan_docs.restore(other, pid, 2, 1, **net),
            ):
                try:
                    operation()
                except ServiceError as e:
                    blocked.append((e.http_status, e.code))
            if dismiss:
                monkeypatch.setattr(agents, "is_alive", lambda *args: False)
                monkeypatch.setattr(procs, "stop", lambda *args: None)
                agents.close(other, root_id, panes={})
        return result

    backend.routes[path] = revise_and_try_local_write
    restored = plan_docs.restore(db, pid, 2, 1, **net)
    assert (restored["rev"], library.rev) == (3, 3)
    assert blocked == [(409, "restore_in_progress")] * 3

    backend.routes[path] = library.revise
    if dismiss:
        plan = plans.get(db, pid)
        share = shared_docs.link(db, pid)
        assert db.get_agent(root_id).dismissed_at is not None
        assert (plan["state"], plan["decision"], plan["rev"]) == (plans.CLOSED, None, 3)
        assert (share["local_rev"], share["remote_rev"]) == (3, 3)
        assert not plans.to_dto(db, plan)["can_edit"]
        assert [plan_docs.revision(db, pid, rev) for rev in (1, 2, 3)] == [*previous, restored]
        assert plan["sections"] == restored["sections"]
        assert library.content["sections"] == restored["sections"]
        with pytest.raises(ServiceError) as refused:
            plan_docs.restore(db, pid, 3, 2, **net)
        assert refused.value.http_status == 409
        assert library.rev == 3
        return

    edited = plan_docs.edit(db, pid, 3, "summary", 0, "Workers", "Services")
    assert shared_docs.sync(db, pid, **net)["pushed"]
    assert (edited["rev"], library.rev) == (4, 4)
    assert library.content["sections"] == edited["sections"]
    assert [plan_docs.revision(db, pid, rev) for rev in (1, 2, 3)] == [*previous, restored]


def test_restore_blocked_by_a_background_sync_is_not_reported_as_a_restore_in_progress(db, parts):
    pid, _, net = parts
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    with plan_docs.revision_guard(db, pid):       # a background sync pass holds the shared lock
        with pytest.raises(ServiceError) as busy:
            plan_docs.restore(db, pid, 2, 1, **net)
    assert busy.value.http_status == 409
    assert busy.value.code != "restore_in_progress"


@pytest.mark.variant("a second restore must still be told a restore is running, not just that the plan is busy")
def test_restore_blocked_by_another_restore_is_still_a_restore_in_progress(db, parts):
    pid, _, net = parts
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    with plan_docs.revision_guard(db, pid, restoring=True):
        with pytest.raises(ServiceError) as busy:
            plan_docs.restore(db, pid, 2, 1, **net)
    assert busy.value.code == "restore_in_progress"


@pytest.mark.variant("forgetting a session must actually delete its plans' lock files, not just survive a failed delete")
def test_forgetting_a_session_removes_its_plans_lock_files(db, parts, tmp_path):
    pid, _, _ = parts
    with plan_docs.revision_guard(db, pid):
        pass
    path = Path(db.path).resolve()
    lock = path.with_name(f".{path.name}.plan-revisions") / pid
    assert lock.exists()
    visuals.forget_sessions(db, str(tmp_path), [plans.get(db, pid)["root_id"]])
    assert not lock.exists()


def test_a_late_restore_of_a_deleted_plan_leaves_no_lock_file(db, parts, tmp_path):
    pid, _, net = parts
    path = Path(db.path).resolve()
    lock = path.with_name(f".{path.name}.plan-revisions") / pid
    visuals.forget_sessions(db, str(tmp_path), [plans.get(db, pid)["root_id"]])
    with pytest.raises(ServiceError) as gone:
        plan_docs.restore(db, pid, 1, 1, **net)
    assert gone.value.http_status == 404
    assert not lock.exists()


@pytest.mark.variant("lock cleanup failing after the rows are gone must not abort the rest of the deletion")
def test_a_lock_file_that_cannot_be_removed_does_not_stop_the_session_going(db, parts, tmp_path, monkeypatch):
    pid, _, _ = parts
    with plan_docs.revision_guard(db, pid):
        pass
    root_id = plans.get(db, pid)["root_id"]

    def refuse(self, missing_ok=False):
        raise PermissionError("no")

    monkeypatch.setattr(Path, "unlink", refuse)
    visuals.forget_sessions(db, str(tmp_path), [root_id])
    assert db.conn.execute("SELECT 1 FROM plans WHERE id=?", (pid,)).fetchone() is None
