"""A thread page read before a delete and applied after it (Team chat device cache, rule c784ecbb)."""

from __future__ import annotations

from brindle import chat_cache

ORG = "org_1"
CONV = "c_general"
ME = {"kind": "person", "sub": "usr_me"}


def _message(seq: int, text: str, **extra) -> dict:
    return {"t": "message", "seq": seq, "id": f"{CONV}:{seq}", "at": 100 + seq, "by": ME, "kind": "message",
            "text": text, **extra}


def _reply(seq: int, text: str) -> dict:
    return {"seq": seq, "id": f"{CONV}:1:{seq}", "at": 200 + seq, "by": ME, "kind": "message", "text": text, "root": 1}


def _rows(db, thread: int) -> dict[int, dict]:
    return {r["seq"]: r for r in db.conn.execute(
        "SELECT seq, message, deleted FROM chat_messages WHERE org=? AND conv=? AND thread=?", (ORG, CONV, thread))}


def _found(db, word: str) -> list:
    return chat_cache.search(db, ORG, word)


def test_thread_tombstones_a_page_read_before_a_delete_does_not_restore_it(db):
    chat_cache.apply_events(db, ORG, CONV, [_message(1, "launchcode root")], head=1)
    stale = {"root": _message(1, "launchcode root"), "replies": [_reply(1, "launchcode cached"),
                                                                 _reply(2, "launchcode uncached")]}
    chat_cache.apply_thread(db, ORG, CONV, 1, {"replies": [_reply(1, "launchcode cached")]})
    # The page above was requested; before it lands the root, a cached reply and a never cached reply
    # are deleted.
    chat_cache.apply_events(db, ORG, CONV, [
        {"t": "delete", "seq": 2, "at": 300, "target": 1},
        {"t": "delete", "seq": 3, "at": 301, "target": 1, "root": 1},
        {"t": "delete", "seq": 4, "at": 302, "target": 2, "root": 1}], head=4)
    assert _found(db, "launchcode") == []

    new = chat_cache.apply_thread(db, ORG, CONV, 1, stale)

    assert _rows(db, 0)[1]["deleted"] == 1 and _rows(db, 0)[1]["message"] == ""
    assert {s: (r["deleted"], r["message"]) for s, r in _rows(db, 1).items()} == {1: (1, ""), 2: (1, "")}
    assert _found(db, "launchcode") == []
    assert new == 1             # the uncached reply is kept as a deleted row, not as text


def test_thread_tombstones_a_page_for_a_root_below_the_floor_adds_nothing(db):
    chat_cache.apply_events(db, ORG, CONV, [_message(1, "oldword root")], head=1)
    chat_cache.apply_events(db, ORG, CONV, [], head=5, floor=3)       # the log was cut above the root

    assert chat_cache.apply_thread(db, ORG, CONV, 1, {"root": _message(1, "oldword root"),
                                                      "replies": [_reply(1, "oldword reply")]}) == 0

    assert _rows(db, 1) == {} and _rows(db, 0) == {}
    assert _found(db, "oldword") == []
