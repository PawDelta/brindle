import json
import os

import pytest

from brindle.db import Agent, DB
from brindle.web import chat


def _line(text):
    return json.dumps({"type": "assistant", "message": {"content": text}}) + "\n"


def _agent(path):
    return Agent("boss", "ws", "dev", "claude", None, "interactive", "idle",
                 "@1", None, 0, session_ref="current", transcript_path=str(path))


def test_poll_parses_only_new_complete_lines_including_with_history(tmp_path, monkeypatch):
    current = tmp_path / "current.jsonl"
    old = tmp_path / "old.jsonl"
    current.write_text(_line("one") + _line("two"))
    old.write_text(_line("earlier"))
    agent = _agent(current)
    db = DB(":memory:")
    db.set_mark(agent.id, "restart-history", json.dumps([
        {"session_ref": "old", "provider": "claude", "transcript_path": str(old)},
    ]))
    first = chat.transcript(agent, db=db)
    assert [m["role"] for m in first["messages"]] == ["assistant", "restart", "assistant", "assistant"]

    loads = json.loads
    parsed = []

    def track(raw, *args, **kwargs):
        value = loads(raw, *args, **kwargs)
        if isinstance(value, dict) and "message" in value:
            parsed.append(value["message"]["content"])
        return value

    monkeypatch.setattr(chat.json, "loads", track)
    line = _line("three")
    with current.open("a") as f:
        f.write(line[:-1])
    unchanged = chat.transcript(agent, first["cursor"], db=db)
    assert unchanged == {"messages": [], "cursor": first["cursor"], "reset": False}
    assert parsed == []
    with current.open("a") as f:
        f.write("\n")
    appended = chat.transcript(agent, first["cursor"], db=db)
    assert appended["messages"] == [{"role": "assistant", "text": "three"}]
    assert parsed == ["three"]


@pytest.mark.parametrize("change", [
    pytest.param("rewrite", marks=pytest.mark.variant("a rewrite can preserve both the inode and the byte count")),
    pytest.param("replace", marks=pytest.mark.variant("a new inode can replace the path")),
    pytest.param("truncate", marks=pytest.mark.variant("a file can shrink on the same inode")),
    pytest.param("grow", marks=pytest.mark.variant("a rewrite can add bytes and change the old prefix")),
])
def test_changed_file_rebuilds_cursor_and_projection(tmp_path, change):
    path = tmp_path / "current.jsonl"
    path.write_text(_line("one") + _line("two"))
    agent = _agent(path)
    first = chat.transcript(agent)
    new_text = _line("new") + _line("end")
    if change == "replace":
        other = tmp_path / "replacement.jsonl"
        other.write_text(new_text)
        other.replace(path)
    elif change == "rewrite":
        previous = path.stat()
        path.write_text(new_text)
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns + 2_000_000_000))
    elif change == "grow":
        path.write_text(new_text + _line("extra"))
    else:
        path.write_text(_line("new"))
    result = chat.transcript(agent, first["cursor"])
    assert result["reset"]
    expected = ["new"]
    if change != "truncate":
        expected.append("end")
    if change == "grow":
        expected.append("extra")
    assert [m["text"] for m in result["messages"]] == expected


@pytest.mark.variant("only a full comparison of the old bytes sees a rewrite away from both ends of the file")
def test_poll_after_interior_rewrite_and_append_recounts_records(tmp_path):
    path = tmp_path / "current.jsonl"
    padding = _line("x" * 8192)
    before = padding * 2
    split = _line("new") + _line("shifted")
    old = _line("o" * (len(split) - len(_line(""))))
    path.write_bytes((before + old + padding * 3).encode())
    agent = _agent(path)
    first = chat.transcript(agent)
    with path.open("r+b") as f:
        f.seek(len(before))
        f.write(split.encode())
        f.seek(0, os.SEEK_END)
        f.write(_line("extra").encode())
    polled = chat.transcript(agent, first["cursor"])
    assert polled["cursor"].endswith(":8")
    assert [m["text"] for m in polled["messages"]] == ["x" * 8192, "extra"]
    assert [m["text"] for m in chat.transcript(agent)["messages"]][2:4] == ["new", "shifted"]


def test_split_crlf_does_not_advance_cursor_twice(tmp_path, monkeypatch):
    path = tmp_path / "current.jsonl"
    path.write_bytes(_line("one").rstrip("\n").encode() + b"\r")
    agent = _agent(path)
    first = chat.transcript(agent)
    with path.open("ab") as f:
        f.write(b"\n" + _line("two").encode())
    result = chat.transcript(agent, first["cursor"])
    assert result["cursor"].endswith(":2")
    assert result["messages"] == [{"role": "assistant", "text": "two"}]
    parsed = []
    loads = json.loads
    monkeypatch.setattr(chat.json, "loads", lambda raw: parsed.append(raw) or loads(raw))
    with path.open("ab") as f:
        f.write(_line("three").encode())
    chat.transcript(agent, result["cursor"])
    assert parsed == [_line("three")]


def test_history_beyond_body_cache_still_parses_only_the_append(tmp_path, monkeypatch):
    current = tmp_path / "current.jsonl"
    agent = _agent(current)
    current.write_text(_line("c" * 12_000) * 250)
    history = []
    for i in range(25):
        path = tmp_path / f"old-{i}.jsonl"
        path.write_text(_line("x" * 12_000) * 250 if i == 0 else _line(f"old {i}"))
        history.append({"session_ref": str(i), "provider": "claude", "transcript_path": str(path)})
    db = DB(":memory:")
    db.set_mark(agent.id, "restart-history", json.dumps(history))
    first = chat.transcript(agent, db=db)
    assert sum(m["role"] == "restart" for m in first["messages"]) == 25

    loads = json.loads
    parsed = []

    def track(raw, *args, **kwargs):
        value = loads(raw, *args, **kwargs)
        if isinstance(value, dict) and "message" in value:
            parsed.append(value["message"]["content"])
        return value

    monkeypatch.setattr(chat.json, "loads", track)
    assert chat.transcript(agent, first["cursor"], db=db)["messages"] == []
    assert parsed == []
    with current.open("a") as f:
        f.write(_line("new"))
    assert chat.transcript(agent, first["cursor"], db=db)["messages"] == [{"role": "assistant", "text": "new"}]
    assert parsed == ["new"]
    assert chat.transcript(agent, db=db)["messages"][:-1] == first["messages"]


@pytest.mark.variant("a lone carriage return can precede an incomplete line in the same append")
def test_partial_line_after_lone_cr_keeps_its_terminator(tmp_path):
    path = tmp_path / "current.jsonl"
    path.write_bytes(_line("one").rstrip("\n").encode() + b"\r" + _line("two").rstrip("\n").encode())
    agent = _agent(path)
    first = chat.transcript(agent)
    with path.open("ab") as f:
        f.write(b"\n")
    result = chat.transcript(agent, first["cursor"])
    assert result["messages"] == [{"role": "assistant", "text": "two"}]
