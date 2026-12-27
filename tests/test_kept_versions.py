"""Kept docs retain append-only, checksummed versions after source pruning."""

import json
import time

import pytest

from brindle import agents, visuals, visual_offers
from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace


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


def test_kept_visual_versions_outlive_pruning_and_session(db, kept_session, monkeypatch):
    ws, boss = kept_session
    monkeypatch.setattr(visuals, "KEEP_REVISIONS", 5)
    current = visuals.publish(db, boss, "Board", "<p>revision 1</p>")
    visuals.keep(db, current["id"])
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


def test_small_kept_edit_stores_only_its_change(db, kept_session):
    _, boss = kept_session
    original = "<p>" + ("unchanged paragraph\n" * 1000) + "old</p>"
    current = visuals.publish(db, boss, "Large", original)
    visuals.keep(db, current["id"])
    revised = original[:-6] + "new</p>"
    visuals.publish(db, boss, "Large", revised, visual_id=current["id"])

    payloads = db.conn.execute("SELECT payload FROM kept_visual_versions WHERE visual_id=? ORDER BY rev",
                               (current["id"],)).fetchall()
    assert len(payloads[0]["payload"]) == len(original)
    assert len(payloads[1]["payload"]) < 100
    assert visuals.kept_page(db, current["id"], 2).decode() == revised


def test_unkeep_deletes_kept_versions(db, kept_session):
    _, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.keep(db, current["id"])
    visuals.publish(db, boss, "Board", "<p>two</p>", visual_id=current["id"])

    visuals.unkeep(db, current["id"])
    assert db.conn.execute("SELECT COUNT(*) FROM kept_visual_versions WHERE visual_id=?", (current["id"],)).fetchone()[0] == 0


def test_stale_kept_refresh_repairs_missing_file_and_metadata(db, kept_session):
    _, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.keep(db, current["id"])
    path = visuals.kept_page(db, current["id"])
    path.unlink()
    db.conn.execute("UPDATE visuals SET title='Renamed', answer=? WHERE id=?",
                    ('{"option":"A","note":"updated"}', current["id"]))

    visuals.refresh_stale_kept(db)

    assert path.read_text(encoding="utf-8") == "<p>one</p>"
    kept = visuals.get_kept(db, current["id"])
    assert kept["title"] == "Renamed" and json.loads(kept["answer"]) == {"option": "A", "note": "updated"}
    assert [item["rev"] for item in visuals.kept_versions(db, current["id"])] == [1]


def test_secret_revision_is_listed_without_replacing_saved_page(db, kept_session):
    ws, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>safe</p>")
    visuals.keep(db, current["id"])
    secret_page = "<p>api_key = Zq8vR2mK7pX4tL9wB3nY6cH1</p>"
    visuals.page_path(ws.repo_root, boss.id, current["id"], 2).write_text(secret_page, encoding="utf-8")
    db.conn.execute("UPDATE visuals SET rev=2 WHERE id=?", (current["id"],))
    visuals.refresh_stale_kept(db)

    listed = visuals.kept_versions(db, current["id"])
    assert [(item["rev"], item["saved"]) for item in listed] == [(2, False), (1, True)]
    assert visuals.kept_page(db, current["id"]).read_text(encoding="utf-8") == "<p>safe</p>"
    with pytest.raises(Exception):
        visuals.kept_page(db, current["id"], 2)


def test_version_routes_return_exact_revisions_after_session_removal(db, kept_session, client):
    ws, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.keep(db, current["id"])
    visuals.publish(db, boss, "Board", "<p>two</p>", visual_id=current["id"])
    db.delete_workspace(ws.id)

    versions = client.get(f"/v1/kept-visuals/{current['id']}/versions")
    assert versions.status_code == 200
    items = versions.json()["versions"]
    assert [item["rev"] for item in items] == [2, 1]
    assert all(set(item) == {"rev", "at", "by", "saved"} and isinstance(item["at"], (int, float))
               and item["saved"] is True for item in items)
    assert client.get(f"/v1/kept-visuals/{current['id']}/html?rev=1").text == "<p>one</p>"
    assert client.get(f"/v1/kept-visuals/{current['id']}/html?rev=2").text == "<p>two</p>"


def test_failed_kept_row_commit_restores_the_file(db, kept_session, monkeypatch):
    _, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.keep(db, current["id"])
    db.conn.execute("UPDATE visuals SET title='Changed' WHERE id=?", (current["id"],))
    before = visuals.kept_page(db, current["id"]).read_bytes()
    db.conn.execute("CREATE TRIGGER fail_kept_version BEFORE UPDATE ON kept_visuals"
                    " BEGIN SELECT RAISE(ABORT, 'test write failure'); END")

    with pytest.raises(Exception):
        visuals.keep(db, current["id"], refresh=True)

    assert visuals.kept_page(db, current["id"]).read_bytes() == before
    assert visuals.get_kept(db, current["id"])["rev"] == 1
    assert [item["rev"] for item in visuals.kept_versions(db, current["id"])] == [1]
