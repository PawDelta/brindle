"""A native agent's steps as events: the transcript's schema, and reading it live.

The native loop (:mod:`brindle.native.loop`) writes one JSON object per line
to its transcript. Every line is an event of :data:`TYPES`, and carries

- ``v``: the schema version (:data:`VERSION`);
- ``ts``: when it was written (Unix seconds);
- ``seq``: its place in the transcript, 1 for the first event, one more for
  each after it, continued across a resumed worker.

The types, and what each adds:

- ``turn_start``: a turn began; ``content`` is the message that started it.
  ``resumed: true`` marks Continue re-sending a stopped turn's message (its
  checkpoint already held it): the turn goes on, it isn't a new message.
  ``sender`` names who sent a lead's turn input that isn't the person's:
  "brindle" for its notices, "<profile> agent <id>" for an agent's mail.
- ``assistant``: a model reply: ``content``, ``stop_reason``, ``tool_calls``
  and ``message`` (``id``, ``model``, ``usage``: the shape
  :mod:`brindle.usage` reads from Claude Code's own transcripts).
  Stop during streaming records the partial text with ``stop_reason="stopped"``,
  empty ``tool_calls`` and no usage message. A trailing incomplete credential
  is masked using the same safe cut as the live text.
- ``backoff``: about to resend a model request: ``attempt`` (the upcoming
  send, counting the initial one), ``of`` (total sends allowed),
  ``wait_seconds``, ``reason``, and ``id`` (the current wait's resend
  request ID, or null when it can't be skipped through the daemon).
- ``tool_call``: a call about to run: ``id``, ``name``, ``arguments``.
- ``permission_request``: the call needs someone's yes: ``id`` (what the
  app answers, brindle.native.asks), ``tool``, its ``command`` (Bash) or
  ``pattern`` (a path or glob), ``via`` (``app``: held for the app's
  answer; ``inbox``: the Inbox card), ``keepable`` (whether allow_pattern
  may be answered: not where the shared permission policy asked), and
  ``tool_call_id``, ``name``, ``arguments``; its ``tool_result`` says how
  it went.
- ``tool_result``: ``tool_call_id``, ``name``, ``content``, ``is_error``.
- ``usage``: tokens of one model call (``input_tokens``, ``output_tokens``,
  ``cache_read_tokens``, ``model``, ``kind``: ``reply`` or ``summary``) and
  the agent's running ``total``.
- ``note``: ``text`` and its ``kind`` (``message`` delivered mid-turn,
  ``nudge``, ``fold``, ``max_steps``, ``permission_answer``, ``stopped``).
- ``turn_end``: ``reason`` (``done``, ``max_steps``, ``error`` or ``stopped``:
  the person's Stop), ``steps``.
- ``error``: the turn failed: ``kind`` and ``message``. A ``CredentialError``
  also records ``credential`` (aws, google, or key) and, for a configured
  API key, the environment variable name in ``key_env``.

Every event is masked (:func:`brindle.redact.mask_data`) before it is written.

Text the model streams while it writes a reply is not part of the durable
transcript: it goes to a bounded sidecar, ``<transcript>.deltas.jsonl``
(:class:`DeltaBuffer`), as ``delta`` lines with ``after`` (the seq of the
last event before it) and ``dseq`` (its place). It passes through the same
``mask_data``, and only up to where nothing that could be a secret runs on
into text still to come. The sidecar is emptied when the reply's
``assistant`` event is written: that event holds the text received so far.

:class:`Follower` reads both from a seq on, and keeps its place in the file,
so the daemon can serve a replay and then follow new events cheaply.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import time
from pathlib import Path

from brindle import private_file, redact
from brindle.redact import mask_data

VERSION = 1
TYPES = frozenset({"turn_start", "assistant", "tool_call", "tool_result", "permission_request",
                   "backoff", "usage", "note", "turn_end", "error"})
DELTA_MAX_BYTES = 64 * 1024   # the sidecar is cut to its newest half past this
HOLD_MAX = 16 * 1024          # streamed text held back for masking past this stops the reply's deltas
PAGE = 500                    # events per read
_SPACE = re.compile(r"\s")


def deltas_path(transcript: Path | str) -> Path:
    transcript = Path(transcript)
    return transcript.with_name(transcript.stem + ".deltas.jsonl")


# -- writing ------------------------------------------------------------------

class EventLog:
    """Appends events to ``path``. One writer per transcript: the agent's runner."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.seq = _last_seq(self.path)
        self.deltas = DeltaBuffer(deltas_path(self.path))
        self.deltas.after = self.seq

    def record(self, type_: str, **fields) -> dict:
        if type_ not in TYPES:
            raise ValueError(f"unknown event type {type_!r}")
        self.seq += 1
        entry = mask_data({"v": VERSION, "type": type_, "seq": self.seq, "ts": time.time(), **fields})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a+b") as f:
            _drop_cut_off_tail(f)
            f.write((json.dumps(entry) + "\n").encode("utf-8"))
        if type_ in ("assistant", "turn_end", "error"):
            self.deltas.clear()     # the reply's text is in the event now
        self.deltas.after = self.seq
        return entry


def _drop_cut_off_tail(f) -> None:
    """A record whose write was cut off part way (the person's Stop, a
    signal, a full disk) leaves the file without its closing newline: drop
    that fragment, so the next record starts a line of its own instead of
    joining it, and both being lost to a reader. ``f``: the transcript, open
    "a+b"."""
    size = f.seek(0, os.SEEK_END)
    if not size:
        return
    f.seek(size - 1)
    if f.read(1) == b"\n":
        return
    end = size
    while end > 0:
        start = max(0, end - 64 * 1024)
        f.seek(start)
        cut = f.read(end - start).rfind(b"\n")
        if cut >= 0:
            f.truncate(start + cut + 1)
            return
        end = start
    f.truncate(0)


def _last_seq(path: Path, strict: bool = False) -> int:
    """The highest ``seq`` in ``path`` (0 if none), read from its end. Only a
    record ended by its newline is written: anything after the last newline,
    whole JSON or not, is a write cut off, which the next record drops
    (_drop_cut_off_tail), so it never counts here either."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return 0
    except OSError:
        if strict:
            raise
        return 0
    window = 64 * 1024
    with path.open("rb") as f:
        while True:
            start = max(0, size - window)
            f.seek(start)
            lines = f.read(size - start).split(b"\n")[:-1]   # the last piece is no written record
            if start > 0:
                lines = lines[1:]   # the first may be the end of a longer line
            for line in reversed(lines):
                seq = _seq_of(line)
                if seq is not None:
                    return seq
            if start == 0:
                return 0
            window *= 4


def last_seq(path: Path | str) -> int:
    """The highest ``seq`` written to the transcript at ``path``: 0 when there is none (no file yet). Any
    other failure to read it is raised, not read as "empty"."""
    return _last_seq(Path(path), strict=True)


def _seq_of(line: bytes) -> int | None:
    try:
        entry = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    seq = entry.get("seq") if isinstance(entry, dict) else None
    return seq if isinstance(seq, int) and not isinstance(seq, bool) else None


class DeltaBuffer:
    """The sidecar of streamed reply text: bounded, masked, and emptied once
    the reply is in the transcript. Text is passed on up to the last
    whitespace that no secret, open credential or key block runs across
    (the same cut :class:`brindle.redact.MaskingStream` makes); the rest is
    held until more text completes it."""

    def __init__(self, path: Path, max_bytes: int = DELTA_MAX_BYTES) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.after = 0
        self._dseq = 0
        self._pending = ""
        self._dropping = False
        self.clear()    # an earlier run's deltas mean nothing now

    def write(self, text: str) -> None:
        if self._dropping or not text:
            return
        self._pending += text
        space = max((m.end() for m in _SPACE.finditer(self._pending)), default=0)
        cut = _safe_cut(self._pending, space) if space else 0
        if cut > 0:
            done, self._pending = self._pending[:cut], self._pending[cut:]
            self._emit(done)
        if len(self._pending) > HOLD_MAX:   # can't be split safely: the assistant event will carry it
            self._pending, self._dropping = "", True

    def clear(self) -> None:
        self._pending, self._dropping = "", False
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        except PermissionError:
            # Windows refuses to remove a file that someone holds open without
            # sharing delete (a virus scanner, the indexer): empty it in place.
            # Where even that is refused, what it holds was written after an
            # earlier event than any still to come, which no follower returns
            # once it has read that event, and the next clear tries again.
            with contextlib.suppress(OSError):
                os.truncate(self.path, 0)

    def _emit(self, text: str) -> None:
        self._dseq += 1
        entry = mask_data({"v": VERSION, "type": "delta", "after": self.after, "dseq": self._dseq,
                           "ts": time.time(), "text": text})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
            size = f.tell()
        if size > self.max_bytes:
            self._shrink()

    def _shrink(self) -> None:
        """Keep the newest half: written to a temporary file of its own beside
        the sidecar, then moved over it, so a reader sees one or the other.
        Where the move is refused (Windows, while someone holds the sidecar
        without sharing delete), it stays as it is: the next delta tries again."""
        lines = self.path.read_bytes().splitlines(keepends=True)
        kept, total = [], 0
        for line in reversed(lines):
            if total + len(line) > self.max_bytes // 2:
                break
            kept.append(line)
            total += len(line)
        fd, tmp = private_file.create_temp(self.path.parent, self.path.name + ".")
        try:
            with os.fdopen(fd, "wb") as f:
                f.writelines(reversed(kept))
            private_file.replace(tmp, self.path)    # Windows: also while a follower reads it
        except PermissionError:
            Path(tmp).unlink(missing_ok=True)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


_NAME_HEAD, _NAME_TAIL = r"\b[\w.-]*(?:", r")[\w.-]*[\"']?\s*[:=]\s*[\"']?"
if not (redact._LABEL_PREFIX.startswith(_NAME_HEAD) and redact._LABEL_PREFIX.endswith(_NAME_TAIL)):
    raise ImportError("brindle.redact's label prefix changed: update brindle.native.events")  # pragma: no cover
# A secret-style name (redact's label names) or an Authorization header's.
_SECRET_NAME = re.compile("(?i)" + redact._LABEL_PREFIX.removeprefix(_NAME_HEAD).removesuffix(_NAME_TAIL)
                          + "|authorization")
_SCHEMES = ("bearer", "basic", "token", "digest")
_REST_OF_PEM = re.compile(r"(?:\s+[A-Z]+)*\s*")


def _is_name_char(c: str) -> bool:
    return c.isalnum() or c in "_.-"


def _open_label(text: str) -> int:
    """Where a label whose value is still to come begins at the end of
    ``text``, or -1: a secret-style name, then (all optional, in order) a
    quote, whitespace, a ``:`` or ``=``, whitespace, an Authorization scheme
    and a quote, and nothing but whitespace after. Read back from the end, so
    a name of any length is found (the pending text is bounded by HOLD_MAX)."""
    def back(i: int) -> int:        # past whitespace before i
        while i and text[i - 1].isspace():
            i -= 1
        return i

    def quote(i: int) -> int:       # past one quote before i
        return i - 1 if i and text[i - 1] in "\"'" else i

    def name_at(i: int) -> int:     # the start of the name ending at i, or -1
        start = i
        while start and _is_name_char(text[start - 1]):
            start -= 1
        return start if start < i and _SECRET_NAME.search(text, start, i) else -1

    i = quote(back(len(text)))
    found = name_at(back(i))        # the separator is still to come
    end = back(i)
    word = end
    while word and text[word - 1].isalpha():
        word -= 1
    if text[word:end].lower() in _SCHEMES:   # "Authorization: Bearer ", its credential to come
        end = back(word)
    if end and text[end - 1] in ":=":
        at = name_at(quote(back(end - 1)))
        if at >= 0:
            found = at if found < 0 else min(found, at)
    return found


def _open_key_header(text: str) -> int:
    """Where an unfinished BEGIN line of a key block ends ``text``, or -1."""
    at = text.rfind("-----BEGIN")
    return at if at >= 0 and _REST_OF_PEM.fullmatch(text, at + len("-----BEGIN")) else -1


def _safe_cut(text: str, cut: int) -> int:
    """``redact._safe_cut``, also held before the tail of ``text`` when it may
    begin a label or key block whose rest is still to come (:func:`_open_label`,
    :func:`_open_key_header`: cut at whitespace, these could be split before
    redact recognizes them, and its own check looks back only so far), or an
    environment secret with whitespace in it (``_safe_cut`` covers the
    multiline ones)."""
    for at in (_open_label(text), _open_key_header(text)):
        if at >= 0:
            cut = min(cut, at)
    for value in redact.env_values():
        if _SPACE.search(value):
            for at in range(max(0, len(text) - len(value) + 1), min(cut, len(text))):
                if value.startswith(text[at:]):
                    cut = min(cut, at)
                    break
    # A held prefix can start inside a different, complete secret.
    return redact._safe_cut(text, cut)


def mask_interrupted_tail(text: str) -> str:
    """Replace an incomplete credential the delta stream would hold back."""
    cut = _safe_cut(text, len(text))
    return text[:cut] + redact.REDACTED if cut < len(text) else text


# -- reading ------------------------------------------------------------------

class Follower:
    """Reads a transcript's events after ``since`` and then whatever is
    appended, remembering how far into the file it has read."""

    def __init__(self, path: Path | str, since: int = 0) -> None:
        self.path = Path(path)
        self.seq = max(0, int(since))
        self._pos = 0
        self._ident: tuple | None = None
        self._delta = (self.seq, 0)
        self.behind = False     # the last read stopped at its limit with more of the file to read

    def events(self, limit: int | None = PAGE) -> list[dict]:
        """Events with a seq above the last one returned, oldest first: at
        most ``limit``. Only whole lines are read; a line being written is
        read next time."""
        self.behind = False
        try:
            st = self.path.stat()
        except OSError:
            return []
        ident = (st.st_dev, st.st_ino)
        if ident != self._ident or st.st_size < self._pos:   # replaced or cut: read it again
            self._ident, self._pos = ident, 0
        if st.st_size == self._pos:
            return []
        out: list[dict] = []
        with self.path.open("rb") as f:
            f.seek(self._pos)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                self._pos += len(line)
                try:
                    entry = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                seq = entry.get("seq") if isinstance(entry, dict) else None
                if not isinstance(seq, int) or isinstance(seq, bool) or seq <= self.seq:
                    continue
                out.append(entry)
                self.seq = seq
                if limit is not None and len(out) >= limit:
                    # Only a full page counts: a line still being written is no reason to read again at once.
                    self.behind = self._pos < st.st_size
                    break
        return out

    def deltas(self) -> list[dict]:
        """Streamed text written since the last event returned, not returned
        before. Deltas of a reply whose event is still to be read wait for it."""
        try:
            # Shared for delete: on Windows a plain open here would make the
            # agent's clear (its reply landed) or shrink fail while this reads.
            data = private_file.read_bytes_shared(deltas_path(self.path))
        except OSError:
            return []
        if self._delta[0] != self.seq:
            self._delta = (self.seq, 0)
        out = []
        for line in data.splitlines():
            try:
                d = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(d, dict) or d.get("after") != self.seq:
                continue
            key = (self.seq, d.get("dseq") if isinstance(d.get("dseq"), int) else 0)
            if key > self._delta:
                out.append(d)
                self._delta = key
        return out


def read(path: Path | str, since: int = 0, limit: int = PAGE) -> dict:
    """One page of events after ``since``: ``events``, ``next`` (the seq to
    ask from next), ``more`` (whether more are written already) and, once
    caught up, ``deltas``: the reply being streamed now."""
    f = Follower(path, since)
    events = f.events(limit)
    more = len(events) >= limit and bool(f.events(1))
    return {"v": VERSION, "events": events, "next": events[-1]["seq"] if events else f.seq,
            "more": more, "deltas": [] if more else f.deltas()}
