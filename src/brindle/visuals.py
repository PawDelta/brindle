"""Visuals: HTML pages an agent publishes into its session for the person to
read, and optionally answer with one of a fixed set of options.

Rows live in the ``visuals`` table, keyed by the session (its root agent);
each revision's page is ``<repo>/.brindle/visuals/<session>/<id>/r<n>.html``.
A worker publishes into its supervisor's session. The person's answer is
bound to the revision on screen: an answer to an older revision is refused,
never read against a newer revision's options. The option or inline group
picks and the person's own note go back to the supervisor and the worker who
published it, if the worker is still available.

Keep copies the page to ``<repo>/.brindle/kept/visuals/<id>.html`` and a
``kept_visuals`` row, which follow later revisions (:func:`refresh_kept`) and
outlive the session. Removing the session (its workspace row going,
``DB.delete_workspace``) deletes the rest.

The whole feature is hidden behind :func:`enabled` (the engine's visuals
capability) until it ships: tools and routes refuse, the Inbox shows nothing."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, TypeVar

from brindle import bus, filelock, paths, providers, redact, textdiff
from brindle.db import DB, Agent, Workspace
from brindle.service.errors import ServiceError

MAX_BYTES = 2 * 1024 * 1024     # one revision's page
KEEP_REVISIONS = 50            # newest pages kept per visual; older ones are pruned
MAX_OPTIONS = 12
MAX_TITLE = 120
MAX_QUESTION = 500
MAX_LABEL = 120
MAX_DETAIL = 500
MAX_NOTE = 2000

log = logging.getLogger(__name__)
_kept_lock_state = threading.local()
_KeptRead = TypeVar("_KeptRead")


@contextmanager
def kept_mutation_lock(db: DB, visual_id: str, *, reading: bool = False):
    """Serialize kept-file access across processes, allowing same-thread nesting."""
    if not isinstance(visual_id, str) or not ID.fullmatch(visual_id):
        raise ServiceError("not_found", "no such visual", 404)
    # Kept reads can outlive the source visual.
    lookup = "SELECT 1 FROM kept_visuals WHERE id=?" if reading else "SELECT 1 FROM visuals WHERE id=?"
    if db.conn.execute(lookup, (visual_id,)).fetchone() is None:
        raise ServiceError("not_found", "no such visual", 404)
    path = Path(db.path).resolve()
    lock = path.with_name(f".{path.name}.kept-visuals") / f"{visual_id}.lock"
    active = getattr(_kept_lock_state, "paths", set())
    if lock in active:
        yield
        return
    with filelock.locked(lock):
        if db.conn.execute(lookup, (visual_id,)).fetchone() is None:
            raise ServiceError("not_found", "no such visual", 404)
        active = set(active)
        active.add(lock)
        _kept_lock_state.paths = active
        try:
            yield
        finally:
            active.remove(lock)
            _kept_lock_state.paths = active

ID = re.compile(r"v_[0-9a-f]{12}")
_REFERENCE = re.compile(rf"(?<![\w-]){ID.pattern}(?![\w-])")
_PLAN_VISUAL_LINK = re.compile(rf"brindle://visual/({ID.pattern})(?![A-Za-z0-9_-])")
OPTION_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
_SEGMENT = re.compile(r"[A-Za-z0-9_.:-]+")

# What the daemon serves a page with: no network at all, inline script and
# style only, data:/blob: images and fonts. ``sandbox`` makes the document
# an opaque origin even if something loads it outside the app's frame.
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
       "img-src data: blob:; font-src data:; media-src data: blob:; base-uri 'none'; "
       "form-action 'none'; sandbox allow-scripts")
PAGE_HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"}


def enabled() -> bool:
    """The visuals capability, read at call time: the ``visuals_enabled`` person
    setting (on by default); BRINDLE_VISUALS=0 overrides it off."""
    from brindle import config

    if os.environ.get("BRINDLE_VISUALS", "").strip().lower() in ("0", "off", "false", "no"):
        return False
    return config.visuals_enabled_setting()


def require_enabled() -> None:
    if not enabled():
        raise ServiceError("not_enabled", "visuals aren't enabled in this brindle", 404)


# -- where things live -------------------------------------------------------------


def _private_dir(path: Path) -> Path:
    """``path``, made, with a ``.gitignore`` of ``*`` in it: ``.brindle/`` is
    committed in a repo, so its visuals must ignore themselves."""
    path.mkdir(parents=True, exist_ok=True)
    ignore = path / ".gitignore"
    if not ignore.exists():
        _write_atomic(ignore, b"*\n")
    return path


def store_root(repo_root: str) -> Path:
    return Path(repo_root) / ".brindle" / "visuals"


def kept_root(repo_root: str) -> Path:
    return Path(repo_root) / ".brindle" / "kept" / "visuals"


def _segment(value: str) -> str:
    if not _SEGMENT.fullmatch(value or "") or value in (".", ".."):
        raise ServiceError("invalid", "not a session id", 400)
    return value


def page_path(repo_root: str, root_id: str, visual_id: str, rev: int) -> Path:
    return store_root(repo_root) / _segment(root_id) / _segment(visual_id) / f"r{int(rev)}.html"


def kept_path(repo_root: str, kept_id: str) -> Path:
    return kept_root(repo_root) / f"{_segment(kept_id)}.html"


def _write_atomic(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` through a unique temporary file beside it,
    so a failed write never leaves a half page in its place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# -- checks --------------------------------------------------------------------------


def secret_finding(text: str, where: str) -> str | None:
    """Where in ``text`` something looks like a secret (redact's scan), as
    ``"line N of <where>"``; never the value itself."""
    if not text or redact.mask(text) == text:
        return None
    for n, line in enumerate(text.splitlines() or [text], 1):
        if redact.mask(line) != line:
            return f"line {n} of {where}"
    return where      # a secret that spans lines


def _refuse_secrets(fields: list[tuple[str, str | None]]) -> None:
    for where, text in fields:
        found = secret_finding(text or "", where)
        if found:
            raise ServiceError("secret", f"refused: {found} looks like a secret (a token, key or "
                               "password). Take it out and publish again.", 400)


def _text(value: Any, name: str, limit: int, required: bool = False) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ServiceError("invalid", f"{name} is required", 400)
        return None
    if not isinstance(value, str):
        raise ServiceError("invalid", f"{name} must be text", 400)
    value = value.strip()
    if len(value) > limit:
        raise ServiceError("invalid", f"{name} is longer than {limit} characters", 400)
    return value


def _options(raw: Any) -> list[dict] | None:
    if raw is None or raw == []:
        return None
    if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_OPTIONS:
        raise ServiceError("invalid", f"options must be a list of 2 to {MAX_OPTIONS} choices", 400)
    out, seen = [], set()
    for o in raw:
        if not isinstance(o, dict):
            raise ServiceError("invalid", "each option is {id, label, detail?}", 400)
        oid = o.get("id")
        if not isinstance(oid, str) or not OPTION_ID.fullmatch(oid) or oid in seen:
            raise ServiceError("invalid", "each option needs its own id of 1 to 32 letters, digits, "
                               "_ or -", 400)
        seen.add(oid)
        out.append({"id": oid, "label": _text(o.get("label"), "an option's label", MAX_LABEL, True),
                    "detail": _text(o.get("detail"), "an option's detail", MAX_DETAIL),
                    **({"approves": True} if o.get("approves") is True else {})})
    return out


class _ChoiceMarkup(HTMLParser):
    """Read declarative fieldsets; scripts never participate in answering."""

    def __init__(self, html: str):
        super().__init__()
        self.groups = []
        self.group = None
        self.option = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "fieldset" and attrs.get("data-choice"):
            self.group = {"id": attrs["data-choice"], "question": attrs.get("data-question"), "options": []}
            self.groups.append(self.group)
        if tag == "button" and self.group is not None and attrs.get("data-option"):
            self.option = {"id": attrs["data-option"], "label": ""}
            self.group["options"].append(self.option)

    def handle_data(self, data):
        if self.option is not None:
            self.option["label"] += data

    def handle_endtag(self, tag):
        if tag == "button":
            self.option = None
        if tag == "fieldset":
            self.group = None


def _choices(raw: Any, html: str) -> list[dict] | None:
    if raw is None:
        raw = _ChoiceMarkup(html).groups if isinstance(html, str) else None
    if raw is None or raw == []:
        return None
    if not isinstance(raw, list) or len(raw) > MAX_OPTIONS:
        raise ServiceError("invalid", "choices must be a list of at most 12 groups", 400)
    out, seen = [], set()
    for group in raw:
        gid = group.get("id") if isinstance(group, dict) else None
        if not isinstance(gid, str) or not OPTION_ID.fullmatch(gid) or gid in seen:
            raise ServiceError("invalid", "each choice group needs its own option-style id", 400)
        seen.add(gid)
        options = _options(group.get("options"))
        if not options:
            raise ServiceError("invalid", "each group needs options", 400)
        out.append({"id": gid, "question": _text(group.get("question"), "group question", MAX_QUESTION, True),
                    "options": options})
    return out


# -- rows -----------------------------------------------------------------------------

_VISUAL_FIELDS = "v.*, b.occurrence AS question_occurrence, b.asked_by AS question_asked_by"
_VISUALS_WITH_QUESTION = "FROM visuals v LEFT JOIN inbox_visual_questions b ON b.visual_id=v.id AND b.rev=v.rev"
_WITH_INBOX_QUESTION = f"SELECT {_VISUAL_FIELDS} {_VISUALS_WITH_QUESTION}"


def _decode(row) -> dict:
    v = dict(row)
    v["options"] = json.loads(v["options"]) if v["options"] else None
    v["answer"] = json.loads(v["answer"]) if v["answer"] else None
    v["choices"] = json.loads(v["choices"]) if v.get("choices") else None
    return v


def get(db: DB, visual_id: str) -> dict:
    row = None
    if isinstance(visual_id, str) and ID.fullmatch(visual_id):
        row = db.conn.execute(_WITH_INBOX_QUESTION + " WHERE v.id=?", (visual_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", "no such visual", 404)
    return _decode(row)


def inbox_question_binding(db: DB, visual: dict) -> tuple[str, str | None] | None:
    """Resolve the explicit binding, or a matching question on an older stored visual."""
    from brindle import autopilot

    if visual["kind"] != "visual" or not (visual["options"] or visual["choices"]):
        return None
    occurrence = visual["question_occurrence"]
    if occurrence is not None:
        return (occurrence, visual["question_asked_by"]) if occurrence else None
    if visual["answer"] or visual["dismissed_rev"] >= visual["rev"]:
        return None
    questions = [group["question"] for group in visual["choices"] or []]
    if visual["question"]:
        questions.append(visual["question"])
    binding = autopilot.inbox_question(db, visual["root_id"], questions=questions, asked_before=visual["updated_at"])
    if binding and (binding[1] is None or visual["by_agent"] in (visual["root_id"], binding[1])):
        return binding
    return None


def _store_inbox_binding(db: DB, visual_id: str, rev: int, binding: tuple[str, str | None] | None) -> None:
    # An empty occurrence records that this visual is independent. A missing row is a legacy visual.
    occurrence, asker = binding or ("", None)
    db.conn.execute("INSERT INTO inbox_visual_questions (visual_id, rev, occurrence, asked_by) VALUES (?,?,?,?) "
                    "ON CONFLICT(visual_id) DO UPDATE SET rev=excluded.rev, occurrence=excluded.occurrence, "
                    "asked_by=excluded.asked_by", (visual_id, rev, occurrence, asker))


def _unlocked(root_id: str) -> None:
    from brindle import identity_lock

    who = identity_lock.locked_by(root_id)
    if who:
        raise ServiceError("locked", identity_lock.message(who), 403)


def for_session(db: DB, root_id: str) -> list[dict]:
    """A session's visuals, most recently edited first."""
    rows = db.conn.execute(
        "SELECT v.* FROM visuals v WHERE v.root_id=?"
        " ORDER BY MAX(v.updated_at, COALESCE((SELECT MAX(r.created_at) FROM plan_revisions r"
        " WHERE v.kind='plan' AND r.plan_id=v.id), v.updated_at)) DESC, v.created_at DESC, v.id DESC",
        (root_id,),
    ).fetchall()
    return [_decode(r) for r in rows]


def referenced_link(db: DB, root_id: str, question: str, *passages: str) -> str | None:
    """Resolve a reference in the question or plan to a published visual in this session."""
    rows = db.conn.execute("SELECT id, title, rev FROM visuals WHERE root_id=? AND kind!='plan'",
                           (root_id,)).fetchall()
    ids = set(_REFERENCE.findall(question))
    for text in passages:
        if ids:
            break
        ids = set(_REFERENCE.findall(text)) or {
            row["id"] for row in rows if re.search(rf"(?<!\w){re.escape(row['title'])}(?!\w)", text, re.IGNORECASE)
        }
    if len(ids) == 1:
        row = next((row for row in rows if row["id"] in ids), None)
        if row is not None:
            page(db, row["id"], str(row["rev"]))
            return f"brindle://visual/{row['id']}"
    return None


def to_dto(db: DB, v: dict) -> dict:
    from brindle.service.dto import VisualDTO

    from brindle import plans

    answer = v["answer"]
    receiver = db.get_agent(v["root_id"])
    provider = providers.PROVIDERS.get(receiver.provider, providers.Provider()) if receiver else providers.Provider()
    return VisualDTO(
        id=v["id"], session=v["root_id"], title=v["title"], by=v["by_agent"],
        kind="plan" if v["kind"] == "plan" else "visual",   # an older finished-doc page reads as a visual
        rev=v["rev"],
        answer_agent_id=v["root_id"], accepts_files=provider.accepts_files,
        question=v["question"], options=v["options"],
        choices=v.get("choices"),
        answered_in_chat=v["answered_in_chat_rev"] == v["rev"],
        answer={k: answer[k] for k in ("option", "note", "at", "attachments", "picks") if k in answer} if answer else None,
        kept=v["kept_at"] is not None, unread=v["read_rev"] < v["rev"], created_at=v["created_at"],
        holding=plans.holding_count(db, v["root_id"], v["id"]) if v["kind"] == "plan" else 0,
        repo=v["repo_root"],
    ).to_json()


def _session(db: DB, caller: Agent | None) -> tuple[Agent, Workspace]:
    from brindle import autopilot

    root = db.get_agent(autopilot.root_of(db, caller.id)) if caller else None
    ws = db.get_workspace(root.workspace_id) if root else None
    if root is None or ws is None:
        raise ServiceError("invalid", "a visual needs a brindle session to publish into: run this "
                           "from a brindle agent", 400)
    return root, ws


def publish(db: DB, caller: Agent | None, title: str, html: str, question: str | None = None,
            options: list[dict] | None = None, visual_id: str | None = None, kind: str = "visual",
            extra: Callable[[Any, str, int], None] | None = None, asked: str | None = None,
            choices: list[dict] | None = None, *, infer_intent: bool = True, question_ref: str | None = None,
            grant: Callable[[Any], None] | None = None, about: str = "") -> dict:
    """Publish a new visual into ``caller``'s session, or (``visual_id``) a
    new revision of one of that session's visuals. A new revision is a new
    question: an answer to an earlier one is cleared. ``extra(c, id, rev)``
    writes what goes with the row (a plan's own row) in its transaction.
    ``asked``: the person's own words asking to see it (visual_offers.authorize).
    ``question_ref`` links a choice to the specific open question it presents.

    A supervisor's publication nothing allows yet gets one more chance: a small
    model reads the person's latest typed messages for an ask the regexes missed
    (brindle.intent), and the one message it finds grants this publication.
    Input handlers that open plan drafts use the grant they already recorded."""
    args = (db, caller, title, html, question, options, visual_id, kind, extra, asked, choices, question_ref)
    try:
        return _publish(*args, grant=grant)
    except ServiceError as e:
        if not infer_intent:
            raise
        # A pending plan does not rule out a separate visual ask. An explicit
        # quote that belongs to a plan still has to go through propose_plan.
        if e.code != "visual_request_required" and not (e.code == "plan_requested" and asked is None):
            raise
        from brindle import intent

        root, _ = _session(db, caller)
        grant = intent.grant_from_recent(db, root.id, kind, about=about) if caller.id == root.id else None
        if grant is None:
            raise
    return _publish(*args, grant=grant)


def _publish(db: DB, caller: Agent | None, title: str, html: str, question: str | None,
             options: list[dict] | None, visual_id: str | None, kind: str,
             extra: Callable[[Any, str, int], None] | None, asked: str | None,
             choices: list[dict] | None, question_ref: str | None,
             grant: Callable[[Any], None] | None = None) -> dict:
    from brindle import autopilot

    require_enabled()
    root, ws = _session(db, caller)
    title = _text(title, "title", MAX_TITLE, required=True)
    question = _text(question, "question", MAX_QUESTION)
    asked = _text(asked, "asked", MAX_QUESTION)
    options = _options(options)
    if not isinstance(html, str) or not html.strip():
        raise ServiceError("invalid", "html is required", 400)
    data = html.encode("utf-8")
    if len(data) > MAX_BYTES:
        raise ServiceError("too_big", f"the page is {len(data) // 1024} KB; a visual may be at most "
                           f"{MAX_BYTES // (1024 * 1024)} MB", 400)
    choices = _choices(choices, html)
    if choices:
        # Group answers supersede the legacy single question, including chat folding.
        options = None
        question = choices[0]["question"]
    if options and not question:
        raise ServiceError("invalid", "options need the question they answer", 400)
    _refuse_secrets([("the page", html), ("the title", title), ("the question", question),
                     ("choice groups", json.dumps(choices) if choices else None),
                     *((f"option {o['id']}", f"{o['label']}\n{o['detail'] or ''}") for o in options or [])])

    _private_dir(store_root(ws.repo_root))
    if any(o.get("approves") for o in options or []):
        # An approving option belongs to the work in progress when it is shown
        # (None: the session's next goal claims it, see claim_approvals).
        ap = db.get_autopilot(root.id)
        options = [{**o, "goal": ap.goal if ap and ap.goal else None} if o.get("approves") else o
                   for o in options]
    opts = json.dumps(options) if options else None
    groups = json.dumps(choices) if choices else None
    # The revision is allocated, its page installed and its row written under
    # one write transaction (BEGIN IMMEDIATE serializes writers across
    # processes), so two publishers never pick the same r<n>. A failure
    # removes only the page this call installed, before the lock is let go.
    with db.tx() as c:
        now = time.time()
        from brindle import visual_offers

        row = c.execute(_WITH_INBOX_QUESTION + " WHERE v.id=?", (visual_id,)).fetchone() \
            if isinstance(visual_id, str) and ID.fullmatch(visual_id) else None
        supervisor = caller.id == root.id
        same = row is not None and row["root_id"] == root.id and row["kind"] == kind
        is_choice = kind == "visual" and bool(options or choices)
        if question_ref is not None and not is_choice:
            raise ServiceError("invalid", "question_ref requires a choice visual", 400)
        binding = None
        if question_ref is not None:
            binding = autopilot.linked_question(db, root.id, question_ref)
            if (binding is None
                    or (binding[1] is not None and not supervisor and caller.id != binding[1])):
                raise ServiceError("conflict", "that question is no longer available to link to this visual", 409)
            if c.execute("SELECT 1 FROM (" + _WITH_INBOX_QUESTION + " WHERE v.root_id=? AND v.answer IS NOT NULL"
                         " AND json_extract(v.answer, '$.delivered') IS NULL"
                         " AND b.occurrence IN (SELECT value FROM json_each(?)))",
                         (root.id, json.dumps(autopilot.question_occurrences(db, root.id, binding[0])))).fetchone():
                # Asking again now (rolled back here) would outlive the answer being delivered.
                raise ServiceError("conflict", "the person just answered that question; their answer is on its way", 409)
        elif is_choice and same:
            binding = inbox_question_binding(db, _decode(row))
        if is_choice and visual_id is None:
            # Only a decision still waiting for a response can stand in for a repeated publish.
            occurrences = autopilot.question_occurrences(db, root.id, binding[0]) if binding else [""]
            candidates = c.execute(
                f"{_WITH_INBOX_QUESTION} WHERE v.root_id=? AND v.kind='visual' AND v.by_agent=? AND v.title=?"
                " AND v.answer IS NULL AND v.dismissed_rev < v.rev"
                " AND v.question=? AND v.options IS ? AND v.choices IS ? AND COALESCE(b.occurrence, '')"
                " IN (SELECT value FROM json_each(?)) ORDER BY v.created_at DESC, v.id",
                (root.id, caller.id, title, question, opts, groups, json.dumps(occurrences)),
            )
            for existing in candidates:
                try:
                    previous_page = page_path(ws.repo_root, root.id, existing["id"], existing["rev"]).read_bytes()
                except FileNotFoundError:
                    continue
                if previous_page == data:
                    if binding and existing["question_occurrence"] != binding[0]:
                        _store_inbox_binding(db, existing["id"], existing["rev"], binding)
                        existing = c.execute(_WITH_INBOX_QUESTION + " WHERE v.id=?", (existing["id"],)).fetchone()
                    return {**_decode(existing), "replayed": True}
        if grant is not None:
            grant(c)
        consented = visual_offers.authorize(
            c, root.id, kind, supervisor=supervisor, asked=asked,
            decision=bool(choices or (question and options)), visual_id=visual_id if same else None,
            answered=row["answer"] if same else None,
            consented=same and supervisor and row["consented_by"] == caller.id)
        # Only the session's supervisor earns a visual it may keep updating.
        consented_by = caller.id if consented and supervisor and kind == "visual" else None
        if visual_id is None:
            vid, rev = "v_" + secrets.token_hex(6), 1
        else:
            if row is None or row["root_id"] != root.id or row["kind"] != kind:
                raise ServiceError("not_found", "no such visual in this session", 404)
            vid, rev = visual_id, row["rev"] + 1
        path = page_path(ws.repo_root, root.id, vid, rev)
        _write_atomic(path, data)
        try:
            if rev == 1:
                c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, question,"
                          " options, consented_by, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          (vid, root.id, ws.repo_root, caller.id, kind, title, rev, question, opts,
                           consented_by, now, now))
            else:
                c.execute("UPDATE visuals SET title=?, rev=?, question=?, options=?, answer=NULL,"
                          " by_agent=?, consented_by=COALESCE(consented_by, ?), updated_at=? WHERE id=?",
                          (title, rev, question, opts, caller.id, consented_by, now, vid))
                if kind == "visual":
                    from brindle.service.inbox import visual_legacy_cutoff_key

                    # A revision published by this engine supersedes any unversioned dismissal.
                    c.execute("INSERT OR IGNORE INTO inbox_dismissed (key) VALUES (?)", (visual_legacy_cutoff_key(vid),))
            if extra is not None:
                extra(c, vid, rev)
            c.execute("UPDATE visuals SET choices=? WHERE id=?", (groups, vid))
            if is_choice:
                _store_inbox_binding(db, vid, rev, binding)
            elif same and row["question_occurrence"] is not None:
                c.execute("DELETE FROM inbox_visual_questions WHERE visual_id=?", (vid,))
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    # Archive a kept revision before pruning its source. If the copy cannot
    # be updated, retain any source that has not yet received a saved/refused row.
    refresh_kept(db, vid)
    bus.publish(db, "visual.published", repo_root=ws.repo_root, root_id=root.id, agent_id=caller.id,
                visual=vid, rev=rev)
    return get(db, vid)


def mark_read(db: DB, visual_id: str, rev: int | None = None) -> dict:
    """Mark read up to ``rev``, the revision on the person's screen: one
    published since keeps its notice. None (an older app): the current one."""
    v = get(db, visual_id)
    _unlocked(v["root_id"])
    if rev is not None and rev < 1:
        raise ServiceError("invalid", "rev must be a revision of this visual", 400)
    with db.tx() as c:
        c.execute("UPDATE visuals SET read_rev=MAX(read_rev, MIN(rev, COALESCE(?, rev))) WHERE id=?", (rev, v["id"]))
    # Both entry points use this state: the Inbox card and the session's list.
    # Tell connected clients to refresh their Inbox after either opens the reader;
    # ``pending``: whether it still waits there (a question until answered, a
    # revision published since), so a client can drop the card of ``rev`` at once when not.
    read = get(db, v["id"])
    pending = (read["answer"] is None and read["dismissed_rev"] < read["rev"]) if read["options"] or read["choices"] \
        else read["read_rev"] < read["rev"]
    bus.publish(db, "visual.read", repo_root=v["repo_root"], root_id=v["root_id"], visual=v["id"],
                visual_rev=read["rev"], pending=pending)
    return read


def page(db: DB, visual_id: str, rev: Any) -> Path:
    """The file of one revision of a visual, for the daemon's page route.
    Only ids and revisions the store knows; nothing from the path is used
    to build the file name but those."""
    v = get(db, visual_id)
    _unlocked(v["root_id"])
    n = int(rev) if isinstance(rev, str) and rev.isdigit() else 0
    if not 1 <= n <= v["rev"]:
        raise ServiceError("not_found", "no such revision", 404)
    path = page_path(v["repo_root"], v["root_id"], v["id"], n)
    if not path.is_file():
        raise ServiceError("not_found", "that revision's page is gone", 404)
    return path


# -- answers --------------------------------------------------------------------------


def _answer_attachments(db: DB, root_id: str, attachments: Any) -> tuple[list[str], list[str]]:
    """Validate uploaded files before claiming an answer; store names, send CLI references."""
    if attachments is None:
        return [], []
    if not isinstance(attachments, list) or any(not isinstance(p, str) or not p for p in attachments):
        raise ServiceError("invalid", "attachments must be a list of file paths", 400)
    if not attachments:
        return [], []
    from brindle import attachments as files

    receiver = db.get_agent(root_id)
    workspace = db.get_workspace(receiver.workspace_id) if receiver else None
    provider = providers.PROVIDERS.get(receiver.provider, providers.Provider()) if receiver else providers.Provider()
    if not provider.accepts_files:
        raise ServiceError("invalid", "this agent's provider does not accept file attachments", 400)
    if workspace is None:
        raise ServiceError("invalid", "attachment receiver has no workspace", 400)
    # Do not resolve the attachments directory: if it is a symlink out of the
    # workspace, its target must not become an allowed root.
    folder = Path(workspace.path).resolve() / ".brindle" / "attachments"
    names, references = [], []
    for raw in attachments:
        try:
            path = Path(raw)
            if not path.is_absolute() or ".." in path.parts:
                raise ValueError
            path = path.resolve(strict=True)
            if not path.is_file():
                raise ValueError
            if not path.is_relative_to(folder):
                # Attached for a session that had this before (a plan that moved): it gets its own copy.
                if not any(path.is_relative_to(Path(w.path).resolve() / ".brindle" / "attachments")
                           for w in db.find_workspaces(workspace.repo_root)):
                    raise ValueError
                path = Path(files.attach(workspace.path, provider, {"path": str(path)})["paths"][0])
        except (OSError, ValueError, RuntimeError):
            raise ServiceError("invalid", "attach a file inside the receiving agent's attachments folder", 400) from None
        names.append(path.name)
        references.append(provider.format_attachment(str(path)))
    return names, references


def answer(db: DB, visual_id: str, rev: Any, option: Any = None, note: Any = None,
           attachments: Any = None, picks: Any = None) -> dict:
    """The person's answer to the revision on their screen (``rev``). The
    answer is claimed in the row first, so a second answer (a double click,
    another window) is refused instead of delivered twice; if the message
    can't be delivered, the claim is undone and nothing is recorded."""
    from brindle import agents, autopilot

    v = get(db, visual_id)
    _unlocked(v["root_id"])
    if not v["options"] and not v["choices"]:
        raise ServiceError("invalid", "this visual asks nothing to answer", 400)
    if not isinstance(rev, int) or isinstance(rev, bool):
        raise ServiceError("invalid", "rev (the revision on screen) is required", 400)
    if rev != v["rev"]:
        raise ServiceError("stale", f"the visual has a newer revision (r{v['rev']}); answer that one", 409,
                           rev=v["rev"])
    note = _text(note, "note", MAX_NOTE)
    if v["choices"]:
        if option is not None or not isinstance(picks, dict) or set(picks) != {g["id"] for g in v["choices"]}:
            raise ServiceError("invalid", "pick one option in every choice group", 400)
        for group in v["choices"]:
            if picks[group["id"]] not in [o["id"] for o in group["options"]]:
                raise ServiceError("invalid", "not one of this group's options", 400)
    elif picks is not None:
        raise ServiceError("invalid", "this visual has no choice groups", 400)
    if option is None and not note and not picks:
        raise ServiceError("invalid", "an option or note is required", 400)
    if option is not None and option not in {o["id"] for o in v["options"]}:
        raise ServiceError("invalid", "not one of this revision's options", 400)
    # The note is stored, can be kept, and goes to the agent: never a secret.
    _refuse_secrets([("your note", note)])
    names, references = _answer_attachments(db, v["root_id"], attachments)
    at = time.time()
    data = {"option": option, "note": note, "at": at, "rev": rev}
    if picks:
        data["picks"] = picks
    if names:
        data["attachments"] = names
    record = json.dumps(data)
    binding = None
    with db.tx() as c:
        # Read with the claim: a repeated publish can link this revision to its question asked again.
        v = get(db, v["id"])
        cur = c.execute("UPDATE visuals SET answer=?, read_rev=MAX(read_rev, rev) "
                        "WHERE id=? AND rev=? AND answer IS NULL", (record, v["id"], rev))
        claimed = cur.rowcount == 1
        if claimed:
            binding = inbox_question_binding(db, v)
            if v["kind"] == "visual" and v["question_occurrence"] is None:
                _store_inbox_binding(db, v["id"], rev, binding)
    if not claimed:
        now = get(db, v["id"])
        if now["rev"] != rev:
            raise ServiceError("stale", f"the visual has a newer revision (r{now['rev']}); answer that one",
                               409, rev=now["rev"])
        raise ServiceError("answered", "this revision is already answered", 409)
    message = f"The person answered visual {v['id']} (r{rev})"
    message += f": option {option}." if option is not None else ":"
    kept = [o["label"] for o in v["options"] or [] if o["id"] == option]   # their answer, readable without the visual
    for group in v["choices"] or []:
        pick = next(o for o in group["options"] if o["id"] == picks[group["id"]])
        message += f"\n{group['question']} ({group['id']}): {pick['id']} · {pick['label']}"
        kept.append(f"{group['question']} {pick['label']}")
    if note:
        message += f"\nTheir note: {note}"
        kept.append(note)
    if references:
        message += "\n" + "\n".join(references)
    occurrence, asker = binding or (None, None)
    try:
        agents.send_answer(db, v["root_id"], message, v["by_agent"], asker, fold_visuals=False)
    except BaseException:
        with db.tx() as c:
            c.execute("UPDATE visuals SET answer=NULL WHERE id=? AND answer=?", (v["id"], record))
            # Keep may have copied the claim while delivery was in flight.
            c.execute("UPDATE kept_visuals SET answer=NULL WHERE id=? AND rev=? AND answer=?",
                      (v["id"], rev, record))
        raise
    with db.tx() as c:
        # Delivered: only now can the answer exempt a goal from planning (until then it may still roll back).
        c.execute("UPDATE visuals SET answer=json_set(answer, '$.delivered', 1) WHERE id=? AND answer=?",
                  (v["id"], record))
        # Only a kept copy of this same revision takes the answer: one whose
        # refresh was refused still shows an earlier revision.
        c.execute("UPDATE kept_visuals SET answer=? WHERE id=? AND rev=?", (record, v["id"], rev))
        if occurrence is not None:
            autopilot.settle_question(db, v["root_id"], occurrence, asked_by=asker,
                                      answer="\n".join(kept), complete=not names)
    settle_offer_for_approval(db, v["root_id"])
    bus.publish(db, "visual.answered", repo_root=v["repo_root"], root_id=v["root_id"], visual=v["id"],
                rev=rev, visual_rev=rev, option=option)
    return get(db, v["id"])


def settle_offer_for_approval(db: DB, root_id: str) -> None:
    """A goal's planning offer opened while its approving answer was still
    being delivered is settled now and its queued tasks released. Only an
    unanswered offer: an accepted one, a plan or a review hold stays. Run
    after an answer is delivered and after an offer is opened, so whichever
    comes second settles it."""
    from brindle import plans, tasks

    ap = db.get_autopilot(root_id)
    if ap is None or not ap.goal or not ap.plan_offer or not ap.plan_offer.startswith(plans.OFFER_OPEN) \
            or not has_approved_design(db, root_id, ap.goal):
        return
    with db.tx() as c:
        settled = c.execute("UPDATE goal_doc_requests SET offer=? WHERE root_id=? AND offer=?",
                            (plans.OFFER_PLANNED, root_id, ap.plan_offer)).rowcount == 1
    if settled:
        bus.publish_agent(db, "autopilot.goal", root_id)
        tasks.on_resumed(db, root_id, why="the person's approval of the design")


def claim_approvals(db: DB, root_id: str, goal: str) -> None:
    """Bind the approving options published before the session had a goal
    (``publish`` leaves their goal unset) to ``goal``, the work that follows
    them. The goal lives on the option, never in the answer, so a claim can't
    disturb an answer being delivered or rolled back. An option already
    bound to another goal stays there."""
    with db.tx() as c:
        for row in c.execute("SELECT id, options FROM visuals WHERE root_id=? AND kind='visual' "
                             "AND options LIKE '%\"approves\"%'", (root_id,)).fetchall():
            options = json.loads(row["options"])
            if any(o.get("approves") and o.get("goal") is None for o in options):
                bound = [{**o, "goal": goal} if o.get("approves") and o.get("goal") is None else o
                         for o in options]
                c.execute("UPDATE visuals SET options=? WHERE id=?", (json.dumps(bound), row["id"]))


def has_approved_design(db: DB, root_id: str, goal: str) -> bool:
    """Whether the person approved a design for ``goal``: chose, on one of
    session ``root_id``'s visuals, an option its publisher marked ``approves``
    while that goal was the work in progress, with no note. A viewed visual,
    a redirect, any other choice, an option bound to another goal, and an
    answer still being delivered (it may roll back) aren't."""
    for row in db.conn.execute("SELECT options, answer FROM visuals WHERE root_id=? AND kind='visual' "
                               "AND answer IS NOT NULL AND options IS NOT NULL", (root_id,)):
        answer = json.loads(row["answer"])
        if answer.get("delivered") and not answer.get("note") and any(o["id"] == answer.get("option") and o.get("approves")
                                          and o.get("goal") == goal for o in json.loads(row["options"])):
            return True
    return False


def _chat_choice(text: str) -> str:
    """``text`` trimmed, case-folded and stripped of punctuation, for comparing a
    chat message with an option exactly."""
    return " ".join(re.findall(r"\w+", text.casefold()))


def _chat_answers(options: list) -> set[str]:
    """The whole chat messages that pick one of ``options``: an option's id,
    "option <id>", or its full label. Nothing shorter or longer counts."""
    answers = set()
    for option in options:
        if oid := _chat_choice(str(option.get("id", ""))):
            answers |= {oid, f"option {oid}"}
        if label := _chat_choice(str(option.get("label", ""))):
            answers.add(label)
    return answers


def answered_in_chat(c, root_id: str, said_at: float, text: str) -> list:
    """Fold only decision revisions already published when this person message was sent,
    and only when the whole message picks one of their options (_chat_answers): a
    sentence that merely mentions an option or the topic leaves them open.

    The chat message itself reaches the supervisor; no option is inferred and
    no extra agent message is needed. Run in the input observation transaction.
    Callers pass only the person's own words, never a brindle delivery.
    """
    rows = c.execute(
        "SELECT id, rev, question, options FROM visuals WHERE root_id=? AND kind='visual' "
        "AND question IS NOT NULL AND options IS NOT NULL AND answer IS NULL "
        "AND dismissed_rev < rev AND updated_at < ?", (root_id, said_at)).fetchall()
    said = _chat_choice(text)
    folded = []
    for row in rows:
        if not said or said not in _chat_answers(json.loads(row["options"])):
            continue
        cur = c.execute(
            "UPDATE visuals SET dismissed_rev=rev, answered_in_chat_rev=rev, read_rev=MAX(read_rev, rev) "
            "WHERE id=? AND rev=? AND answer IS NULL AND dismissed_rev < rev", (row["id"], row["rev"]))
        if cur.rowcount:
            folded.append((row["id"], row["rev"]))
    return folded


def queue_dismissal_notice(db: DB, root_id: str, label: str, *agents_to_tell: str | None) -> list[str]:
    """Queue the dismissal in the transaction that releases the wait."""
    from brindle import identity_lock, view

    _unlocked(root_id)
    text = (f"The person dismissed {label} without answering. "
            "Approval is still required for any action that depends on their answer.")
    recipients = []
    for recipient in dict.fromkeys(db.live_recipient(a) for a in (*agents_to_tell, root_id) if a):
        agent = db.get_agent(recipient)
        if agent is None or agent.status == "done" or view.past_worker(agent):
            continue
        identity_lock.ensure(agent)
        db.enqueue(recipient, text, None)
        recipients.append(recipient)
    return recipients


def flush_dismissal_notices(db: DB, recipients: list[str]) -> None:
    from brindle import agents

    for recipient in recipients:
        try:
            agents.flush(db, recipient)
        except Exception:  # noqa: BLE001 - already durably queued
            log.debug("couldn't dispatch dismissal notice to %s", recipient)


def dismiss_choice_revision(db: DB, visual: dict) -> list[str] | None:
    """In the caller's transaction, dismiss a choice and release its matching wait."""
    from brindle import autopilot

    root_id, vid, rev = visual["root_id"], visual["id"], visual["rev"]
    # As it is now: a repeated publish can link this revision to its question asked again.
    binding = inbox_question_binding(db, get(db, vid))
    cur = db.conn.execute("UPDATE visuals SET dismissed_rev=rev, read_rev=MAX(read_rev, rev) "
                          "WHERE id=? AND rev=? AND answer IS NULL AND dismissed_rev < rev", (vid, rev))
    if not cur.rowcount:
        return None
    asker = binding[1] if binding else None
    recipients = queue_dismissal_notice(db, root_id, f"visual {vid} (r{rev})", asker, visual["by_agent"])
    if binding:
        autopilot.settle_question(db, root_id, binding[0], dismissed=True, asked_by=asker)
    return recipients


def finish_choice_dismissal(db: DB, visual: dict, recipients: list[str]) -> None:
    flush_dismissal_notices(db, recipients)
    bus.publish(db, "visual.dismissed", repo_root=visual["repo_root"], root_id=visual["root_id"], visual=visual["id"],
                rev=visual["rev"], visual_rev=visual["rev"])


def dismiss(db: DB, visual_id: str, rev: Any) -> dict:
    """The person doesn't want to answer the revision on their screen. It
    leaves the Inbox, stays viewable, and the agent is told so it stops
    waiting. Claimed in the row first, so a repeat, or a revision that was
    answered, changes nothing and tells the agent nothing. A newer revision
    asks again."""
    v = get(db, visual_id)
    _unlocked(v["root_id"])
    if not v["options"] and not v["choices"]:
        raise ServiceError("invalid", "this visual asks nothing to dismiss", 400)
    if not isinstance(rev, int) or isinstance(rev, bool):
        raise ServiceError("invalid", "rev (the revision on screen) is required", 400)
    if rev != v["rev"]:
        raise ServiceError("stale", f"the visual has a newer revision (r{v['rev']}); dismiss that one", 409,
                           rev=v["rev"])
    with db.tx():
        recipients = dismiss_choice_revision(db, v)
    if recipients is not None:
        finish_choice_dismissal(db, v, recipients)
    return get(db, v["id"])


def inbox_pending(db: DB, repo_root: str | None) -> list[dict]:
    """Visuals needing attention, oldest first, for the Inbox.

    Questions stay until answered even after being read. A visual without
    answer options is a notice: each published revision stays until read.
    """
    if not enabled():
        return []
    # Keep a bound visual in place while its answer is claimed and being sent, so the fallback cannot flash back.
    sql = (f"SELECT {_VISUAL_FIELDS}, p.state AS plan_state {_VISUALS_WITH_QUESTION}"
           " LEFT JOIN plans p ON p.id=v.id AND v.kind='plan' WHERE ("
           "((v.options IS NOT NULL OR v.choices IS NOT NULL) AND v.dismissed_rev < v.rev"
           " AND (v.answer IS NULL OR (b.occurrence <> '' AND json_extract(v.answer, '$.delivered') IS NULL))) OR "
           "(v.options IS NULL AND v.choices IS NULL AND v.read_rev < v.rev))"
           " AND (v.kind <> 'plan' OR (EXISTS (SELECT 1 FROM agents a WHERE a.id=v.root_id"
           " AND a.dismissed_at IS NULL AND a.status <> 'done')"
           " AND p.state IN ('open','redirected','writing')))")
    args = []
    if repo_root is not None:
        sql += f" AND {paths.sql_same('v.repo_root')}"
        args.append(paths.sql_arg(repo_root))
    return [_decode(r) for r in db.conn.execute(sql + " ORDER BY v.created_at, v.id", args)]


# -- keeping --------------------------------------------------------------------------


def _session_name(db: DB, root_id: str) -> str:
    root = db.get_agent(root_id)
    ap = db.get_autopilot(root_id)
    return (root.name if root and root.name else None) or (ap.goal if ap and ap.goal else None) or root_id


def _current_page(db: DB, v: dict) -> tuple[int, str]:
    """What Keep copies. A plan's text also changes without a new page here (the
    person's edits, a teammate's, a restore), so its page is made from the plan."""
    rev = v["rev"]
    if v["kind"] == "plan":
        from brindle import plan_docs, plans

        p = plans._row(db, v["id"])
        rev = p["rev"]
        if rev:        # 0: still being written, so only its placeholder page exists
            return rev, plans._page(v["title"], plan_docs.current(db, p)["markdown"])
    return rev, page(db, v["id"], str(v["rev"])).read_text(encoding="utf-8")


def _version_payload(before: str | None, after: str) -> str:
    """A full first version, then only changed spans from the previous saved text."""
    if before is None:
        return after
    changes = [[a, b, after[x:y]] for tag, a, b, x, y in textdiff.opcodes(before, after) if tag != "equal"]
    return json.dumps(changes, ensure_ascii=False, separators=(",", ":"))


def _saved_texts(rows):
    value = None
    for row in rows:
        if not row["saved"]:
            continue
        if value is None:
            value = row["payload"]
        else:
            changes = json.loads(row["payload"])
            out, at = [], 0
            for start, end, replacement in changes:
                out.append(value[at:start])
                out.append(replacement)
                at = end
            out.append(value[at:])
            value = "".join(out)
        if hashlib.sha256(value.encode("utf-8")).hexdigest() != row["checksum"]:
            raise RuntimeError("kept visual version checksum mismatch")
        yield value


def _unarchived_revisions(db: DB, v: dict, current_rev: int) -> bool:
    """Whether a source page still available has no saved or refused archive row."""
    if v["kind"] == "plan":
        from brindle import plan_docs

        plan = {"id": v["id"], "rev": current_rev}
        revisions = [r["rev"] for r in plan_docs._history(db, plan, numbers_only=True) if r["rev"]]
    else:
        revisions = [rev for rev in range(1, v["rev"] + 1)
                     if page_path(v["repo_root"], v["root_id"], v["id"], rev).is_file()]
    if not revisions:
        return False
    archived = {row[0] for row in db.conn.execute(
        "SELECT rev FROM kept_visual_versions WHERE visual_id=?", (v["id"],))}
    return any(rev not in archived for rev in revisions)


def _prune_source_revisions_locked(db: DB, v: dict) -> None:
    """Prune existing source files outside the retention window under the kept mutation lock."""
    last_old = v["rev"] - KEEP_REVISIONS
    if last_old < 1:
        return
    try:
        is_kept = db.conn.execute("SELECT 1 FROM kept_visuals WHERE id=?", (v["id"],)).fetchone() is not None
        if is_kept:
            archived = {row[0] for row in db.conn.execute(
                "SELECT rev FROM kept_visual_versions WHERE visual_id=? AND rev<=?", (v["id"], last_old))}
        else:
            archived = None
        directory = page_path(v["repo_root"], v["root_id"], v["id"], 1).parent
        for source in directory.glob("r*.html"):
            match = re.fullmatch(r"r([1-9][0-9]*)\.html", source.name)
            if match is None:
                continue
            rev = int(match[1])
            if rev <= last_old and (archived is None or rev in archived):
                source.unlink(missing_ok=True)
    except Exception:  # the kept rows already committed; a later pass can prune the backlog
        log.warning("brindle: couldn't prune old revisions for %s", v["id"], exc_info=True)


def _save_kept_versions(db: DB, v: dict, current_rev: int,
                        bookmark: tuple[int, bytes, float] | None) -> bool:
    """Archive available revisions and the old bookmark, refusing each secret-bearing page."""
    c = db.conn
    rows = c.execute("SELECT rev, saved, checksum, payload FROM kept_visual_versions WHERE visual_id=? ORDER BY rev",
                     (v["id"],)).fetchall()
    existing = {row["rev"]: row["saved"] for row in rows}
    revisions = {}
    if v["kind"] == "plan":
        from brindle import plan_docs, plans

        for r in plan_docs._history(db, {"id": v["id"], "rev": current_rev}):
            if r["rev"] and r["rev"] not in existing:
                title = r["title"] if r["title"] is not None else v["title"]
                revisions[r["rev"]] = (r["author"], plans._page(title, r["markdown"]), r["created_at"])
        # A legacy bookmark may be the only record of the page before a live draft edit.
        if bookmark is not None and bookmark[0] not in existing and bookmark[0] not in revisions:
            rev, content, at = bookmark
            revisions[rev] = (None, content.decode("utf-8"), at)
    else:
        for rev in range(1, v["rev"] + 1):
            source = page_path(v["repo_root"], v["root_id"], v["id"], rev)
            if rev not in existing and source.is_file():
                author = v["by_agent"] if rev == v["rev"] else None
                revisions[rev] = (author, source.read_text(encoding="utf-8"), source.stat().st_mtime)
        # HTML uses the card revision. Plans have their own revision numbers and stored text.
        if bookmark is not None and bookmark[0] not in existing:
            rev, content, at = bookmark
            text = content.decode("utf-8")
            author, source_text, source_at = revisions.get(rev, (None, None, None))
            revisions[rev] = (author, text, source_at if text == source_text else at)

    if not revisions:
        return False
    saved_texts = _saved_texts(rows)
    previous = None
    rebase = False
    for rev in sorted(revisions.keys() | existing.keys()):
        if rev in existing:
            if existing[rev]:
                content = next(saved_texts)
                if rebase:
                    # This delta used the old predecessor. Later deltas still have theirs.
                    c.execute("UPDATE kept_visual_versions SET payload=? WHERE visual_id=? AND rev=?",
                              (_version_payload(previous, content), v["id"], rev))
                previous, rebase = content, False
            continue
        author, content, at = revisions[rev]
        refused = secret_finding(content, "the page") is not None
        checksum = hashlib.sha256(content.encode("utf-8")).hexdigest() if not refused else None
        payload = _version_payload(previous, content) if not refused else None
        c.execute("INSERT INTO kept_visual_versions (visual_id, rev, at, by, saved, checksum, payload)"
                  " VALUES (?,?,?,?,?,?,?)", (v["id"], rev, at, author, int(not refused), checksum, payload))
        if not refused:
            previous, rebase = content, True
    return True


def _kept_copy_changed(had, v: dict, rev: int, answer: str | None, old_page: bytes | None, data: bytes) -> bool:
    return (had is None or (had["title"], had["rev"], had["answer"]) != (v["title"], rev, answer)
            or old_page != data)


def _kept_stage(path: Path, checksum: str) -> Path:
    return path.with_name(f"{path.name}.stage-{checksum}")


def _kept_stage_checksum(db: DB, visual_id: str) -> str | None:
    row = db.conn.execute("SELECT checksum FROM kept_visual_stages WHERE visual_id=?", (visual_id,)).fetchone()
    return row[0] if row else None


def _kept_final_bytes(path: Path, checksum: str | None) -> bytes:
    data = path.read_bytes()
    # A move can finish before the stage row is cleared. Verify the final file
    # when a stage was expected, since it may still be the previous bookmark.
    if checksum is not None and hashlib.sha256(data).hexdigest() != checksum:
        raise FileNotFoundError(path)
    return data


def _kept_current_bytes(path: Path, checksum: str | None) -> bytes:
    if checksum is not None:
        try:
            return _kept_stage(path, checksum).read_bytes()
        except FileNotFoundError:
            pass
    return _kept_final_bytes(path, checksum)


def _kept_current_path(path: Path, checksum: str | None) -> Path:
    if checksum is not None:
        staged = _kept_stage(path, checksum)
        if staged.is_file():
            return staged
        _kept_final_bytes(path, checksum)
    return path


def _kept_stages(path: Path) -> Iterator[Path]:
    yield from path.parent.glob(f"{path.name}.stage-*")
    yield from path.parent.glob(f".{path.name}.stage-*.tmp")


def _remove_kept_stages(path: Path, selected: Path | None) -> None:
    for staged in _kept_stages(path):
        if staged != selected:
            staged.unlink(missing_ok=True)


def _finish_kept_page(db: DB, visual_id: str, path: Path, checksum: str | None) -> None:
    """Resolve a committed stage and discard orphaned files under the mutation lock."""
    selected = _kept_stage(path, checksum) if checksum is not None else None
    try:
        _remove_kept_stages(path, selected)
        if checksum is not None:
            current = _kept_current_path(path, checksum)
            if current != path:
                current.replace(path)
            db.conn.execute("DELETE FROM kept_visual_stages WHERE visual_id=?", (visual_id,))
    except (OSError, sqlite3.OperationalError) as exc:
        if isinstance(exc, sqlite3.OperationalError) and getattr(exc, "sqlite_errorcode", 0) & 0xff not in (
                sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        # The committed page is readable while a file or the database is busy.
        log.debug("brindle: couldn't finish the kept file for %s", visual_id, exc_info=True)


def refresh_kept(db: DB, visual_id: str) -> None:
    """Bring a kept copy up to the visual's current content; one that isn't
    kept is left alone. Called once a change is saved, which a copy that can't
    be written must not undo: the earlier copy stays, and :func:`refresh_stale_kept` tries again."""
    try:
        if db.conn.execute("SELECT 1 FROM kept_visuals WHERE id=?", (visual_id,)).fetchone() is not None:
            keep(db, visual_id, refresh=True)
        else:
            with kept_mutation_lock(db, visual_id):
                v = get(db, visual_id)
                path = kept_path(v["repo_root"], visual_id)
                if path.parent.is_dir() and db.conn.execute(
                        "SELECT 1 FROM kept_visuals WHERE id=?", (visual_id,)).fetchone() is None:
                    # A first Keep may have been interrupted before inserting its bookmark.
                    _finish_kept_page(db, visual_id, path, None)
                _prune_source_revisions_locked(db, v)
    except Exception:  # noqa: BLE001 - see above
        log.warning("brindle: couldn't update the kept copy of %s", visual_id, exc_info=True)


def refresh_stale_kept(db: DB) -> None:
    """Bring every kept copy that is behind up to date, for the daemon's background pass:
    text typed in a plan's live draft (too often to copy at each keystroke), a draft
    discarded, an as-built version, and a copy an earlier refresh couldn't write."""
    for row in db.conn.execute("SELECT k.*, s.checksum AS stage_checksum FROM kept_visuals k JOIN visuals v ON v.id=k.id"
                               " LEFT JOIN kept_visual_stages s ON s.visual_id=k.id").fetchall():
        try:
            path = kept_path(row["repo"], row["id"])
            if row["stage_checksum"] is not None or next(_kept_stages(path), None) is not None:
                keep(db, row["id"], refresh=True)
                continue
            v = get(db, row["id"])
            rev, html = _current_page(db, v)
            data = html.encode("utf-8")
            answer = json.dumps(v["answer"]) if v["answer"] else None
            old_page = path.read_bytes() if path.is_file() else None
            changed = _kept_copy_changed(row, v, rev, answer, old_page, data)
            if ((changed and row["refused_checksum"] != hashlib.sha256(data).hexdigest())
                    or _unarchived_revisions(db, v, rev)):
                keep(db, row["id"], refresh=True)
            else:
                with kept_mutation_lock(db, row["id"]):
                    _prune_source_revisions_locked(db, v)       # what an earlier pass couldn't delete
        except Exception:  # noqa: BLE001 - one copy's failure doesn't stop the rest; the next pass tries again
            log.debug("brindle: couldn't update the kept copy of %s", row["id"], exc_info=True)

    for row in db.conn.execute("SELECT visual_id FROM pending_visual_removals").fetchall():
        try:
            _finish_pending_removal(db, row[0])
        except Exception:
            log.warning("brindle: couldn't finish removing visual %s", row[0], exc_info=True)


def keep(db: DB, visual_id: str, *, refresh: bool = False) -> dict:
    """Keep or refresh a page while serializing file changes with Unkeep."""
    with kept_mutation_lock(db, visual_id):
        result = _keep_locked(db, visual_id, refresh=refresh)
        row = db.conn.execute("SELECT k.repo, s.checksum FROM kept_visuals k LEFT JOIN kept_visual_stages s"
                              " ON s.visual_id=k.id WHERE k.id=?", (visual_id,)).fetchone()
        if row is not None and (not refresh or Path(row["repo"]).is_dir()):
            _finish_kept_page(db, visual_id, kept_path(row["repo"], visual_id), row["checksum"])
        _prune_source_revisions_locked(db, result)
        return result


def _keep_locked(db: DB, visual_id: str, *, refresh: bool = False) -> dict:
    """Copy the visual's current content to the kept store. ``refresh``: only
    if it is still kept, so an Unkeep meanwhile stands, and its repo's folder is
    still there, so a project the person deleted or moved isn't made again. One
    that already matches is left as it is: a comment on a plan changes no text."""
    old_page = None
    old_stat = None
    with db.tx() as c:
        v = get(db, visual_id)
        _unlocked(v["root_id"])
        had = c.execute("SELECT * FROM kept_visuals WHERE id=?", (v["id"],)).fetchone()
        if refresh and (had is None or not Path(had["repo"]).is_dir()):
            return v
        repo = had["repo"] if had else v["repo_root"]
        rev, html = _current_page(db, v)
        data = html.encode("utf-8")
        answer = json.dumps(v["answer"]) if v["answer"] else None
        path = kept_path(repo, v["id"])
        if had is not None:
            try:
                current = _kept_current_path(path, _kept_stage_checksum(db, visual_id))
                with current.open("rb") as source:
                    old_page = source.read()
                    old_stat = os.fstat(source.fileno())
            except FileNotFoundError:
                pass
        copy_changed = _kept_copy_changed(had, v, rev, answer, old_page, data)
        checksum = hashlib.sha256(data).hexdigest()
        already_refused = refresh and had["refused_checksum"] == checksum
        if (refresh and (not copy_changed or already_refused)
                and not _unarchived_revisions(db, v, rev)):
            return v
        name = _session_name(db, v["root_id"])
        if not refresh:
            _refuse_secrets([("the page", html)])
        _refuse_secrets([("the title", v["title"]),
                         ("the answer's note", (v["answer"] or {}).get("note")), ("the session's name", name)])
        refused_page = refresh and (already_refused or secret_finding(html, "the page") is not None)
        now = time.time()
        if had is None:
            c.execute("INSERT INTO kept_visuals (id, title, from_session, from_session_name, repo, rev, answer,"
                      " kept_at) VALUES (?,?,?,?,?,?,?,?)",
                      (v["id"], v["title"], v["root_id"], name, repo, rev, answer, now))
        # Revision zero is a plan's writing placeholder and has no archive entry.
        bookmark = None
        if had is not None and had["rev"] > 0 and old_stat is not None:
            bookmark = (had["rev"], old_page, old_stat.st_mtime)
        archive_changed = _save_kept_versions(db, v, rev, bookmark)
        if refused_page and not already_refused:
            # Match the attempted page by content: a live draft can change at the same revision.
            c.execute("UPDATE kept_visuals SET refused_checksum=? WHERE id=?", (checksum, v["id"]))
        if not refused_page and old_page != data:
            _private_dir(kept_root(repo).parent)
            # Commit the selector with the bookmark before replacing the final file.
            _write_atomic(_kept_stage(path, checksum), data)
            c.execute("INSERT INTO kept_visual_stages (visual_id, checksum) VALUES (?,?)"
                      " ON CONFLICT(visual_id) DO UPDATE SET checksum=excluded.checksum", (visual_id, checksum))
        if not refused_page and copy_changed and had is not None:
            c.execute("UPDATE kept_visuals SET title=?, rev=?, answer=?, refused_checksum=NULL WHERE id=?",
                      (v["title"], rev, answer, v["id"]))
        changed = archive_changed or (not refused_page and copy_changed)
        if changed:
            c.execute("UPDATE visuals SET kept_at=COALESCE(kept_at, ?) WHERE id=?", (now, v["id"]))
    if changed:
        bus.publish(db, "visual.kept", repo_root=v["repo_root"], root_id=v["root_id"], visual=v["id"], kept=True)
    return get(db, v["id"])


def unkeep(db: DB, visual_id: str) -> dict:
    with kept_mutation_lock(db, visual_id):
        return _unkeep_locked(db, visual_id)


def _unkeep_locked(db: DB, visual_id: str) -> dict:
    v = get(db, visual_id)
    _unlocked(v["root_id"])
    with db.tx() as c:
        checksum = _kept_stage_checksum(db, visual_id)
        had = c.execute("DELETE FROM kept_visuals WHERE id=? RETURNING repo", (v["id"],)).fetchone()
        c.execute("UPDATE visuals SET kept_at=NULL WHERE id=?", (v["id"],))
        _remove_kept_files(had["repo"] if had else v["repo_root"], v["id"], checksum)
    bus.publish(db, "visual.kept", repo_root=v["repo_root"], root_id=v["root_id"], visual=v["id"], kept=False)
    return get(db, v["id"])


def kept(db: DB, repo: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM kept_visuals", []
    if repo is not None:
        sql += f" WHERE {paths.sql_same('repo')}"
        args.append(paths.sql_arg(repo))
    return [dict(r) for r in db.conn.execute(sql + " ORDER BY kept_at DESC, id DESC", args)]


def get_kept(db: DB, kept_id: str) -> dict:
    row = None
    if isinstance(kept_id, str) and ID.fullmatch(kept_id):
        row = db.conn.execute("SELECT * FROM kept_visuals WHERE id=?", (kept_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", "no such kept visual", 404)
    return dict(row)


def kept_to_dto(k: dict) -> dict:
    from brindle.service.dto import KeptVisualDTO

    answer = json.loads(k["answer"]) if k["answer"] else None
    return KeptVisualDTO(
        id=k["id"], title=k["title"], from_session_name=k["from_session_name"], repo=k["repo"],
        answer={key: answer[key] for key in ("option", "note", "at", "attachments", "picks") if key in answer} if answer else None,
        kept_at=k["kept_at"],
    ).to_json()


def kept_versions(db: DB, kept_id: str) -> list[dict]:
    return kept_history(db, kept_id)["versions"]


def _read_kept(db: DB, kept_id: str, load: Callable[[], _KeptRead]) -> _KeptRead:
    # The mutation lock can be held across a Library deletion. Only wait for
    # it if a commit could have changed the bookmark while we read the file.
    version = db.conn.execute("PRAGMA data_version").fetchone()[0]
    try:
        result = load()
    except ServiceError:
        if version == db.conn.execute("PRAGMA data_version").fetchone()[0]:
            raise
    else:
        if version == db.conn.execute("PRAGMA data_version").fetchone()[0]:
            return result
    with kept_mutation_lock(db, kept_id, reading=True):
        return load()


def kept_history(db: DB, kept_id: str) -> dict:
    if not isinstance(kept_id, str) or not ID.fullmatch(kept_id):
        raise ServiceError("not_found", "no such kept visual", 404)
    return _read_kept(db, kept_id, lambda: _kept_history(db, kept_id))


def _kept_history(db: DB, kept_id: str) -> dict:
    rows = db.conn.execute(
        "SELECT k.rev AS kept_rev, k.repo, v.rev, v.at, v.by, v.saved, v.checksum, s.checksum AS stage_checksum"
        " FROM kept_visuals k LEFT JOIN kept_visual_stages s ON s.visual_id=k.id"
        " LEFT JOIN kept_visual_versions v ON v.visual_id=k.id WHERE k.id=? ORDER BY v.rev DESC",
        (kept_id,)).fetchall()
    if not rows:
        raise ServiceError("not_found", "no such kept visual", 404)
    versions = []
    current_rev = None
    for row in rows:
        if row["rev"] is None:
            continue
        saved = bool(row["saved"])
        versions.append(dict(rev=row["rev"], at=row["at"], by=row["by"], saved=saved))
        if saved and row["rev"] == row["kept_rev"]:
            # A live draft can change what Keep displays without changing the plan revision.
            # A missing or unreadable copy still leaves the archived rows available.
            try:
                data = _kept_current_bytes(kept_path(row["repo"], kept_id), row["stage_checksum"])
            except OSError:
                continue
            if hashlib.sha256(data).hexdigest() == row["checksum"]:
                current_rev = row["rev"]
    return {"current_rev": current_rev, "versions": versions}


def kept_page(db: DB, kept_id: str, rev: int | None = None, *, read: bool = False) -> Path | bytes:
    if rev is not None:
        get_kept(db, kept_id)
        rows = db.conn.execute("SELECT rev, saved, checksum, payload FROM kept_visual_versions"
                               " WHERE visual_id=? AND rev<=? ORDER BY rev", (kept_id, rev)).fetchall()
        if not rows or rows[-1]["rev"] != rev or not rows[-1]["saved"]:
            raise ServiceError("not_found", "no such saved kept version", 404)
        value = None
        for value in _saved_texts(rows):
            pass
        if value is None:
            raise ServiceError("not_found", "no such saved kept version", 404)
        return value.encode("utf-8")
    def current_page() -> Path | bytes:
        k = get_kept(db, kept_id)
        path = kept_path(k["repo"], kept_id)
        checksum = _kept_stage_checksum(db, kept_id)
        try:
            if read:
                return _kept_current_bytes(path, checksum)
            path = _kept_current_path(path, checksum)
            if path.is_file():
                return path
        except FileNotFoundError:
            pass
        raise ServiceError("not_found", "the kept page is gone", 404)

    if read:
        return _read_kept(db, kept_id, current_page)
    with kept_mutation_lock(db, kept_id, reading=True):
        return current_page()


# -- a session going -------------------------------------------------------------------


def _remove_kept_files(repo: str, visual_id: str, checksum: str | None = None) -> None:
    path = kept_path(repo, visual_id)
    selected = _kept_stage(path, checksum) if checksum is not None else None
    _remove_kept_stages(path, selected)
    path.unlink(missing_ok=True)
    # Leave a committed stage available if Windows refuses to remove the final file.
    if selected is not None:
        selected.unlink(missing_ok=True)


def remove_visual_files(visual: dict, kept_repo: str | None) -> None:
    """Remove a visual's revision pages and any bookmark being deleted with it."""
    directory = page_path(visual["repo_root"], visual["root_id"], visual["id"], 1).parent
    if not directory.parent.is_symlink():
        if directory.is_symlink():
            directory.unlink()
        elif directory.exists():
            shutil.rmtree(directory)
    if kept_repo is not None:
        _remove_kept_files(kept_repo, visual["id"])


def _plan_visual_links(c, plan_id: str | None = None, *, kept_only: bool = False,
                       wanted: set[str] | None = None,
                       excluding_plan_id: str | None = None) -> dict[str, set[str]]:
    from brindle.plans import ENDED_SESSION_SQL

    # Include written plans from other sessions, which can link to this one's
    # visuals. The plans row also covers older plans with no revision history.
    session = " LEFT JOIN agents a ON a.id=p.root_id" if kept_only else ""
    ended = f" AND {ENDED_SESSION_SQL}" if kept_only else ""
    rows = c.execute(
        f"WITH written AS (SELECT p.* FROM plans p{session}"
        f" WHERE p.rev>0 AND (:plan_id IS NULL OR p.id=:plan_id)"
        " AND (:excluded_plan_id IS NULL OR p.id<>:excluded_plan_id)" f"{ended})"
        " SELECT id, markdown, decisions, split, ask, NULL, NULL, NULL FROM written"
        " UNION ALL SELECT r.plan_id, r.markdown, r.decisions, r.split, r.ask, r.title, r.lede, r.sections"
        " FROM plan_revisions r JOIN written p ON p.id=r.plan_id",
        {"plan_id": plan_id, "excluded_plan_id": excluding_plan_id})
    links: dict[str, set[str]] = {}
    for source_id, *fields in rows:
        for text in fields:
            for vid in _PLAN_VISUAL_LINK.findall(text or ""):
                if wanted is None or vid in wanted:
                    links.setdefault(vid, set()).add(source_id)
    return links


def plan_visual_links(c, plan_id: str | None = None) -> set[str]:
    return set(_plan_visual_links(c, plan_id))


def plan_visual_deletion_candidates(c, plan: dict, links: set[str] | None = None) -> set[str]:
    """Visual rows a kept-plan deletion will remove, including linked visuals no longer in use."""
    links = plan_visual_links(c, plan["id"]) if links is None else links
    other_links = set(_plan_visual_links(c, excluding_plan_id=plan["id"]))
    unused = links - other_links
    rows = c.execute(
        "SELECT id FROM visuals WHERE id=? OR (id IN (SELECT value FROM json_each(?))"
        " AND kind<>'plan' AND NOT EXISTS (SELECT 1 FROM agents a WHERE a.id=visuals.root_id))",
        (plan["id"], json.dumps(list(unused))),
    )
    return {row[0] for row in rows}


def plan_visual_deletion_lock_ids(c, plan_id: str) -> set[str]:
    """Existing rows to lock before a plan's Library copy is deleted."""
    possible = plan_visual_links(c, plan_id) | {plan_id}
    if not possible:
        return set()
    rows = c.execute("SELECT id FROM visuals WHERE id IN (SELECT value FROM json_each(?))",
                     (json.dumps(list(possible)),))
    return {row[0] for row in rows}


def hidden_kept_visuals(db: DB, visual_ids: list[str]) -> set[str]:
    """Apply kept-plan visibility to plans and linked visuals from ended sessions."""
    from brindle import plans

    if not visual_ids:
        return set()
    rows = db.conn.execute(
        "SELECT ids.value AS id, p.id IS NOT NULL AS is_plan FROM json_each(?) ids"
        " LEFT JOIN plans p ON p.id=ids.value LEFT JOIN visuals v ON v.id=ids.value"
        " LEFT JOIN agents a ON a.id=COALESCE(p.root_id, v.root_id)"
        f" WHERE (p.id IS NOT NULL OR v.kind<>'plan') AND {plans.ENDED_SESSION_SQL}",
        (json.dumps(visual_ids),)).fetchall()
    ended_visuals = {r["id"] for r in rows if not r["is_plan"]}
    links = _plan_visual_links(db.conn, kept_only=True, wanted=ended_visuals) if ended_visuals else {}
    plan_ids = {r["id"] for r in rows if r["is_plan"]}
    for sources in links.values():
        plan_ids.update(sources)
    if not plan_ids:
        return set()
    hidden = plans.hidden_kept_plans(db, list(plan_ids))
    # A linked page can be opened from any kept plan the caller can read.
    return hidden.intersection(visual_ids) | {vid for vid, sources in links.items() if sources <= hidden}


def require_kept_visual_owner(db: DB, visual_id: str) -> None:
    if visual_id in hidden_kept_visuals(db, [visual_id]):
        raise ServiceError("not_found", "no such visual", 404)


def _session_owner(db: DB, root_id: str | None) -> str | None:
    """The account session ``root_id`` is recorded under; None when that isn't known.
    A removed session's is kept (removed_session_accounts); one removed before that was kept is named
    only by the plans it left."""
    row = db.conn.execute("SELECT s.owner FROM agents a LEFT JOIN supervisor_accounts s ON s.agent_id=a.id"
                          " WHERE a.id=?", (root_id,)).fetchone()
    if row is not None:
        return row["owner"]
    row = db.conn.execute("SELECT owner FROM removed_session_accounts WHERE agent_id=?", (root_id,)).fetchone()
    if row is not None:
        return row["owner"]
    owners = db.conn.execute("SELECT DISTINCT owner FROM plans WHERE root_id=? AND rev>0", (root_id,)).fetchall()
    return owners[0]["owner"] if len(owners) == 1 else None


def linked(db: DB, visual_id: str, source_root: str | None) -> dict:
    """The visual a link in session ``source_root`` names, wherever on this machine it was published.
    Both sessions must be recorded under the account signed in now, and neither locked to another
    identity. Every refusal is the same 404, so it never says whether the visual exists."""
    from brindle.pro import shared_docs

    account = shared_docs.account()
    try:
        v = get(db, visual_id)
        roots = (source_root, v["root_id"])
        if account and all(_session_owner(db, root) == account for root in roots):
            for root in roots:
                _unlocked(root)
            require_kept_visual_owner(db, visual_id)
            return v
    except ServiceError as e:
        if e.http_status not in (403, 404):
            raise
    raise ServiceError("not_found", "this visual isn't available", 404)


def _defer_unarchived(db: DB, visual_id: str) -> bool:
    """Under the deletion transaction, protect every source still needed by the bookmark."""
    row = db.conn.execute(
        "SELECT v.*, COALESCE(p.rev, v.rev) AS current_rev FROM visuals v"
        " JOIN kept_visuals k ON k.id=v.id LEFT JOIN plans p ON p.id=v.id WHERE v.id=?",
        (visual_id,)).fetchone()
    if row is None:
        return False
    try:
        if not _unarchived_revisions(db, row, row["current_rev"]):
            return False
    except OSError:
        log.warning("brindle: couldn't inspect revisions for %s", visual_id, exc_info=True)
    db.conn.execute("INSERT OR IGNORE INTO pending_visual_removals VALUES (?)", (visual_id,))
    return True


def _finish_pending_removal(db: DB, visual_id: str) -> None:
    from brindle import plan_docs

    with kept_mutation_lock(db, visual_id):
        with db.tx() as c:
            row = c.execute("SELECT v.* FROM visuals v JOIN pending_visual_removals d ON d.visual_id=v.id"
                            " WHERE v.id=?", (visual_id,)).fetchone()
            if row is None or _defer_unarchived(db, visual_id):
                return
            if visual_id in plan_visual_links(c):
                c.execute("DELETE FROM pending_visual_removals WHERE visual_id=?", (visual_id,))
                return
            # Files first: a removal that fails or is cut short leaves the row for the next pass.
            remove_visual_files(row, None)
            plan = c.execute("DELETE FROM plans WHERE id=? RETURNING id", (visual_id,)).fetchone()
            c.execute("DELETE FROM visuals WHERE id=?", (visual_id,))
            has_bookmark = c.execute("SELECT 1 FROM kept_visuals WHERE id=?", (visual_id,)).fetchone() is not None
        if plan:
            plan_docs.forget_guards(db, [visual_id])
        if not has_bookmark:
            _finish_kept_page(db, visual_id, kept_path(row["repo_root"], visual_id), None)
        bus.publish(db, "visual.removed", repo_root=row["repo_root"], root_id=row["root_id"], visual=visual_id)


def delete_kept_plan_visuals(db: DB, plan: dict, links: set[str]) -> list[tuple[dict, str | None]]:
    """Remove the deleted plan's visual and any visuals retained only by it."""
    c = db.conn
    candidates = plan_visual_deletion_candidates(c, plan, links)
    independent = c.execute("SELECT id FROM kept_visuals WHERE id IN (SELECT value FROM json_each(?))"
                            " AND from_session<>?", (json.dumps(list(candidates)), plan["root_id"]))
    candidates -= {row[0] for row in independent if _defer_unarchived(db, row[0])}
    rows = c.execute("DELETE FROM visuals WHERE id IN (SELECT value FROM json_each(?))"
                     " RETURNING id, root_id, repo_root", (json.dumps(list(candidates)),)).fetchall()
    removed = []
    for row in rows:
        # A bookmark from another session is independent of this plan's archive.
        kept = c.execute("DELETE FROM kept_visuals WHERE id=? AND from_session=? RETURNING repo",
                         (row["id"], plan["root_id"])).fetchone()
        repo = kept["repo"] if kept else None
        if kept is None and c.execute("SELECT 1 FROM kept_visuals WHERE id=?", (row["id"],)).fetchone() is None:
            repo = row["repo_root"]   # An interrupted first Keep can leave a stage without a bookmark.
        removed.append((dict(row), repo))
    return removed


def forget_sessions(db: DB, repo_root: str, root_ids: list[str], *, keep_plans: bool = False) -> None:
    """Remove session visuals and files, leaving kept copies alone. Workspace
    cleanup also keeps written plans and the visuals they link to under their original ids."""
    from brindle import plan_docs

    for root_id in root_ids:
        if not _SEGMENT.fullmatch(root_id or "") or root_id in (".", ".."):
            continue
        bookmarks = ("SELECT v.id FROM visuals v JOIN kept_visuals k ON k.id=v.id"
                     " LEFT JOIN plans p ON p.id=v.id WHERE v.root_id=? AND (NOT ? OR COALESCE(p.rev,0)=0)")
        candidates = {r[0] for r in db.conn.execute(bookmarks, (root_id, keep_plans))}
        if candidates and keep_plans:
            candidates -= plan_visual_links(db.conn)
        for vid in candidates:
            refresh_kept(db, vid)
        with db.tx() as c:
            # Revision zero is an empty writing placeholder. Deleting a written
            # plan would cascade to its revision history and discussion.
            linked = plan_visual_links(c) if keep_plans else set()
            kept = c.execute(bookmarks, (root_id, keep_plans))
            deferred = {r[0] for r in kept if r[0] not in linked and _defer_unarchived(db, r[0])}
            plan_ids = [r["id"] for r in c.execute(
                "DELETE FROM plans WHERE root_id=? AND (NOT ? OR rev=0)"
                " AND id NOT IN (SELECT value FROM json_each(?)) RETURNING id",
                (root_id, keep_plans, json.dumps(list(deferred))))]
            gone = c.execute(
                "DELETE FROM visuals WHERE root_id=? AND id NOT IN (SELECT id FROM plans WHERE root_id=?)"
                " AND id NOT IN (SELECT value FROM json_each(?)) RETURNING id, repo_root,"
                " EXISTS(SELECT 1 FROM kept_visuals k WHERE k.id=visuals.id) AS has_bookmark",
                (root_id, root_id, json.dumps(list(linked | deferred)))).fetchall()
            retained = c.execute(
                "SELECT 1 FROM visuals WHERE root_id=? UNION ALL SELECT 1 FROM plans WHERE root_id=? LIMIT 1",
                (root_id, root_id)).fetchone()

        plan_docs.forget_guards(db, plan_ids)
        directory = store_root(repo_root) / root_id
        if not retained:
            shutil.rmtree(directory, ignore_errors=True)
        elif not directory.is_symlink():
            for row in gone:
                vid = row["id"]
                if ID.fullmatch(vid):
                    shutil.rmtree(directory / vid, ignore_errors=True)
        for row in gone:
            vid = row["id"]
            if not row["has_bookmark"]:
                _finish_kept_page(db, vid, kept_path(row["repo_root"], vid), None)
            bus.publish(db, "visual.removed", repo_root=repo_root, root_id=root_id, visual=vid)
