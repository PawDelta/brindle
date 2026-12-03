"""DB.reader: one long-lived read-only connection per thread and file, so the
daemon's reads stop opening (and SQLite stops parsing the schema for) a new
connection per request."""

import os
import sqlite3
import threading

import pytest

from brindle import db as db_module
from brindle.db import DB


def _cached(reader: DB, path: str) -> int:
    return reader.conn.execute("SELECT COUNT(*) FROM usage_cache WHERE path=?", (path,)).fetchone()[0]


@pytest.mark.variant("a second thread must get a connection of its own, never the first thread's")
def test_two_threads_get_different_connections(db):
    mine = DB.reader().conn
    theirs = []
    thread = threading.Thread(target=lambda: theirs.append(DB.reader().conn))
    thread.start()
    thread.join()
    assert theirs[0] is not mine


@pytest.mark.variant("SQLite itself must refuse a write on the reader's connection")
def test_a_write_through_the_reader_is_refused(db):
    reader = DB.reader()
    with pytest.raises(sqlite3.OperationalError):
        reader.conn.execute("INSERT INTO usage_cache (path, size, input_tokens, output_tokens, updated_at) "
                            "VALUES ('t.jsonl', 1, 1, 1, 0)")
    assert _cached(db, "t.jsonl") == 0


@pytest.mark.variant("request cleanup must preserve the same reader connection and its visibility of committed writes")
def test_a_write_through_a_plain_db_shows_in_the_next_read(db):
    reader = DB.reader()
    assert _cached(reader, "t.jsonl") == 0
    try:
        writer = reader.writer
        assert writer.conn is not reader.conn       # a plain DB(), never the reader's connection
        writer.set_usage_cache("t.jsonl", 1, 1, 1, 0, 0, None, None)
    finally:
        reader.done()
    next_reader = DB.reader()
    assert next_reader.conn is reader.conn
    assert _cached(next_reader, "t.jsonl") == 1


@pytest.mark.parametrize("there", [
    pytest.param(True, id="existing", marks=pytest.mark.variant(
        "opening an existing database must discard the connection when its inode changes mid-open")),
    pytest.param(False, id="made-by-the-open", marks=pytest.mark.variant(
        "opening a missing database must recheck even if the file created by SQLite is immediately replaced")),
])
def test_a_file_replaced_while_the_reader_opens_is_read_not_the_old_one(brindle_home, monkeypatch, there):
    path, replacement = brindle_home / "r.db", brindle_home / "replacement.db"
    if there:
        DB(str(path)).conn.close()
    other = DB(str(replacement))
    other.set_usage_cache("t.jsonl", 1, 1, 1, 0, 0, None, None)
    other.conn.close()
    connect, file_id, opened = sqlite3.connect, db_module._file_id, []

    def connecting(*args, **kwargs):
        opened.append(args[0])
        return connect(*args, **kwargs)

    def identity(p):
        if opened and replacement.exists():     # the file is replaced once the reader's open has begun
            os.replace(replacement, path)
        return file_id(p)

    monkeypatch.setattr(sqlite3, "connect", connecting)
    monkeypatch.setattr(db_module, "_file_id", identity)
    assert _cached(DB.reader(str(path)), "t.jsonl") == 1    # the file there now, not the one it replaced


def test_a_reader_refuses_a_database_with_no_file():
    with pytest.raises(ValueError):
        DB.reader("")       # a temporary database: no file, so never an identity to check


def test_usable_refreshes_run_on_one_thread_with_one_reader(db, monkeypatch, daemon_read_caches_fresh):
    from brindle.daemon import routes_read

    seen, finished, both = [], [], threading.Event()
    run = routes_read._run_usable_refresh

    def probe(db_, repo):
        seen.append((threading.get_ident(), db_.conn))
        return {"usable": [], "default": None}

    def refresh(repo):
        try:
            run(repo)
        finally:        # the whole refresh, its cache update and in-flight flag included, is over
            finished.append(repo)
            if len(finished) == 2:
                both.set()

    monkeypatch.setattr(routes_read, "_usable_answer", probe)
    monkeypatch.setattr(routes_read, "_run_usable_refresh", refresh)
    # The daemon's own dispatch, not the tests' run-it-now stand-in.
    monkeypatch.setattr(routes_read, "_start_usable_refresh", daemon_read_caches_fresh)
    routes_read._refresh_usable("/one")
    routes_read._refresh_usable("/two")
    assert both.wait(10)
    assert seen[0][0] == seen[1][0] and seen[0][1] is seen[1][1]
