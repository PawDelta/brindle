"""The chat panel's routes: an agent's recent conversation (user and assistant
text only, no tool traffic) and a way to send it a message as the person."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from bisect import bisect_left
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock
from typing import BinaryIO

from brindle import agents
from brindle.config import open_now
from brindle.db import DB, Agent
from brindle.web.server import Request, Response, json_response, route

# The most messages in an ordinary recent snapshot. Restart history is kept
# in full so a long fresh conversation cannot push the earlier ones out.
MAX_MESSAGES = 200
_CACHE_FILES = 24
_CACHE_BYTES = 8 << 20
_INDEX_FILES = 4096
_INDEX_ENTRY_BYTES = 4096
_CHUNK_BYTES = 1 << 20


@dataclass
class _Items:
    count: int = 0
    generation: str = "0"
    folded: bool = False
    messages: list[tuple[int, dict]] = field(default_factory=list)
    visible: int = 0
    omitted_through: int = -1

    def after(self, start: int) -> list[dict]:
        index = bisect_left(self.messages, start, key=lambda row: row[0])
        return [message.copy() for _, message in self.messages[index:]]


@dataclass
class _CachedItems(_Items):
    stamp: tuple[int, ...] = ()
    digest: bytes = b""   # of every byte through the stamp's size
    tail: bytearray = field(default_factory=bytearray)
    trailing_cr: bool = False
    head: list[str] = field(default_factory=list)
    summary: bool = False
    weight: int = 0

    def extend(self, data: bytes) -> None:
        if self.trailing_cr and data.startswith(b"\n"):
            data = data[1:]
        lines = data.splitlines(keepends=True)
        if not lines or not lines[0].endswith((b"\r", b"\n")):
            self.tail.extend(data)
            self.trailing_cr = False
            return
        if self.tail:
            lines[0] = self.tail + lines[0]
        self.tail = bytearray(lines.pop()) if not lines[-1].endswith((b"\r", b"\n")) else bytearray()
        self.trailing_cr = not self.tail and bool(lines and lines[-1].endswith(b"\r"))
        for line in lines:
            try:
                item = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError:
                item = None
            if self.count == 1:
                self.summary = isinstance(item, dict) and bool(item.get("summary"))
            if self.count == 1 or self.summary and self.count in (2, 3):
                # Match _generation's JSON list while the generation is still
                # settling, then release the raw header (which can contain tools).
                self.head.append(json.dumps(item, sort_keys=True, default=str))
                raw = ("[" + ", ".join(self.head) + "]").encode()
                self.generation = hashlib.sha1(raw).hexdigest()[:12]
                if not self.summary or self.count == 3:
                    self.head.clear()
            self.count += 1
            message = _claude_message(item)
            if message:
                self.visible += 1
                self.messages.append((self.count - 1, message))
        self.folded = self.summary and self.count > 2

    def cache_weight(self) -> int:
        return self.weight + len(self.tail) + sum(map(len, self.head)) + len(self.digest)


def _message_weight(message: dict) -> int:
    # Allow for Unicode storage and list, tuple and dict overhead per entry.
    return 384 + 4 * len(message["text"])


# Keep cursor metadata warm even when the recent message bodies are evicted.
_index: OrderedDict[str, _CachedItems] = OrderedDict()
_cache: OrderedDict[str, _CachedItems] = OrderedDict()
_cache_lock = Lock()
_read_locks = tuple(Lock() for _ in range(64))


def _stamp(f: BinaryIO) -> tuple[int, ...]:
    st = os.fstat(f.fileno())
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _read_at(f: BinaryIO, offset: int, size: int) -> bytes:
    f.seek(offset)
    return f.read(size)


def _hash(f: BinaryIO, size: int):
    """A SHA-256 of the file's first ``size`` bytes, ready to take more."""
    digest = hashlib.sha256(usedforsecurity=False)
    f.seek(0)
    while size > 0 and (chunk := f.read(min(size, _CHUNK_BYTES))):
        digest.update(chunk)
        size -= len(chunk)
    return digest


def _read_claude(path: str, *, full: bool = False) -> _Items:
    with _read_locks[hash(path) % len(_read_locks)]:
        return _read_locked(path, full)


def _read_locked(path: str, full: bool) -> _Items:
    with _cache_lock:
        cached = _cache.pop(path, None)
        indexed = _index.pop(path, None)
        cached = (cached or indexed) if not full else None
    try:
        if not Path(path).is_file():
            return _Items()
        # Other chats can share this lock, so opening must not wait.
        with open(path, "rb", opener=open_now) as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return _Items()
            stamp = _stamp(f)
            if cached is not None and stamp == cached.stamp:
                _remember(path, indexed, cached)
                return cached
            size = stamp[2]
            # Metadata catches replacements and same-size edits. A file that grew is an
            # append only if all its old bytes are unchanged: hashing them costs far
            # less than parsing them, and sampling them can miss a rewrite.
            items, offset, digest = _CachedItems(), 0, hashlib.sha256(usedforsecurity=False)
            if cached is not None and stamp[:2] == cached.stamp[:2] and size > cached.stamp[2]:
                old = _hash(f, cached.stamp[2])
                if old.digest() == cached.digest:
                    items = replace(cached, messages=cached.messages.copy(), tail=bytearray(cached.tail),
                                    head=cached.head.copy())
                    offset, digest = cached.stamp[2], old
            data = _read_at(f, offset, size - offset)
            digest.update(data)
            items.digest = digest.digest()
            stable = len(data) == size - offset and _stamp(f) == stamp
    except OSError:
        return _Items()
    items.extend(data)
    if not stable:
        return items
    items.stamp = stamp
    indexed = replace(items, messages=[], weight=0, omitted_through=(
        items.messages[-1][0] if items.messages else items.omitted_through))
    start, weight = len(items.messages), 0
    for _, message in reversed(items.messages[-MAX_MESSAGES:]):
        message_bytes = _message_weight(message)
        if weight + message_bytes > _CACHE_BYTES // 4:
            break
        start -= 1
        weight += message_bytes
    recent = replace(items, messages=items.messages[start:], weight=weight,
                     omitted_through=items.messages[start - 1][0] if start else items.omitted_through)
    _remember(path, indexed, recent)
    return items


def _remember(path: str, indexed: _CachedItems | None, recent: _CachedItems) -> None:
    # An exceptionally large visible history is still returned in full.
    with _cache_lock:
        if indexed is not None and indexed.cache_weight() <= _INDEX_ENTRY_BYTES:
            if len(_index) >= _INDEX_FILES:
                _index.popitem(last=False)
            _index[path] = indexed
        weight = recent.cache_weight()
        if recent.messages and weight <= _CACHE_BYTES:
            weight += sum(entry.cache_weight() for entry in _cache.values())
            while len(_cache) >= _CACHE_FILES or weight > _CACHE_BYTES:
                _, evicted = _cache.popitem(last=False)
                weight -= evicted.cache_weight()
            _cache[path] = recent


def _blocks_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(b["text"] for b in content
                     if isinstance(b, dict) and b.get("type") == "text"
                     and isinstance(b.get("text"), str))


def _claude_message(entry: object) -> dict | None:
    """The chat line of one Claude Code JSONL entry; None for tool results,
    tool calls, thinking, sub-agent traffic and bookkeeping entries."""
    if not isinstance(entry, dict) or entry.get("type") not in ("user", "assistant") \
            or entry.get("isMeta") or entry.get("isSidechain"):
        return None
    msg = entry.get("message")
    if not isinstance(msg, dict):
        return None
    text = _blocks_text(msg.get("content")).strip()
    return {"role": entry["type"], "text": text} if text else None


def _native_message(msg: object) -> dict | None:
    if not isinstance(msg, dict) or msg.get("role") not in ("user", "assistant"):
        return None
    text = _blocks_text(msg.get("content")).strip()
    return {"role": msg["role"], "text": text} if text else None


def _read_items(agent: Agent, full: bool) -> _Items:
    """The conversation's cursor metadata and indexed display messages."""
    if agent.provider == "native":
        from brindle.native.runner import conversation_path
        try:
            data = json.loads(conversation_path(agent.id).read_text(encoding="utf-8"))
            items = list(data["messages"])
        except (OSError, ValueError, KeyError, TypeError):
            return _Items()
        messages = [(index, message) for index, item in enumerate(items)
                    if (message := _native_message(item))]
        return _Items(len(items), _generation(items), _folded(items), messages, len(messages))
    if agent.provider == "claude" and agent.transcript_path:
        return _read_claude(agent.transcript_path, full=full)
    return _Items()


def _folded(items: list) -> bool:
    return len(items) > 2 and isinstance(items[1], dict) and bool(items[1].get("summary"))


def _generation(items: list) -> str:
    """Hash of the first kept message after the task/summary header, so a
    context fold (which replaces the middle with a summary) changes it."""
    start = 3 if _folded(items) else 1
    head = items[1:start + 1]
    if not head:
        return "0"
    raw = json.dumps(head, sort_keys=True, default=str).encode()
    return hashlib.sha1(raw).hexdigest()[:12]


def _snapshot(agent: Agent, history: list[dict], after: int | str, *, full: bool = False) -> dict:
    items = _read_items(agent, full)
    gen = items.generation
    count_total = items.count
    if history:
        earlier = []
        generations = []
        count_total = 0
        for session in history:
            previous = replace(agent, **session)
            old = _read_items(previous, full)
            generations.append([old.count, old.generation])
            earlier.append((count_total, previous, old))
            count_total += old.visible + 1
        # Session hooks may have replaced the ref but not its path yet.
        if any(s["transcript_path"] == agent.transcript_path for s in history):
            items = _Items(folded=items.folded)
        history_count = count_total
        count_total += items.count
        gen = hashlib.sha1(json.dumps([history, generations, agent.session_ref, gen],
                                     sort_keys=True).encode()).hexdigest()[:12]
    given_gen, sep, count_s = str(after or 0).rpartition(":")
    count = int(count_s or 0)
    mismatch = count < 0 or count > count_total or (
        bool(sep) and given_gen != gen and not (given_gen == "0" and count <= 1 and not items.folded)
    )
    start = 0 if mismatch else count
    messages = []
    if history:
        for first, previous, old in earlier:
            restart = first + old.visible
            if start <= restart:
                index = max(0, start - first)
                omitted = old.visible - len(old.messages)
                if index < omitted:
                    complete = _read_items(previous, True)
                    if not _same_file(old, complete):
                        return _snapshot(agent, history, after, full=True)
                    old, omitted = complete, 0
                messages.extend({**m, "history": True} for _, m in old.messages[index - omitted:])
                messages.append({"role": "restart", "text": "Supervisor restarted", "history": True})
        start = max(0, start - history_count)
    if start <= items.omitted_through and (history or len(items.messages) < MAX_MESSAGES):
        complete = _read_items(agent, True)
        if not _same_file(items, complete):
            return _snapshot(agent, history, after, full=True)
        items = complete
    recent = items.after(start)
    messages.extend(recent if history else recent[-MAX_MESSAGES:])
    return {"messages": messages, "cursor": f"{gen}:{count_total}", "reset": mismatch}


def _same_file(indexed: _Items, complete: _Items) -> bool:
    return (isinstance(indexed, _CachedItems) and isinstance(complete, _CachedItems)
            and bool(complete.stamp) and indexed.stamp == complete.stamp)


def transcript(agent: Agent, after: int | str = 0, *, db: DB | None = None) -> dict:
    """Messages after cursor ``after`` and the cursor to pass next time.
    When ``after``'s generation doesn't match (e.g. a native conversation
    folded), returns ``reset=True`` and a recent snapshot."""
    history = []
    if db is not None:
        from brindle.supervisor_state import previous_sessions

        history = [s for s in previous_sessions(db, agent.id) if s["session_ref"] != agent.session_ref]
    result = _snapshot(agent, history, after)
    if db is not None and agent.parent_id is None:
        # The completed claim is the receipt, including when the initiating
        # client disconnected. Reading it cannot add a second transcript entry.
        from brindle.session_switch import completed_receipt

        switch = completed_receipt(db, agent.id)
        if switch is not None:
            result["provider_switch"] = switch
    return result


@route("GET", "/api/agents/{id}/transcript")
def api_transcript(req: Request) -> Response:
    agent = req.db.get_agent(req.params["id"])
    if agent is None:
        return json_response({"error": "no such agent"}, 404)
    from brindle import identity_lock

    if identity_lock.locked_by(agent.id):
        return json_response({"error": "session belongs to another identity"}, 403)
    try:
        return json_response(transcript(agent, req.query.get("after") or 0, db=req.db))
    except ValueError:
        return json_response({"error": "bad cursor"}, 400)


@route("POST", "/api/agents/{id}/message")
def api_message(req: Request) -> Response:
    try:
        body = req.json()
    except ValueError:
        body = None
    text = body.get("text") if isinstance(body, dict) else None
    if not isinstance(text, str) or not text.strip():
        return json_response({"error": "text is required"}, 400)
    if req.db.get_agent(req.params["id"]) is None:
        return json_response({"error": "no such agent"}, 404)
    try:
        outcome = agents.send_message(req.db, req.params["id"], text, person=True, answer_complete=True)
    except agents.AgentError as e:
        return json_response({"error": str(e)}, 409)
    return json_response({"status": outcome})
