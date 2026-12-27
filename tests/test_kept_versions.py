"""Kept docs retain append-only, checksummed versions after source pruning."""

import json
import threading
import time
from pathlib import Path

import pytest

from brindle import agents, visuals, visual_offers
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
    visuals.keep(db, current["id"], refresh=True)
    assert not old_source.exists()


def test_unkeep_deletes_kept_versions(db, kept_session):
    _, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>one</p>")
    visuals.keep(db, current["id"])
    visuals.publish(db, boss, "Board", "<p>two</p>", visual_id=current["id"])

    visuals.unkeep(db, current["id"])
    assert db.conn.execute("SELECT COUNT(*) FROM kept_visual_versions WHERE visual_id=?", (current["id"],)).fetchone()[0] == 0


def test_matching_pre_version_bookmark_backfills_its_available_archive(db, kept_session):
    _, boss = kept_session
    current = visuals.publish(db, boss, "Board", "<p>still current</p>")
    visuals.keep(db, current["id"])
    db.conn.execute("DELETE FROM kept_visual_versions WHERE visual_id=?", (current["id"],))

    visuals.refresh_stale_kept(db)

    assert [(item["rev"], item["saved"]) for item in visuals.kept_versions(db, current["id"])] == [(1, True)]
    assert visuals.kept_page(db, current["id"], 1).decode() == "<p>still current</p>"


def test_unarchived_revisions_survive_pruning_until_recovery(db, kept_session, monkeypatch):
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
        assert visuals.page_path(ws.repo_root, boss.id, current["id"], 1).is_file()

    visuals.refresh_kept(db, current["id"])
    assert [item["rev"] for item in visuals.kept_versions(db, current["id"])] == [5, 4, 3, 2, 1]
    assert not visuals.page_path(ws.repo_root, boss.id, current["id"], 3).exists()
    assert visuals.page_path(ws.repo_root, boss.id, current["id"], 4).is_file()
    visuals.publish(db, boss, "Board", "<p>revision 6</p>", visual_id=current["id"])
    assert not visuals.page_path(ws.repo_root, boss.id, current["id"], 4).exists()
    assert visuals.kept_page(db, current["id"], 4).decode() == "<p>revision 4</p>"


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


def test_failed_kept_row_commit_restores_the_file(db, kept_session, monkeypatch):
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
    writes = []

    def remove_after_lock():
        started.set()
        visuals.unkeep(other, current["id"])
        finished.set()

    thread = threading.Thread(target=remove_after_lock)
    original_html = path.read_bytes()

    def write_then_check(path_arg, data):
        writes.append(data)
        if data == original_html:
            with pytest.raises(BlockingIOError):
                with visuals.filelock.locked(lock, blocking=False):
                    pass
        real_write(path_arg, data)
        if data != before:
            thread.start()
            assert started.wait()

    monkeypatch.setattr(visuals, "_write_atomic", write_then_check)

    with pytest.raises(Exception):
        visuals.keep(db, current["id"], refresh=True)
    thread.join()
    other.conn.close()

    assert writes == [b"<p>two</p>", before]
    assert finished.is_set()
    assert not path.exists()
    assert db.conn.execute("SELECT 1 FROM kept_visuals WHERE id=?", (current["id"],)).fetchone() is None
