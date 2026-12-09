from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event, current_thread

from brindle import db, filelock


def test_concurrent_open_migrates_old_agent_columns(tmp_path, monkeypatch):
    path = str(tmp_path / "brindle.db")
    with closing(db.DB(path).conn) as conn:
        conn.execute("ALTER TABLE agents DROP COLUMN plan_first")

    first_ready = Event()
    let_first_alter = Event()
    second_opener = current_thread()
    execute = db._Connection.execute
    acquire = filelock.acquire

    def hold_first_alter(conn, sql, *args):
        if current_thread() is not second_opener and sql.startswith("ALTER TABLE agents ADD COLUMN plan_first "):
            first_ready.set()
            let_first_alter.wait()
        return execute(conn, sql, *args)

    def observe_contention(fd, *, shared=False, blocking=True):
        if current_thread() is second_opener:
            try:
                return acquire(fd, shared=shared, blocking=False)
            except BlockingIOError:
                let_first_alter.set()
        return acquire(fd, shared=shared, blocking=blocking)

    def open_db():
        with closing(db.DB(path).conn) as conn:
            conn.execute("SELECT plan_first FROM agents").fetchall()

    monkeypatch.setattr(db._Connection, "execute", hold_first_alter)
    monkeypatch.setattr(filelock, "acquire", observe_contention)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(open_db)
        first.add_done_callback(lambda _: first_ready.set())
        first_ready.wait()
        # Release the first opener when the second encounters the migration lock
        # or, on base, after the second has committed its own ALTER.
        try:
            open_db()
        finally:
            let_first_alter.set()
        first.result()
