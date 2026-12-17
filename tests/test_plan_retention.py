from dataclasses import replace

from brindle import plan_docs, plans, visual_offers, visuals
from test_plans import session  # noqa: F401 - fixture


def test_workspace_deletion_keeps_written_plans(db, session, tmp_path):
    boss, _ = session
    with db.tx() as c:
        visual_offers._grant(c, boss.id)
    other = visuals.publish(db, boss, "Diagram", "<p>diagram</p>")
    page = visuals.page_path(str(tmp_path), boss.id, other["id"], other["rev"])
    assert page.is_file()
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "## Plan\n\nOriginal.")["id"]
    plans.propose(db, boss, "## Plan\n\nRevised.", plan_id=pid)
    thread = plan_docs.comment(db, pid, 2, {"kind": "section", "section": "s1"}, "Why?")
    history = [plan_docs.revision(db, pid, rev) for rev in (1, 2)]
    second = replace(boss, id="second", tmux_window="%2")
    db.add_agent(second)
    visual_offers.person_spoke(db, second, "Make a planning doc.")
    assert plans.begin(db, second.id)

    # A sync sweep must never see an unfinished written plan without its root.
    db.conn.execute("""
        CREATE TEMP TRIGGER check_plan_closure BEFORE DELETE ON agents
        WHEN EXISTS (SELECT 1 FROM plans WHERE root_id=OLD.id AND rev>0 AND state IN ('open','redirected'))
        BEGIN SELECT RAISE(ABORT, 'plan still open at root deletion'); END
    """)
    db.delete_workspace(boss.workspace_id)

    assert db.get_agent(boss.id) is None
    assert [tuple(r) for r in db.conn.execute("SELECT id, state FROM plans")] == [(pid, plans.CLOSED)]
    assert [r["id"] for r in db.conn.execute("SELECT id FROM visuals")] == [pid]
    assert plans.get(db, pid)["visual"]["root_id"] == boss.id
    assert visuals.page(db, pid, "2").is_file()
    assert [plan_docs.revision(db, pid, rev) for rev in (1, 2)] == history
    assert db.conn.execute("SELECT id FROM plan_threads WHERE plan_id=?", (pid,)).fetchone()[0] == thread
    assert not page.exists()
