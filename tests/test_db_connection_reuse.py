"""DB() takes a connection its thread closed earlier instead of opening a new
one (and having SQLite parse the whole schema again) for every request."""

import os
import sqlite3
import threading

import pytest

from brindle.db import DB


@pytest.fixture
def path(tmp_path):
    """A database file DB() has already set up, with a table t: what a running
    daemon opens (the setup itself writes, and a connection that wrote isn't reused)."""
    p = str(tmp_path / "brindle.db")
    db = DB(p)
    db.conn.execute("CREATE TABLE t (x)")
    db.conn.close()
    DB(p).conn.close()  # set up again after that schema change
    return p


@pytest.fixture
def connects(monkeypatch, path):
    """The database files sqlite3.connect opens from here on (coverage.py opens its own too)."""
    opened = []
    connect = sqlite3.connect

    def counting(database, *args, **kwargs):
        opened.append(str(database))
        return connect(database, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting)
    return opened


def handle(db):
    """The SQLite connection a DB holds now (its lease never hands it out)."""
    return db.conn._conn


COUNTERS = "SELECT total_changes(), changes(), last_insert_rowid()"


def fresh_counters():
    conn = sqlite3.connect(":memory:")
    try:
        return conn.execute(COUNTERS).fetchone()
    finally:
        conn.close()


def test_repeated_dbs_on_one_thread_open_one_connection(path, connects):
    for _ in range(5):
        db = DB(path)
        assert db.conn.execute("SELECT count(*) FROM workspaces").fetchone()[0] == 0
        db.conn.close()
    assert connects.count(path) <= 1


def test_a_closed_db_stays_closed_once_its_connection_is_reused(path, connects):
    old = DB(path)
    held = handle(old)
    reading = old.conn.execute("SELECT name FROM sqlite_master")
    reading.fetchone()      # a read left unfinished
    escaped, commit, close = reading.connection, old.conn.commit, old.conn.close
    old.conn.close()
    new = DB(path)
    assert handle(new) is held      # the same connection, now the new DB's
    for stale in (lambda: old.conn.execute("SELECT 1"), reading.fetchall,
                  lambda: escaped.execute("SELECT 1"), commit):
        with pytest.raises(sqlite3.ProgrammingError):
            stale()
    close()                 # closing the old DB again leaves the new one alone
    escaped.close()
    other = sqlite3.connect(path)
    other.execute("CREATE TABLE written_meanwhile (x)")
    other.commit()
    other.close()
    # The old read pinned no snapshot: the new DB sees what was written since.
    assert new.conn.execute("SELECT 1 FROM sqlite_master WHERE name='written_meanwhile'").fetchall()
    new.conn.close()


def test_a_reused_connection_starts_from_new_connection_settings(path):
    fresh = DB(path)
    held = handle(fresh)
    wait = fresh.conn.execute("PRAGMA busy_timeout").fetchone()[0]
    fresh.conn.isolation_level = "DEFERRED"     # implicit transactions around writes
    lowered = wait // 2
    fresh.conn.execute(f"PRAGMA busy_timeout={lowered}")
    fresh.conn.close()
    reused = DB(path)
    assert handle(reused) is held
    reused.conn.execute("INSERT INTO t VALUES (1)")
    assert not reused.conn.in_transaction       # autocommit, as on a new connection
    assert reused.conn.execute("PRAGMA busy_timeout").fetchone()[0] == wait
    reused.conn.close()


@pytest.mark.parametrize("change, works", [
    pytest.param(lambda conn: conn.execute("PRAGMA query_only=ON"),
                 lambda conn: conn.execute("INSERT INTO t VALUES (1)"), id="pragma"),
    pytest.param(lambda conn: setattr(conn, "text_factory", bytes),
                 lambda conn: isinstance(conn.execute("SELECT 'x'").fetchone()[0], str), id="setting"),
    pytest.param(lambda conn: conn.create_function("only_here", 0, lambda: 1),
                 lambda conn: pytest.raises(sqlite3.OperationalError, conn.execute, "SELECT only_here()"),
                 id="raw-method"),
    pytest.param(lambda conn: conn.execute("INSERT INTO t (rowid, x) VALUES (42, 1)"),
                 lambda conn: tuple(conn.execute(COUNTERS).fetchone()) == fresh_counters(), id="write-counters"),
    pytest.param(lambda conn: pytest.raises(sqlite3.IntegrityError, conn.execute,
                                            "INSERT INTO t (rowid, x) VALUES (42, 1), (42, 2)"),
                 lambda conn: tuple(conn.execute(COUNTERS).fetchone()) == fresh_counters(), id="aborted-write",
                 marks=pytest.mark.variant("a write that rolls back leaves last_insert_rowid() set "
                                           "while total_changes stays 0")),
])
def test_a_connection_whose_own_state_changed_is_not_reused(path, change, works):
    db = DB(path)
    changed = handle(db)
    change(db.conn)
    db.conn.close()
    after = DB(path)
    assert handle(after) is not changed
    assert works(after.conn)
    after.conn.close()


@pytest.mark.variant("live DBs on one thread must not alias one connection, and one thread's idle "
                     "connection must not go to another thread")
def test_live_dbs_never_share_a_connection(path):
    first, second = DB(path), DB(path)
    assert handle(first) is not handle(second)
    parked = DB(path)
    idle = handle(parked)
    parked.conn.close()     # idle on this thread while the other thread opens one
    other = {}
    thread = threading.Thread(target=lambda: other.setdefault("conn", handle(DB(path))))
    thread.start()
    thread.join()
    assert other["conn"] is not idle
    assert other["conn"] is not handle(first) and other["conn"] is not handle(second)
    assert handle(DB(path)) is idle     # still this thread's to reuse


def test_reuse_follows_the_file_on_disk(path, tmp_path):
    db = DB(path)
    idle = handle(db)
    db.conn.close()
    again = DB(path)
    assert handle(again) is idle    # parked, and reusable: what the cases below must not hand out
    again.conn.close()
    other = str(tmp_path / "other.db")
    DB(other).conn.close()      # another BRINDLE_HOME, set up: a file there to be matched against
    elsewhere = DB(other)
    assert handle(elsewhere) is not idle
    assert not elsewhere.conn.execute("SELECT 1 FROM sqlite_master WHERE name='t'").fetchall()
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(f"{path}{suffix}"):
            os.remove(f"{path}{suffix}")
    replacement = sqlite3.connect(path)     # a new file at the same path
    replacement.execute("CREATE TABLE replaced (x)")
    replacement.close()
    fresh = DB(path)    # not the idle connection to the old file
    assert handle(fresh) is not idle
    assert not fresh.conn.execute("SELECT 1 FROM sqlite_master WHERE name='t'").fetchall()
    fresh.conn.close()
    elsewhere.conn.close()
