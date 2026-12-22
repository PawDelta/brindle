import sqlite3
from contextlib import closing

import pytest
from typer.testing import CliRunner

from brindle.cli import app
from brindle.config import db_path
from brindle.daemon import lifecycle
from brindle.db import DB


@pytest.mark.variant("opening a DB covers the pragma, but only WAL reuse shows whether it shrinks the log file")
def test_db_reclaims_free_pages_from_the_wal_on_reuse():
    wal = db_path().with_suffix(".db-wal")
    with closing(DB().conn) as conn:
        conn.execute("PRAGMA wal_autocheckpoint=OFF")
        conn.execute("CREATE TABLE reclaim_test (contents BLOB)")
        conn.execute("INSERT INTO reclaim_test VALUES (zeroblob(10485760))")
        bytes_before = wal.stat().st_size
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()

        conn.execute("INSERT INTO reclaim_test VALUES (X'01')")

        assert wal.stat().st_size < bytes_before
        assert [row[0] for row in conn.execute("SELECT length(contents) FROM reclaim_test ORDER BY rowid")] == [
            10485760, 1,
        ]


def test_db_reclaims_free_pages_in_bounded_daemon_sweeps(monkeypatch):
    from brindle import active_ping, cull

    monkeypatch.setattr(active_ping, "sweep_supervisor_prompts", lambda db: None)
    monkeypatch.setattr(cull, "claim", lambda now: False)
    with closing(DB().conn) as conn:
        conn.execute("CREATE TABLE reclaim_test (id INTEGER PRIMARY KEY, contents BLOB)")
        with conn:
            conn.execute("BEGIN")
            conn.executemany("INSERT INTO reclaim_test VALUES (?, zeroblob(4096))", [(i,) for i in range(400)])
        conn.execute("DELETE FROM reclaim_test WHERE id != 0")
        free_before = conn.execute("PRAGMA freelist_count").fetchone()[0]
        pages_before = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        bytes_before = db_path().stat().st_size

        lifecycle._cull_sweep()

        assert 0 < conn.execute("PRAGMA freelist_count").fetchone()[0] < free_before - 1
        assert conn.execute("PRAGMA page_count").fetchone()[0] < pages_before
        assert db_path().stat().st_size < bytes_before
        assert tuple(conn.execute("SELECT id, length(contents) FROM reclaim_test").fetchone()) == (0, 4096)


def test_db_reclaims_free_pages_when_compacting_a_legacy_database():
    path = db_path()
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path, isolation_level=None)) as conn:
        conn.execute("PRAGMA auto_vacuum=NONE")
        conn.execute("CREATE TABLE reclaim_test (id INTEGER PRIMARY KEY, payload BLOB)")
        conn.execute("PRAGMA journal_mode=WAL").fetchone()
    with closing(DB().conn) as conn:
        conn.execute("INSERT INTO kb_events (rowid, id, repo_key, kind, payload, ts) "
                     "VALUES (7, 'keep', 'repo', 'intent', '{}', 1)")
        conn.execute("INSERT INTO reclaim_test VALUES (1, zeroblob(65536))")
        conn.execute("DELETE FROM reclaim_test")
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 0

    result = CliRunner().invoke(app, ["db", "compact"])

    assert result.exit_code == 0, result.output
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("SELECT rowid, id, payload FROM kb_events").fetchall() == [(7, "keep", "{}")]


def test_db_reclaims_free_pages_refuses_an_idle_wal_connection():
    with closing(DB().conn) as conn:
        conn.execute("CREATE TABLE reclaim_test (contents TEXT)")
        conn.execute("INSERT INTO reclaim_test VALUES ('keep')")
        schema_before = conn.execute("PRAGMA schema_version").fetchone()[0]
        assert not conn.in_transaction

        result = CliRunner().invoke(app, ["db", "compact"])

        assert result.exit_code == 1, result.output
        assert "brindle daemon stop" in result.output
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA schema_version").fetchone()[0] == schema_before
        assert tuple(conn.execute("SELECT contents FROM reclaim_test").fetchone()) == ("keep",)
