"""DB() takes a connection its thread closed earlier instead of opening a new
one (and having SQLite parse the whole schema again) for every request."""

import os
import sqlite3
import threading

import pytest

from brindle.db import DB


@pytest.fixture
def connects(monkeypatch):
    """The database files sqlite3.connect opens, in order (coverage.py opens its own too)."""
    opened = []
    connect = sqlite3.connect

    def counting(database, *args, **kwargs):
        opened.append(str(database))
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting)
    return opened


def test_repeated_dbs_on_one_thread_open_one_connection(tmp_path, connects):
    path = str(tmp_path / "brindle.db")
    for _ in range(5):
        db = DB(path)
        assert db.conn.execute("SELECT count(*) FROM workspaces").fetchone()[0] == 0
        db.conn.close()
    assert connects.count(path) == 1
    with pytest.raises(sqlite3.ProgrammingError):   # closed still means closed to its old holder
        db.conn.execute("SELECT 1")


@pytest.mark.variant("a per-thread singleton connection would hand one connection to two live DBs or two threads")
def test_live_dbs_never_share_a_connection(tmp_path):
    path = str(tmp_path / "brindle.db")
    DB(path).conn.close()
    first, second = DB(path), DB(path)
    assert first.conn is not second.conn
    other = {}
    thread = threading.Thread(target=lambda: other.setdefault("conn", DB(path).conn))
    thread.start()
    thread.join()
    assert other["conn"] is not first.conn and other["conn"] is not second.conn


def test_reuse_follows_the_file_on_disk(tmp_path):
    path = tmp_path / "brindle.db"
    db = DB(str(path))
    db.conn.execute("CREATE TABLE marker (x)")
    db.conn.close()
    elsewhere = DB(str(tmp_path / "other.db"))     # another BRINDLE_HOME: its own file
    assert not elsewhere.conn.execute("SELECT 1 FROM sqlite_master WHERE name='marker'").fetchall()
    elsewhere.conn.close()
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(f"{path}{suffix}"):
            os.remove(f"{path}{suffix}")
    fresh = DB(str(path))   # the same path, a new file: not the closed connection to the old one
    assert not fresh.conn.execute("SELECT 1 FROM sqlite_master WHERE name='marker'").fetchall()
    fresh.conn.close()
