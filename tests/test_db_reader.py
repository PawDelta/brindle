"""DB.reader: one long-lived read-only connection per thread and file, so the
daemon's reads stop opening (and SQLite stops parsing the schema for) a new
connection per request."""

import sqlite3
import threading

import pytest

from brindle.db import DB


def _cached(reader: DB, path: str) -> int:
    return reader.conn.execute("SELECT COUNT(*) FROM usage_cache WHERE path=?", (path,)).fetchone()[0]


def test_a_thread_gets_its_one_connection_back(db):
    first = DB.reader()
    second = DB.reader()
    assert second.conn is first.conn    # no new connection: the schema isn't parsed again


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


def test_a_write_through_a_plain_db_shows_in_the_next_read(db):
    reader = DB.reader()
    assert _cached(reader, "t.jsonl") == 0
    try:
        writer = reader.writer
        assert writer.conn is not reader.conn       # a plain DB(), never the reader's connection
        writer.set_usage_cache("t.jsonl", 1, 1, 1, 0, 0, None, None)
    finally:
        reader.done()
    assert _cached(DB.reader(), "t.jsonl") == 1
