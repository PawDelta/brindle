"""DB.reader: read-only connections that overlapping reads share, so the
daemon's bursts of reads stop opening (and SQLite stops parsing the schema for)
a new connection per request, closed once no read is in flight."""

import os
import sqlite3
import sys
import threading
import weakref

import pytest

from brindle import db as db_module
from brindle.db import DB


def _cached(reader: DB, path: str) -> int:
    return reader.conn.execute("SELECT COUNT(*) FROM usage_cache WHERE path=?", (path,)).fetchone()[0]


def _open(conns: list) -> int:
    """How many of the weakly held connections ``conns`` are still open."""
    alive = 0
    for ref in conns:
        conn = ref()
        try:
            alive += conn is not None and conn.total_changes >= 0
        except sqlite3.ProgrammingError:    # closed
            pass
    return alive


def test_readers_stay_within_the_read_lane_whatever_threads_read(db, monkeypatch):
    from brindle.daemon.routes_read import LocalReadLane

    bound = LocalReadLane().workers.total_tokens
    opened, live, open_reader = [], [], DB._open_reader.__func__
    pool = db_module._readers
    # Wakes on a taker starting to wait for a slot, and on every open.
    progress = getattr(pool, "changed", None) or threading.Condition()

    def tracked(cls, p):
        held = open_reader(cls, p)
        opened.append(weakref.ref(held[1]))
        live.append(_open(opened))      # how many are open the moment this one is
        with progress:
            progress.notify_all()
        return held

    monkeypatch.setattr(DB, "_open_reader", classmethod(tracked))
    threads, errors = 3 * bound, []
    all_back, release = threading.Barrier(threads + 1), threading.Event()

    def read():
        try:
            reader = DB.reader()    # every slot is lent: waits for one to come back
            try:
                _cached(reader, "t.jsonl")
            finally:
                reader.done()
        except BaseException as e:  # noqa: BLE001 - reported below
            errors.append(e)
        try:
            all_back.wait(30)
        except threading.BrokenBarrierError:    # the test already failed
            return
        release.wait()      # the thread lives on, idle, as a pool's worker thread does

    lent = [DB.reader() for _ in range(bound)]  # every slot the lane has
    workers = [threading.Thread(target=read) for _ in range(threads)]
    for t in workers:
        t.start()
    try:
        with progress:      # every thread has asked: each is waiting, or one opened past the slots
            assert progress.wait_for(lambda: getattr(pool, "waiting", 0) == threads or len(opened) > bound, 30)
        assert len(opened) <= bound     # all asked while every slot was lent, and none opened another
        for reader in lent:
            reader.done()
        all_back.wait(30)       # every waiting thread got a reader in turn
        assert not errors, errors
        assert max(live) <= bound
        assert _open(opened) == 0       # no read in flight: none held open, though every thread lives on
    finally:
        all_back.abort()        # no-op once passed; frees the threads if an assertion failed first
        release.set()
        for reader in lent:
            reader.done()       # a second done() does nothing
        for t in workers:
            t.join()


@pytest.mark.variant("a reader dropped without done() must not keep its slot, or every read would wait for good")
def test_a_reader_dropped_without_done_gives_its_slot_back(db):
    lent = [DB.reader() for _ in range(db_module.READERS)]
    lent.pop()      # dropped, never done()
    got = []
    asker = threading.Thread(target=lambda: got.append(DB.reader()), daemon=True)
    asker.start()
    asker.join(10)
    assert got, "the dropped reader's slot never came back"
    for reader in lent + got:
        reader.done()


@pytest.mark.variant("a second thread must get a connection of its own, never the first thread's")
def test_two_threads_get_different_connections(db):
    mine = DB.reader()
    theirs = []
    thread = threading.Thread(target=lambda: theirs.append(DB.reader()))
    thread.start()
    thread.join()
    assert theirs[0].conn is not mine.conn
    theirs[0].done()
    mine.done()


@pytest.mark.variant("SQLite itself must refuse a write on the reader's connection")
def test_a_write_through_the_reader_is_refused(db):
    reader = DB.reader()
    with pytest.raises(sqlite3.OperationalError):
        reader.conn.execute("INSERT INTO usage_cache (path, size, input_tokens, output_tokens, updated_at) "
                            "VALUES ('t.jsonl', 1, 1, 1, 0)")
    reader.done()
    assert _cached(db, "t.jsonl") == 0


@pytest.mark.variant("request cleanup must preserve the same reader connection and its visibility of committed writes")
def test_a_write_through_a_plain_db_shows_in_the_next_read(db):
    in_flight = DB.reader()     # another read still running, so the connection is kept for the next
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
    next_reader.done()
    in_flight.done()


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
    connect, file_id, opened, refused = sqlite3.connect, db_module._file_id, [], []

    def connecting(*args, **kwargs):
        opened.append(args[0])
        return connect(*args, **kwargs)

    def identity(p):
        if opened and replacement.exists() and not refused:     # replaced once the reader's open has begun
            try:
                os.replace(replacement, path)
            except PermissionError:
                if sys.platform != "win32":
                    raise
                refused.append(p)
        return file_id(p)

    monkeypatch.setattr(sqlite3, "connect", connecting)
    monkeypatch.setattr(db_module, "_file_id", identity)
    reader = DB.reader(str(path))
    # Windows: SQLite opens the file without FILE_SHARE_DELETE, so no one can swap it under an open
    # connection: the mid-open swap POSIX allows is refused there, and the old file stays to be read.
    # Where the open made the file (not there), the swap lands after that connection is closed: allowed.
    assert bool(refused) == (there and sys.platform == "win32")
    assert _cached(reader, "t.jsonl") == (0 if refused else 1)    # the file there now, not one it replaced
    reader.done()


def test_a_reader_refuses_a_database_with_no_file():
    with pytest.raises(ValueError):
        DB.reader("")       # a temporary database: no file, so never an identity to check


def test_usable_refreshes_run_on_one_thread(db, monkeypatch, daemon_read_caches_fresh):
    from brindle.daemon import routes_read

    seen, finished, both = [], [], threading.Event()
    run = routes_read._run_usable_refresh

    def probe(db_, repo):
        seen.append(threading.get_ident())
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
    assert seen[0] == seen[1]
