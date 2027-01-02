"""A planning doc as a design doc for one person:
a series of revisions, comment threads anchored in it, suggestions
and direct edits. brindle.plans keeps what a plan *does* (it holds the
session's assigns until the person approves it); this module keeps what the
person reads and writes on it.

Revisions. Every revision is a ``plan_revisions`` row: its lede (the text
before the first section), its sections, each ``markdown`` or a diagram
(``mermaid`` or ``svg`` source, with an optional caption), its decisions and
its split. The supervisor's proposals are revisions; so is each change the
person makes (a direct edit, or a suggestion they accept). The ``plans`` row
holds the current one, as before, so everything that reads a plan's
markdown, decisions or split keeps working. A plan from before revisions
were kept has no row: its current revision is read from the ``plans`` row
(``revision``), so old plans stay readable and editable.

Threads. A comment anchors to a text range of a section (``text``: the
section, the range and the quoted text), a diagram section (``diagram``), a
decision (``decision``, optionally one option) or, as the step-by-step
reader did, a whole section or the ask, lede or split (``section``). Replies
name their thread; a comment is resolved and reopened. A suggestion is a
thread that replaces its anchored text with ``after``; the person, the doc's
author, accepts it (a new revision) or rejects it. Anchors are checked
against the revision they are written on and found again at read time in the
current one (``current``, ``moved`` or, when the text is gone, ``detached``).

Changes are made only while the plan is open: a redirected plan is the
supervisor's to revise, an approved one is building. Comments and votes are
recorded in any state. Request changes carries the open threads the person
wrote since their last verdict, and their edits, to the supervisor.

A shared plan whose Library document has a live draft (this machine holds its
replica, :mod:`brindle.plan_drafts`) is edited there instead: a direct edit or
an accepted suggestion changes the draft's text and makes no revision, so two
people writing at once merge letter by letter. Revisions stay the versions
frozen in the Library (``shared_docs._import``), and only they count for the
build gate. What the person reads, edits and anchors in is the draft's text
(``current``); a text anchor made on it also carries Loro cursors, which follow
the words as others type around them. The supervisor writes there too
(:func:`hand_over`, :func:`supervise`): against the text it was handed, so
what others typed since stays, and a change to words they changed meanwhile
becomes its suggestion."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Callable, NamedTuple
from uuid import UUID

from brindle import bus, filelock, textdiff, visuals
from brindle.db import DB
from brindle.service.errors import ServiceError

PERSON = "person"
SUPERVISOR = "supervisor"
TEAMMATE = "teammate:"       # + their account: comments and votes pulled from the Library (brindle.pro.shared_docs)
# A new draft opened from a version (plans.start_draft): its revision's source, and the history
# event (key "draft:<rev>") that says who opened it until the draft's first edit stores it.
DRAFT = "draft"
# The history event (key "discard:<next rev>", kind DRAFT, so no timeline lists it) a discarded draft
# leaves: its rev is the one the plan went back to, which the plan's next revision is written from.
DISCARD = "discard"
# A teammate's pick on a decision, on the history (pick_key). One made after they had approved the
# revision ends in ":after": the author's Approvals sheet says so on their row (plans._gate).
PICK = "pick"
AFTER_APPROVAL = ":after"


def pick_key(decision: str, option: str, voter: str, at: float, *, after: bool) -> str:
    return f"{PICK}:{decision}:{option}:{voter}:{at}{AFTER_APPROVAL if after else ''}"
KINDS = ("markdown", "mermaid", "svg")
DIAGRAMS = ("mermaid", "svg")
LEDE = "lede"
MAX_SECTIONS = 60
MAX_SECTION = 64 * 1024      # one section's text or diagram source
MAX_QUOTE = 4000             # the anchored text of a comment or suggestion
MAX_COORD = 1e7              # a diagram pin's x or y, in viewBox units
NODE_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,63}")   # a mermaid node or edge id
MAX_THREADS = 500            # threads and replies on one plan
MAX_SNIPPET = 200            # quoted text in the supervisor's message
CONTEXT = 32                 # text kept either side of an insertion point, to find it again
MAX_BASES = 5                # draft texts handed to the supervisor kept per plan (hand_over)
# The note on the supervisor's suggestion in a live draft: the Library takes
# no supervisor mark on a suggestion, so its text says whose it is.
SUPERVISED = "From the supervisor's revision: these words changed here since it read them."
# Section ids the comment anchors already use for something else.
RESERVED = {"ask", "lede", "split"}
# The design-doc spine: stable section ids, in reading order. The extras are
# kept only when they have something to say; architecture and tech-stack sit
# inside Proposed design, audience right after Context.
SPINE = ("context", "audience", "goals", "proposed-design", "architecture", "tech-stack", "alternatives", "risks",
         "rollout", "open-questions")
EXTRAS = frozenset({"audience", "architecture", "tech-stack"})
OPEN_QUESTIONS = "open-questions"
# What an SVG diagram may hold: drawing elements and presentation attributes
# only. Nothing that runs (scripts, event handlers, animation that can set an
# attribute), styles (CSS can load) or loads (images, links, foreign content).
_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_NS = "http://www.w3.org/1999/xlink"
_SVG_ELEMENTS = frozenset({
    "svg", "g", "defs", "title", "desc", "symbol", "use", "path", "rect", "circle", "ellipse", "line",
    "polyline", "polygon", "text", "tspan", "textPath", "marker", "linearGradient", "radialGradient", "stop",
    "clipPath", "mask", "pattern"})
_SVG_ATTRIBUTES = frozenset({
    "id", "class", "viewBox", "width", "height", "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry",
    "fx", "fy", "d", "points", "pathLength", "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width",
    "stroke-opacity", "stroke-dasharray", "stroke-dashoffset", "stroke-linecap", "stroke-linejoin",
    "stroke-miterlimit", "opacity", "transform", "font-family", "font-size", "font-weight", "font-style",
    "text-anchor", "dominant-baseline", "alignment-baseline", "baseline-shift", "letter-spacing",
    "word-spacing", "dx", "dy", "rotate", "textLength", "lengthAdjust", "preserveAspectRatio", "offset",
    "stop-color", "stop-opacity", "gradientUnits", "gradientTransform", "spreadMethod", "marker-start",
    "marker-mid", "marker-end", "markerWidth", "markerHeight", "markerUnits", "refX", "refY", "orient",
    "clip-path", "clip-rule", "clipPathUnits", "mask", "maskUnits", "maskContentUnits", "patternUnits",
    "patternContentUnits", "patternTransform", "visibility", "display", "version", "role", "aria-label",
    "aria-hidden", "vector-effect", "paint-order", "startOffset", "href"})
# Attribute values a renderer may read as CSS: a strict grammar, so nothing
# can be spelled in a way the check doesn't see. No backslash (CSS escapes),
# no slash (CSS comments), no colon or semicolon; the only functions are
# colours, transforms and url(), and url() names something in the drawing.
_SVG_VALUE = re.compile(r"[A-Za-z0-9#%.,+\-\s()'\"_]*")
_SVG_FUNCTION = re.compile(r"([A-Za-z_-]*)\s*\(")
_SVG_FUNCTIONS = frozenset({"url", "rgb", "rgba", "hsl", "hsla", "matrix", "translate", "scale", "rotate",
                            "skewx", "skewy"})
_SVG_FREE_TEXT = frozenset({"aria-label"})   # read as text, never as CSS


# -- revisions --------------------------------------------------------------------------


def _decode(row) -> dict:
    r = dict(row)
    for key in ("sections", "decisions", "split", "changed"):
        r[key] = json.loads(r[key])
    return r


def from_markdown(markdown: str) -> tuple[str, list[dict]]:
    """A supervisor's markdown as the lede and its ``##`` sections, all markdown."""
    from brindle import plans

    lede, parts = plans.sections(markdown)
    return lede, [{**s, "kind": "markdown", "caption": None} for s in parts]


def render(lede: str, sections: list[dict]) -> str:
    """A revision as one markdown text (the library's copy, and the plans row).
    A lede's leading indentation stays: the person may have made it a code block."""
    out = [lede.lstrip("\n")] if lede and lede.strip() else []
    for s in sections:
        body = s["markdown"] if s["kind"] == "markdown" else f"```{s['kind']}\n{s['markdown']}\n```"
        if s.get("caption"):
            body += f"\n\n*{s['caption']}*"
        out.append(f"## {s['title']}\n\n{body}".rstrip())
    return "\n\n".join(out).rstrip()


def _svg(body: str, where: str) -> None:
    """An SVG diagram is shown in the app: drawing only, nothing that runs or
    loads. It is parsed and every element and attribute checked against an
    allowlist, with values as the renderer reads them (entities decoded):
    a reference (``href``, ``url(...)``) may only name something in the
    drawing itself (``#id``). No DTD, so no entity of our own making."""
    from xml.etree import ElementTree

    refused = ServiceError("invalid", f"{where} must be a plain <svg> drawing: no scripts, styles, "
                           "animation, event handlers or links out", 400)
    if "<!" in body.replace("<!--", "") or "<?" in body:
        raise refused
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        raise refused from None

    def local(name: str, allowed: tuple[str, ...]) -> str | None:
        ns, _, tail = name[1:].partition("}") if name.startswith("{") else ("", "", name)
        return tail if ns in allowed else None

    if local(root.tag, ("", _SVG_NS)) != "svg":
        raise refused
    for el in root.iter():
        tag = local(el.tag, ("", _SVG_NS)) if isinstance(el.tag, str) else None
        if tag not in _SVG_ELEMENTS:
            raise refused
        for name, value in el.attrib.items():
            attr = local(name, ("", _XLINK_NS))
            if attr not in _SVG_ATTRIBUTES or (attr == "href" and not value.strip().startswith("#")):
                raise refused
            if attr not in _SVG_FREE_TEXT and not _svg_value_ok(value):
                raise refused


def _svg_value_ok(value: str) -> bool:
    if not _SVG_VALUE.fullmatch(value):
        return False
    for m in _SVG_FUNCTION.finditer(value):
        name = m.group(1).lower()
        if name not in _SVG_FUNCTIONS:
            return False
        if name == "url" and not value[m.end():].lstrip().lstrip("'\"").startswith("#"):
            return False
    return True


def _body_text(value: Any, name: str, limit: int, required: bool = False) -> str:
    """Text whose whitespace matters (a section's body, an edit's before and after)."""
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ServiceError("invalid", f"{name} must be text", 400)
    if required and not value.strip():
        raise ServiceError("invalid", f"{name} is required", 400)
    if len(value) > limit:
        raise ServiceError("invalid", f"{name} is longer than {limit} characters", 400)
    return value.replace("\r\n", "\n").replace("\r", "\n")


def parse_sections(raw: Any) -> list[dict]:
    """The supervisor's sections: ``{id?, title, kind?, markdown, caption?}``
    each, ``kind`` markdown (the default), mermaid or svg. Ids default to
    s1, s2, ...; give your own to keep comments on a section across revisions."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_SECTIONS:
        raise ServiceError("invalid", f"sections must be a list of 1 to {MAX_SECTIONS}", 400)
    out, seen = [], set()
    for n, s in enumerate(raw, 1):
        if not isinstance(s, dict):
            raise ServiceError("invalid", "each section is {id?, title, kind?, markdown, caption?}", 400)
        sid = s.get("id") or f"s{n}"
        if not isinstance(sid, str) or not visuals.OPTION_ID.fullmatch(sid) or sid in seen or sid in RESERVED:
            raise ServiceError("invalid", "each section needs its own id of 1 to 32 letters, digits, _ or - "
                               "(not ask, lede or split)", 400)
        seen.add(sid)
        kind = s.get("kind") or "markdown"
        if kind not in KINDS:
            raise ServiceError("invalid", f"a section's kind is one of {', '.join(KINDS)}", 400)
        body = _body_text(s.get("markdown"), f"section {sid}", MAX_SECTION, required=kind in DIAGRAMS).strip()
        if kind == "svg":
            _svg(body, f"section {sid}")
        out.append({"id": sid, "title": visuals._text(s.get("title"), "a section's title", visuals.MAX_LABEL, True),
                    "kind": kind, "markdown": body,
                    "caption": visuals._text(s.get("caption"), "a diagram's caption", visuals.MAX_DETAIL)})
    return out


TITLES = {"context": "Context", "audience": "Audience", "goals": "Goals and non-goals",
          "proposed-design": "Proposed design", "architecture": "Architecture", "tech-stack": "Tech stack",
          "alternatives": "Alternatives considered", "risks": "Risks and what's hard to undo",
          "rollout": "Rollout and tasks", "open-questions": "Open questions"}
def _heading(text: str) -> str:
    return re.sub(r"[^a-z ]", "", text.lower().replace("-", " ")).strip()


_HEADINGS = {**{_heading(t): i for i, t in TITLES.items()}, **{_heading(i): i for i in TITLES},
             "goals": "goals", "alternatives": "alternatives", "risks": "risks", "rollout": "rollout"}


def canonical_ids(parts: list[dict], only: set[str]) -> list[dict]:
    """``parts`` with the sections whose ids are in ``only`` renamed to their spine id,
    when their title is a spine heading and no other section has it."""
    taken = {s["id"] for s in parts}
    out = []
    for s in parts:
        key = _HEADINGS.get(_heading(s["title"])) if s["id"] in only else None
        if key and key not in taken:
            taken.add(key)
            s = {**s, "id": key}
        out.append(s)
    return out


def design_doc(parts: list[dict], force: bool = False, map_only: bool = False) -> list[dict]:
    """A proposal as the design-doc spine: sections with a spine id, or
    (markdown headings) a spine title, take the canonical id; every required
    spine section is present, in order. Sections naming none of the spine are
    a free-form doc and stay as written, unless ``force`` (a new plan, or a
    revision of one already on the spine). ``map_only``: just the canonical ids,
    for a doc laid out by a custom template (its headings and order win)."""
    parts = [dict(s) for s in parts]
    taken = {s["id"] for s in parts}
    for s in parts:
        key = _HEADINGS.get(_heading(s["title"]))
        if s["id"] not in SPINE and re.fullmatch(r"s\d+", s["id"]) and key and key not in taken:
            taken.discard(s["id"])
            taken.add(key)
            s["id"] = key
    if map_only or (not force and not any(s["id"] in SPINE for s in parts)):
        return parts
    for sid in SPINE:
        if sid not in EXTRAS and sid not in taken:
            parts.append({"id": sid, "title": TITLES[sid], "kind": "markdown", "markdown": "", "caption": None})
    return _spine(parts)


def empty_extra(s: dict) -> bool:
    """An optional spine extra (by id or heading) with nothing in it."""
    extra = s["id"] in EXTRAS or _HEADINGS.get(_heading(s["title"])) in EXTRAS
    return extra and s["kind"] == "markdown" and not (s["markdown"] or "").strip()


def _spine(parts: list[dict]) -> list[dict]:
    """Spine sections in reading order; an extra with nothing in it is never
    stored, and a spine heading with nothing to say gets one line. Sections
    with other ids keep their place after whatever precedes them."""
    parts = [s for s in parts if s["id"] not in EXTRAS or s["markdown"] or s["kind"] != "markdown"]
    rank, keyed = -1, []
    for n, s in enumerate(parts):
        rank = SPINE.index(s["id"]) if s["id"] in SPINE else rank
        keyed.append((rank, n, s))
    out = [s for _, _, s in sorted(keyed, key=lambda k: k[:2])]
    return [dict(s, markdown="None.") if s["id"] in SPINE and s["kind"] == "markdown" and not s["markdown"] else s
            for s in out]


def insert_revision(c, plan_id: str, rev: int, author: str, source: str, lede: str, sections: list[dict],
                    markdown: str, decisions: list, split: list, ask: str | None, changed: list[str],
                    at: float, *, title: str | None = None) -> None:
    c.execute("INSERT INTO plan_revisions (plan_id, rev, author, source, lede, sections, markdown, decisions,"
              " split, ask, changed, created_at, title) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (plan_id, rev, author, source, lede, json.dumps(sections), markdown, json.dumps(decisions),
               json.dumps(split), ask, json.dumps(changed), at, title))
    from brindle import plans
    from brindle.pro import shared_docs

    shared_docs.clear_refusal(c, plan_id)       # a new revision is a new text for the Library to judge

    plans.withdraw_signoffs(c, plan_id, f"Your held approval was withdrawn. Read revision {rev} before approving.")


def _current_visual_title(db: DB, plan_id: str, rev: int) -> str | None:
    # Match the revision in the same read so a concurrent proposal can't lend
    # its visual title to the revision being replaced.
    row = db.conn.execute("SELECT v.title FROM plans p JOIN visuals v ON v.id=p.id WHERE p.id=? AND p.rev=?",
                          (plan_id, rev)).fetchone()
    return row["title"] if row is not None else None


def revision(db: DB, plan_id: str, rev: int | None = None) -> dict:
    """Revision ``rev`` of a plan (default: the current one)."""
    from brindle import plans

    p = plans._row(db, plan_id)
    n = p["rev"] if rev is None else rev
    row = db.conn.execute("SELECT * FROM plan_revisions WHERE plan_id=? AND rev=?", (p["id"], n)).fetchone()
    if row is not None:
        stored = _decode(row)
        if n == p["rev"] and stored["title"] is None:
            stored["title"] = _current_visual_title(db, p["id"], n)
        return stored
    if n != p["rev"]:
        raise ServiceError("not_found", "no such revision", 404)
    started = db.conn.execute(
        "SELECT e.actor, e.at, r.* FROM plan_history_events e JOIN plan_versions v ON v.plan_id=e.plan_id"
        " AND v.version=e.version JOIN plan_revisions r ON r.plan_id=v.plan_id AND r.rev=v.rev"
        " WHERE e.plan_id=? AND e.event_key=?", (p["id"], f"{DRAFT}:{n}")).fetchone()
    if started is not None:
        # A new draft not yet edited (plans.start_draft): its version's text, kept once it is replaced.
        return {**_decode(started), "rev": n, "author": started["actor"], "source": DRAFT, "changed": [],
                "title": started["title"] or _current_visual_title(db, p["id"], n), "created_at": started["at"],
                "discarded_at": None, "stored": False}
    # A plan from before revisions were kept: its current revision is the plans row.
    lede, parts = from_markdown(p["markdown"])
    return {"plan_id": p["id"], "rev": n, "author": SUPERVISOR, "source": "proposal", "lede": lede,
            "title": _current_visual_title(db, p["id"], n),
            "sections": parts, "markdown": p["markdown"], "decisions": p["decisions"], "split": p["split"],
            "ask": p.get("ask"), "changed": [s["id"] for s in parts], "created_at": p["updated_at"],
            "stored": False}


def draft(db: DB, p: dict):
    """The live draft replica plan ``p`` is edited in, or None: only a shared
    plan whose Library document has a draft this machine holds, while its
    Team plan hasn't ended (a lapsed plan is a personal doc again), and only
    while its current revision is the Library's or an unwritten draft opened
    on it (local edits made before sync are carried over by shared_docs._carry_over)."""
    from brindle import plan_drafts
    from brindle.pro import shared_docs

    row = db.conn.execute("SELECT * FROM plan_shares WHERE plan_id=? AND doc_id IS NOT NULL",
                          (p["id"],)).fetchone()
    if row is None or shared_docs.lapse_stands(row, p) or not db.conn.execute(
            "SELECT 1 FROM plan_drafts WHERE doc_id=?", (row["doc_id"],)).fetchone():
        return None
    if row["local_rev"] != p["rev"] and not shared_docs._unwritten_draft(db, p, row):
        return None
    review = json.loads(row["review"] or "{}")
    # A confirmed closure archives the replica. Its text no longer overlays revision reads.
    if "draft" in review and review["draft"] is None:
        return None
    return plan_drafts.DraftReplica.open(db, row["doc_id"])


def current(db: DB, p: dict, replica=None) -> dict:
    """What the person reads and writes on: the current revision, with the
    live draft's text in place of its lede and sections when it has one."""
    return _shown(db, p, revision(db, p["id"]), replica or draft(db, p))


def _shown(db: DB, p: dict, cur: dict, replica) -> dict:
    """``cur`` with the live draft's text over it, unless it is a version the Library froze."""
    if replica is None or _frozen_here(db, p):
        return cur
    return _with_draft(cur, replica)


def _frozen_here(db: DB, p: dict) -> bool:
    """Whether the plan's current revision is a version the Library froze: its text is that
    revision's then, whatever this machine's replica of the draft holds (typing that reached the
    Library but not here must not show an older text over the version)."""
    row = db.conn.execute("SELECT v.library_rev, s.review FROM plan_versions v JOIN plan_shares s ON s.plan_id=v.plan_id"
                          " WHERE v.plan_id=? AND v.rev=? AND v.library_rev IS NOT NULL AND s.local_rev=v.rev"
                          " ORDER BY v.version DESC LIMIT 1", (p["id"], p["rev"])).fetchone()
    if row is None:
        return False
    live = json.loads(row["review"] or "{}").get("draft")
    return isinstance(live, dict) and live.get("frozen") == row["library_rev"]


def _with_draft(cur: dict, replica) -> dict:
    if replica is None:
        return cur
    texts = replica.sections()
    lede = texts.get(LEDE, cur["lede"])
    sections = [{**s, "markdown": texts.get(s["id"], s["markdown"])} for s in cur["sections"]]
    return {**cur, "lede": lede, "sections": sections, "markdown": render(lede, sections), "draft": True}


def keep(c, cur: dict) -> None:
    """Preserve the current revision and its recoverable title in the
    transaction that replaces it."""
    if cur.get("stored", True):
        if cur.get("title") is not None:
            c.execute("UPDATE plan_revisions SET title=? WHERE plan_id=? AND rev=? AND title IS NULL",
                      (cur["title"], cur["plan_id"], cur["rev"]))
        return
    c.execute("INSERT OR IGNORE INTO plan_revisions (plan_id, rev, author, source, lede, sections, markdown,"
              " decisions, split, ask, changed, created_at, title) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (cur["plan_id"], cur["rev"], cur["author"], cur["source"], cur["lede"], json.dumps(cur["sections"]),
               cur["markdown"], json.dumps(cur["decisions"]), json.dumps(cur["split"]), cur["ask"],
               json.dumps(cur["changed"]), cur["created_at"], cur.get("title")))


# Which plan_revisions rows are revisions of the plan: an as-built text (brindle.plan_as_built) is one
# only once it is a version. While it waits for the person, or after it was dropped, it is not.
REVISION = ("(source<>'as_built' OR EXISTS (SELECT 1 FROM plan_versions v"
            " WHERE v.plan_id=plan_revisions.plan_id AND v.rev=plan_revisions.rev))")


def _history(db: DB, p: dict, *, numbers_only: bool = False) -> list[dict]:
    # Background archive checks need membership without loading every document.
    columns = "rev" if numbers_only else "*"
    decode = dict if numbers_only else _decode
    rows = [decode(r) for r in db.conn.execute(
        f"SELECT {columns} FROM plan_revisions WHERE plan_id=? AND {REVISION} ORDER BY rev", (p["id"],))]
    # Discarding a draft makes an earlier revision current again: it isn't always the last row.
    current = next((r for r in rows if r["rev"] == p["rev"]), None)
    if current is None:
        rows.append({"rev": p["rev"]} if numbers_only else revision(db, p["id"]))
    elif not numbers_only and current["title"] is None:
        current["title"] = _current_visual_title(db, p["id"], p["rev"])
    return rows


def _body(cur: dict, sid: str) -> str | None:
    if sid == LEDE:
        return cur["lede"]
    return next((s["markdown"] for s in cur["sections"] if s["id"] == sid), None)


def _section(cur: dict, sid: str | None) -> dict | None:
    return next((s for s in cur["sections"] if s["id"] == sid), None)


def _locate(body: str, start: Any, quote: str) -> int | None:
    """Where ``quote`` is in ``body``: at ``start`` if it is there, else its
    occurrence nearest ``start`` (offsets from the app are a hint: they may
    count characters differently, or the text may have moved)."""
    hint = start if isinstance(start, int) and not isinstance(start, bool) else 0
    if 0 <= hint <= len(body) and body[hint:hint + len(quote)] == quote:
        return hint
    if not quote:
        return None
    hits = [m.start() for m in re.finditer(re.escape(quote), body)]
    return min(hits, key=lambda i: abs(i - hint)) if hits else None


# -- checks ------------------------------------------------------------------------------


def _plan(db: DB, plan_id: str) -> dict:
    from brindle import plans

    visuals.require_enabled()
    p = plans.get(db, plan_id)
    visuals._unlocked(p["root_id"])
    return p


def _on_screen(p: dict, rev: Any) -> None:
    if not isinstance(rev, int) or isinstance(rev, bool):
        raise ServiceError("invalid", "rev (the revision on screen) is required", 400)
    if rev != p["rev"]:
        raise ServiceError("stale", f"the plan has a newer revision (r{p['rev']}); read that one", 409, rev=p["rev"])


@contextmanager
def revision_guard(db: DB, plan_id: str, *, restoring: bool = False, deleting: bool = False,
                   withdrawing: bool = False):
    """Keep restores, deletions and request withdrawals exclusive across processes."""
    if not isinstance(plan_id, str) or not visuals.ID.fullmatch(plan_id):
        raise ServiceError("not_found", "no such plan", 404)
    guards = _guard_dir(db)
    guards.mkdir(mode=0o700, exist_ok=True)
    with (guards / plan_id).open("a+b") as guard:
        # Opening creates the file, so a plan deleted meanwhile must not leave a new one behind.
        if db.conn.execute("SELECT 1 FROM plans WHERE id=?", (plan_id,)).fetchone() is None:
            guard.close()     # Windows can't remove a file that is open
            forget_guards(db, [plan_id])
            raise ServiceError("not_found", "no such plan", 404)
        try:
            filelock.acquire(guard, shared=not (restoring or deleting or withdrawing), blocking=False)
        except BlockingIOError as e:
            if deleting or withdrawing:
                raise ServiceError("plan_busy", "This plan is being updated. Try again in a moment.", 409) from e
            if not restoring:
                raise ServiceError("restore_in_progress",
                                   "This plan is being changed. Read it again before changing it.",
                                   409) from e
            # An exclusive holder is another restore; only shared holders left means a sync or edit has it.
            try:
                filelock.acquire(guard, shared=True, blocking=False)
            except BlockingIOError:
                raise ServiceError("restore_in_progress",
                                   "A restore is already in progress. Read the new revision before restoring.",
                                   409) from e
            raise ServiceError("plan_busy", "This plan is being updated or synced. Try restoring again in a moment.",
                               409) from e
        yield


def _guard_dir(db: DB) -> Path:
    path = Path(db.path).resolve()
    return path.with_name(f".{path.name}.plan-revisions")


def forget_guards(db: DB, plan_ids: list[str]) -> None:
    """Remove the revision-guard lock files of plans being deleted."""
    guards = _guard_dir(db)
    for plan_id in plan_ids:
        if isinstance(plan_id, str) and visuals.ID.fullmatch(plan_id):
            try:
                (guards / plan_id).unlink(missing_ok=True)
            except OSError:     # a stray empty lock file must never abort the deletion that called us
                pass


def _anchor(p: dict, cur: dict, raw: Any) -> dict:
    from brindle import plans

    if not isinstance(raw, dict):
        raise ServiceError("invalid", "a comment needs an anchor: {kind: text|diagram|decision|section, ...}", 400)
    kind = raw.get("kind")
    if kind == "text":
        sid = raw.get("section")
        body = _body(cur, sid) if isinstance(sid, str) else None
        section = _section(cur, sid) if isinstance(sid, str) else None
        if body is None or (section and section["kind"] in DIAGRAMS):
            raise ServiceError("invalid", "a text anchor names a text section of this revision (or the lede)", 400)
        quote = _body_text(raw.get("quote"), "the anchored text", MAX_QUOTE, required=True)
        pos = _locate(body, raw.get("start"), quote)
        if pos is None:
            raise ServiceError("stale", "that text isn't in this revision", 409, rev=p["rev"])
        return {"kind": "text", "section": sid, "start": pos, "end": pos + len(quote), "quote": quote}
    if kind == "diagram":
        section = _section(cur, raw.get("section"))
        if section is None or section["kind"] not in DIAGRAMS:
            raise ServiceError("invalid", "a diagram anchor names a diagram section of this revision", 400)
        return {"kind": "diagram", "section": section["id"], **_pin(p, section, raw)}
    if kind == "decision":
        d = next((d for d in cur["decisions"] if d["id"] == raw.get("decision")), None)
        option = raw.get("option")
        if d is None or (option is not None and option not in {o["id"] for o in d["options"]}):
            raise ServiceError("invalid", "a decision anchor names one of this revision's decisions "
                               "(and, optionally, one of its options)", 400)
        return {"kind": "decision", "decision": d["id"], "option": option}
    if kind == "section":
        if raw.get("section") not in plans.anchors(p):
            raise ServiceError("invalid", "a section anchor names a section, the ask, the lede, the split or "
                               "decision:<id> of this revision", 400)
        return {"kind": "section", "section": raw["section"]}
    raise ServiceError("invalid", "an anchor's kind is text, diagram, decision or section", 400)


def _digest(source: str) -> str:
    return hashlib.sha1(source.encode()).hexdigest()[:16]


def _has_node(source: str, node: str) -> bool:
    """Whether mermaid ``source`` still has the node or edge ``node``. An id
    mermaid makes up is there while what it names is: an edge between A and B
    (``L_A_B_0`` in a flowchart, ``id_A_B_1`` in a class or ER diagram), an ER
    entity (``entity-A-0``), a state diagram's edge (``edge0``, by count) and
    its start or end (``root_start``, ``Composite_end``)."""
    def word(w: str) -> bool:
        return re.search(rf"(?<![A-Za-z0-9_]){re.escape(w)}(?![A-Za-z0-9_])", source) is not None

    body = re.sub(r"\A\s*---[ \t]*\n.*?\n[ \t]*---|%%\{.*?\}%%|%%[^\n]*", "", source, flags=re.S)
    kind = next(iter(body.split()), "").removesuffix("-v2")
    # A label can contain the spelling of an ordinal, which Mermaid can reuse after deletion.
    if kind.lower() == "mindmap" and re.fullmatch(r"[0-9]+", node):
        return False
    if kind == "classDiagram" and re.fullmatch(r"note[0-9]+", node):
        # A real class can also be named note0. Only class syntax establishes that identity.
        code = re.sub(r'"(?:\\.|[^"\\])*"', '""', body)
        generic = r"(?:[^\S\r\n]*~[^~]*~)?"
        name = rf"(?:{node}|`{node}`)(?![\w-]){generic}"
        relation = r"(?:<\||[<*o)])?(?:--|\.\.)(?:\|>|[>*o(])?"
        peer = rf"(?:`[^`\n]+`|[\w.]+){generic}"
        return re.search(rf"(?:^|;)\s*(?:class\s+{name}|{name}\s*:|"
                         rf"{name}\s*(?:\"\"\s*)?{relation}\s*(?:\"\"\s*)?{peer}|"
                         rf"{peer}\s*(?:\"\"\s*)?{relation}\s*(?:\"\"\s*)?{name})",
                         code, re.M) is not None
    if word(node):
        return True

    def end(w: str) -> bool:
        entity = re.fullmatch(r"entity-(.+)-\d+", w) if kind == "erDiagram" else None
        return word(entity.group(1) if entity else w)

    if kind == "erDiagram" and node.startswith("entity-"):
        return end(node)
    if kind == "stateDiagram":
        edge = re.fullmatch(r"edge(\d+)", node)
        if edge:
            arrows = body.count("-->")
            # a note advances mermaid's edge counter too, up to once per state it is read with
            notes = len(re.findall(r"(?m)^\s*note\s+(?:left|right)\s+of\b", body))
            return int(edge.group(1)) < (3 * (arrows + notes) if notes else arrows)
        terminal = re.fullmatch(r"(.+)_(start|end)", node)
        if terminal:
            scope, which = terminal.groups()
            arrow = r"\[\*\](?::::\w+)?\s*-->" if which == "start" else r"-->\s*\[\*\]"
            return (scope == "root" or word(scope)) and re.search(arrow, body) is not None
    prefix = "id" if kind in ("classDiagram", "erDiagram") else "L[SE]?"
    named = re.fullmatch(rf"{prefix}_(.+)_\d+", node)
    if named is None:
        return False
    ends = named.group(1).split("_")
    return any(end("_".join(ends[:i])) and end("_".join(ends[i:])) for i in range(1, len(ends)))


def _pin(p: dict, section: dict, raw: dict) -> dict:
    """The part of a diagram a comment points at, if it names one: a ``node``
    (a mermaid node or edge id) or a ``point`` ({x, y} in the drawing's viewBox
    units), never both. A point remembers the drawing it was put on."""
    node, point = raw.get("node"), raw.get("point")
    if node is not None and point is not None:
        raise ServiceError("invalid", "a diagram anchor names a node or a point, not both", 400)
    if node is not None:
        if section["kind"] != "mermaid" or not isinstance(node, str) or not NODE_ID.fullmatch(node):
            raise ServiceError("invalid", "a diagram anchor's node is a mermaid node or edge id: a short "
                               "identifier of letters, digits and _ . : -", 400)
        if not _has_node(section["markdown"], node):
            raise ServiceError("stale", f"node {node!r} isn't in that diagram in this revision", 409, rev=p["rev"])
        return {"node": node}
    if point is not None:
        coords = [point.get(k) for k in ("x", "y")] if isinstance(point, dict) and set(point) == {"x", "y"} else []
        if len(coords) != 2 or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                       and abs(v) <= MAX_COORD and math.isfinite(v) for v in coords):
            raise ServiceError("invalid", "a diagram anchor's point is {x, y}: finite numbers in the drawing's "
                               "viewBox units", 400)
        return {"point": {"x": float(coords[0]), "y": float(coords[1])}, "src": _digest(section["markdown"])}
    return {}


def _pin_where(anchor: dict, source: str, kind: str) -> dict:
    """What became of a diagram pin in the diagram as it reads now: kept
    either way, ``removed`` when its node isn't there any more, ``changed``
    when the drawing a point was put on was edited since."""
    if anchor.get("node") and (kind != "mermaid" or not _has_node(source, anchor["node"])):
        return {"removed": True}
    if anchor.get("point") and anchor.get("src") and anchor["src"] != _digest(source):    # no digest: unknown, not changed
        return {"changed": True}
    return {}


def _pin_words(cur: dict, anchor: dict) -> str:
    """Where in the diagram a pin is, as the supervisor reads it."""
    s = _section(cur, anchor["section"])
    figures = [x["id"] for x in cur["sections"] if x["kind"] in DIAGRAMS]
    figure = f"Figure {figures.index(s['id']) + 1}" if s and s["id"] in figures else "the diagram"
    if anchor.get("node"):
        words = f" on node `{anchor['node']}` in {figure}" + (" (it is no longer in the diagram)" if anchor.get("removed") else "")
    elif anchor.get("point"):
        words = f" at a point in {figure}" + (" (the drawing has changed since)" if anchor.get("changed") else "")
    else:
        return ""
    return words


def _with_cursor(replica, anchor: dict) -> dict:
    """A text anchor made on the live draft, with a Loro cursor at its start."""
    if replica is None or anchor["kind"] != "text" or anchor["section"] not in replica.sections():
        return anchor
    enc = lambda off: base64.b64encode(replica.cursor(anchor["section"], off)).decode()  # noqa: E731
    return {**anchor, "cursor": enc(anchor["start"]), "cursor_end": enc(anchor["end"])}


def reanchor(db: DB, plan_id: str, replica) -> int:
    """Pin every cursor anchor to the draft as it stands now. The server calls
    this before it compacts the draft to a shallow snapshot: Loro cannot
    resolve a cursor into history the snapshot drops, so each is re-made from
    where it resolves today. An anchor whose words are gone is stored as
    detached for good (its cursors would point into dropped history). Returns
    how many threads were rewritten."""
    n = 0
    with db.tx() as c:
        for row in c.execute("SELECT id, anchor FROM plan_threads WHERE plan_id=? AND anchor IS NOT NULL",
                             (plan_id,)).fetchall():
            anchor = json.loads(row["anchor"])
            if anchor.get("kind") != "text" or not anchor.get("cursor"):
                continue
            now = _followed(replica, anchor)
            if now.get("gone"):
                fresh = {k: v for k, v in now.items() if k not in ("cursor", "cursor_end")}
            elif now["section"] not in replica.sections():
                continue
            else:
                fresh = _with_cursor(replica, {k: v for k, v in now.items() if k not in ("gone", "span")})
            c.execute("UPDATE plan_threads SET anchor=? WHERE id=?", (json.dumps(fresh), row["id"]))
            n += 1
    return n


def _followed(replica, anchor: dict, span: bool = False) -> dict:
    """``anchor`` where its cursor stands in the draft now: the cursor follows
    the words as others type around them, so they are looked for there first.
    An insertion point has no words: the cursor alone places it, so its
    context is taken from the draft there, never from an older text. With
    ``span`` (to show a comment) a start and end cursor that both resolve
    place the range as it is, even where words were typed inside it."""
    from brindle.crdt import CrdtError

    if replica is None or not anchor.get("cursor"):
        return anchor
    try:
        start = replica.resolve(base64.b64decode(anchor["cursor"]))
    except (CrdtError, ValueError):
        return anchor
    out = {**anchor, "start": start, "end": start + anchor["end"] - anchor["start"]}
    if anchor.get("cursor_end") and anchor["quote"]:
        try:
            end = replica.resolve(base64.b64decode(anchor["cursor_end"]))
        except (CrdtError, ValueError):
            end = None
        if end is not None:
            out["end"] = end
            out["gone"] = end <= start      # both ends met: every one of its words was deleted
            out["span"] = span and not out["gone"]
    if anchor["kind"] == "text" and not anchor["quote"]:
        out.update(_context(replica.text(anchor["section"]), start))
    return out


def _where(cur: dict, anchor: dict) -> dict:
    """``anchor`` in revision ``cur``: where its text is now, and whether
    it is still ``current``, has ``moved`` or is ``detached`` (gone)."""
    out = {k: v for k, v in anchor.items() if k not in ("cursor", "cursor_end", "gone", "span", "src")}
    out["state"] = "current"
    if anchor.get("gone"):
        return dict(out, state="detached")
    if anchor.get("span"):
        return out
    if anchor["kind"] == "text" and not anchor["quote"]:
        return _insertion(cur, anchor, out)
    if anchor["kind"] == "text":
        own = _body(cur, anchor["section"])
        if own is not None and own[anchor["start"]:anchor["end"]] == anchor["quote"]:
            return out
        others = [LEDE, *(s["id"] for s in cur["sections"] if s["kind"] == "markdown")]
        for sid in [anchor["section"], *(s for s in others if s != anchor["section"])]:
            body = _body(cur, sid)
            pos = _locate(body, anchor["start"], anchor["quote"]) if body is not None else None
            if pos is not None:
                return dict(out, section=sid, start=pos, end=pos + len(anchor["quote"]), state="moved")
        return dict(out, state="detached")
    if anchor["kind"] == "diagram":
        drawn = _section(cur, anchor["section"]) or {}
        ok = drawn.get("kind") in DIAGRAMS
        if ok:
            out.update(_pin_where(anchor, drawn["markdown"], drawn["kind"]))
    elif anchor["kind"] == "decision":
        ok = any(d["id"] == anchor["decision"] for d in cur["decisions"])
    else:
        ok = True
    return out if ok else dict(out, state="detached")


def _context(body: str, pos: int) -> dict:
    """The text either side of an insertion point at ``pos``, to find it by later."""
    return {"prefix": body[max(0, pos - CONTEXT):pos], "suffix": body[pos:pos + CONTEXT]}


def _insertion(cur: dict, anchor: dict, out: dict) -> dict:
    """An insertion point has no text of its own: it is found in its section
    by the text either side of it. If that text changed, the point can't be
    placed and is ``detached``, never guessed from a stale offset."""
    body = _body(cur, anchor["section"])
    prefix, suffix, start = anchor.get("prefix"), anchor.get("suffix"), anchor["start"]
    if body is None or prefix is None or suffix is None:
        return dict(out, state="detached")
    needle = prefix + suffix
    if not needle:                       # it was an empty section: only still placeable while empty
        return out if body == "" else dict(out, state="detached")
    if start >= len(prefix) and body[start - len(prefix):start + len(suffix)] == needle:
        return out
    hits = [m.start() + len(prefix) for m in re.finditer(re.escape(needle), body)]
    if not hits:
        return dict(out, state="detached")
    pos = min(hits, key=lambda i: abs(i - start))
    return dict(out, start=pos, end=pos, state="moved")


def _attachments(db: DB, p: dict, raw: Any) -> list[dict]:
    names, refs = visuals._answer_attachments(db, p["root_id"], raw)
    return [{"name": n, "ref": r} for n, r in zip(names, refs, strict=True)]


def _file_paths(db: DB, p: dict, files: list[dict]) -> list[str]:
    """Where :func:`_attachments` found or put ``files``: the folder of the plan's session."""
    if not files:
        return []
    ws = db.get_workspace(db.get_agent(p["root_id"]).workspace_id)
    return [str(Path(ws.path).resolve() / ".brindle" / "attachments" / f["name"]) for f in files]


def _attachments_again(db: DB, p: dict, paths: list[str]) -> list[dict]:
    """Files sent with an earlier verdict, for the session that has the plan now. One that is gone,
    or that this session can't take, is left out: it must not hold up the feedback it came with."""
    found = []
    for path in paths:
        try:
            found += _attachments(db, p, [path])
        except ServiceError:
            logging.getLogger(__name__).info("brindle: a file sent before with plan %s can't be passed on", p["id"])
    return found


def _changed(db: DB, p: dict, rev: int) -> None:
    visuals.refresh_kept(db, p["id"])
    bus.publish(db, "visual.plan_changed", repo_root=p["visual"]["repo_root"], root_id=p["root_id"],
                visual=p["id"], rev=rev)


# -- comments and replies ----------------------------------------------------------------


def _thread(db: DB, p: dict, thread_id: Any) -> dict:
    row = None
    if isinstance(thread_id, int) and not isinstance(thread_id, bool):
        row = db.conn.execute("SELECT * FROM plan_threads WHERE id=? AND plan_id=?", (thread_id, p["id"])).fetchone()
    if row is None:
        raise ServiceError("not_found", "no such thread on this plan", 404)
    return dict(row)


def supervisor_in_thread(db: DB, plan_id: str, thread_id: int) -> bool:
    """Match the reader's brindleSeesReplies, including questions awaiting their first answer."""
    pending: dict[int, None] = {}
    for row in db.conn.execute(
        "SELECT id,author,question,failed_question_id FROM plan_threads"
        " WHERE plan_id=? AND (id=? OR parent_id=?) ORDER BY id", (plan_id, thread_id, thread_id)
    ):
        if row["author"] == SUPERVISOR:
            return True
        if row["author"] == PERSON and row["question"]:
            pending[row["id"]] = None
        elif row["author"] == "system" and pending:
            # Older delivery failures lacked an id and answered the oldest outstanding question.
            pending.pop(row["failed_question_id"] or next(iter(pending)), None)
    return bool(pending)


class AlreadySubmitted(Exception):
    """The local comment or reply was saved earlier, including any question
    dispatch decision. Whether that question reached the supervisor is its own
    state: see ``claim_question``."""

    def __init__(self, thread_id: int, question: bool) -> None:
        super().__init__(thread_id)
        self.thread_id = thread_id
        self.question = question


def claim_question(db: DB, p: dict, item_id: int) -> bool:
    """Claim delivery in the transaction that queues the question or files a failure reply."""
    assert db.conn.in_transaction
    return db.conn.execute("UPDATE plan_threads SET sent_rev=? WHERE id=? AND plan_id=? AND question=1"
                           " AND sent_rev IS NULL", (p["rev"], item_id, p["id"])).rowcount == 1


def _add(db: DB, p: dict, rev: int, kind: str, anchor: dict | None, author: str, text: str,
         attachments: list[dict], parent: int | None = None, after: str | None = None, question: bool = False,
         origin: str | None = None, *, failed_question_id: int | None = None,
         visual_answer: tuple[str, str] | None = None, submission_id: UUID | None = None) -> int:
    with (nullcontext(db.conn) if db.conn.in_transaction else db.tx()) as c:
        if submission_id is not None:
            # BEGIN IMMEDIATE keeps the lookup and insert together, even across daemon connections.
            origin = f"local-comment:{p['id']}:{submission_id}"
            saved = c.execute("SELECT id, parent_id, anchor, author, body, attachments, question FROM plan_threads"
                              " WHERE plan_id=? AND origin=?", (p["id"], origin)).fetchone()
            if saved is not None:
                # A reply's question decision can change as the conversation grows. Reuse the
                # saved decision so a replay follows the original delivery path.
                saved_anchor = json.loads(saved["anchor"]) if saved["anchor"] is not None else None
                if (saved["parent_id"] != parent or saved_anchor != anchor or saved["author"] != author
                        or saved["body"] != text or json.loads(saved["attachments"]) != attachments
                        or (parent is None and saved["question"] != question)):
                    raise ServiceError("conflict", "submission_id already used for a different comment", 409)
                raise AlreadySubmitted(saved["id"], bool(saved["question"]))
        tid = file_thread(c, p["id"], rev, kind, anchor, author, text, attachments, parent=parent, after=after,
                          question=question, origin=origin, failed_question_id=failed_question_id)
        # Save the lookup result with its question so the reader never sees an unanswered visual ask.
        if visual_answer is not None:
            answer_author, answer_text = visual_answer
            found = answer_author == SUPERVISOR
            rid = file_thread(c, p["id"], rev, "reply", None, answer_author, answer_text,
                              parent=parent if parent is not None else tid, failed_question_id=None if found else tid)
            if found:
                c.execute("UPDATE plan_threads SET from_supervisor=1 WHERE id=?", (rid,))
        if not question and parent is None:
            from brindle import plans

            plans.withdraw_on_objection(c, p)
    _changed(db, p, p["rev"])
    return tid


def file_thread(c, plan_id: str, rev: int, kind: str, anchor: dict | None, author: str, text: str,
                attachments: list[dict] | None = None, *, parent: int | None = None, after: str | None = None,
                question: bool = False, origin: str | None = None, failed_question_id: int | None = None) -> int:
    """Add a thread or reply in transaction ``c``. Returns its id. ``origin``:
    what made it, kept with it so it can be found again (unique)."""
    if c.execute("SELECT COUNT(*) FROM plan_threads WHERE plan_id=?", (plan_id,)).fetchone()[0] >= MAX_THREADS:
        raise ServiceError("too_many", f"a plan may have at most {MAX_THREADS} comments and replies", 400)
    now = time.time()
    return int(c.execute(
        "INSERT INTO plan_threads (plan_id, parent_id, rev, kind, anchor, author, body, after, attachments,"
        " status, created_at, updated_at, question, origin, failed_question_id) VALUES (?,?,?,?,?,?,?,?,?,'open',?,?,?,?,?)",
        (plan_id, parent, rev, kind, json.dumps(anchor) if anchor else None, author, text, after,
         json.dumps(attachments or []), now, now, question, origin, failed_question_id)).lastrowid)


_SHOW_VISUAL = re.compile(
    r"\b(?:show(?: me)?|open|link(?: me to)?|where (?:is|can I see))\s+(?:the|this|that)\s+visual"
    r"(?=\s*(?:[.!?,:]|$|\b(?:please|you mentioned)\b|brindle://visual/|v_))",
    re.IGNORECASE,
)


def asks_to_show_visual(text: str) -> bool:
    return bool(_SHOW_VISUAL.search(text))


VISUAL_UNAVAILABLE = "I couldn’t find the referenced visual in this session."


def visual_answer(db: DB, root_id: str, cur: dict, anchor: dict, text: str) -> tuple[str, str]:
    """Find the referenced visual in the caller's authorized session."""
    try:
        sid = anchor.get("section")
        section = _section(cur, sid)
        passage = cur["lede"] if sid == LEDE else ""
        if section:
            passage = f"{section['markdown']}\n{section.get('caption') or ''}"
        link = visuals.referenced_link(db, root_id, text, anchor.get("quote") or "", passage, cur["markdown"])
        if link:
            return SUPERVISOR, f"Here’s the visual: {link}"
    except (ServiceError, OSError):
        pass
    except Exception as e:
        logging.getLogger(__name__).warning("Could not look up a plan visual (%s)", type(e).__name__)
    return "system", VISUAL_UNAVAILABLE


def comment(db: DB, plan_id: str, rev: Any = None, anchor: Any = None, text: Any = None,
            attachments: Any = None, *, parent: Any = None, author: str = PERSON, question: bool = False,
            origin: str | None = None, failed_question_id: int | None = None, show_visual: bool = False,
            submission_id: UUID | None = None) -> int:
    """A comment anchored in revision ``rev`` (the one on screen), or, with
    ``parent``, a reply to that thread. Returns the new thread or reply's id.
    ``origin``: what made it, kept with it so it can be found again (unique)."""
    p = _plan(db, plan_id)
    text = visuals._text(text, "a comment", visuals.MAX_NOTE, required=True)
    visuals._refuse_secrets([("your comment", text)])
    if parent is not None:
        # The local route marks explicit asks and follow-ups to the supervisor as questions.
        thread = _thread(db, p, parent)
        if thread["parent_id"] is not None:
            raise ServiceError("invalid", "reply to the thread, not to a reply", 400)
        answer = visual_answer(db, p["root_id"], current(db, p), json.loads(thread["anchor"]), text) if show_visual else None
        return _add(db, p, p["rev"], "reply", None, author, text, _attachments(db, p, attachments),
                    parent=thread["id"], question=question, origin=origin, failed_question_id=failed_question_id,
                    visual_answer=answer, submission_id=submission_id)
    _on_screen(p, rev)
    replica = draft(db, p)
    cur = current(db, p, replica)
    where = _with_cursor(replica, _anchor(p, cur, anchor))
    answer = visual_answer(db, p["root_id"], cur, where, text) if show_visual else None
    return _add(db, p, p["rev"], "comment", where, author, text, _attachments(db, p, attachments), question=question,
                origin=origin, visual_answer=answer, submission_id=submission_id)


def resolve(db: DB, plan_id: str, thread_id: Any, resolved: bool = True, *, author: str) -> None:
    """A person resolves a comment thread or reopens it with ``resolved=False``."""
    if author != PERSON:
        raise ServiceError("forbidden", "only people can resolve or reopen plan comments", 403)
    p = _plan(db, plan_id)
    thread = _thread(db, p, thread_id)
    if thread["kind"] != "comment":
        raise ServiceError("invalid", "only a comment thread is resolved; a suggestion is accepted or rejected", 400)
    at = time.time()
    with db.tx() as c:
        c.execute(
            "UPDATE plan_threads SET status=?, updated_at=?, resolved_by=?, resolved_by_name=NULL, resolved_at=?"
            " WHERE id=? AND status=?",
            ("resolved" if resolved else "open", at, author if resolved else None, at if resolved else None,
             thread["id"], "open" if resolved else "resolved"),
        )
    _changed(db, p, p["rev"])


# -- suggestions and edits --------------------------------------------------------------


def suggest(db: DB, plan_id: str, rev: Any, section: Any, start: Any, before: Any, after: Any,
            text: Any = None, attachments: Any = None, *, author: str = PERSON, origin: str | None = None) -> int:
    """Suggest replacing ``before`` (at ``start`` in ``section`` of revision
    ``rev``; empty to insert there) with ``after``. Returns the thread's id."""
    p = _plan(db, plan_id)
    if p["state"] == "approved":
        require_draft(db, p)
    _on_screen(p, rev)
    replica = draft(db, p)
    cur = current(db, p, replica)
    before = _body_text(before, "the text to change", MAX_QUOTE)
    after = _body_text(after, "the replacement", MAX_SECTION)
    if before == after:
        raise ServiceError("invalid", "a suggestion changes the text", 400)
    sid, pos = _target(p, cur, section, start, before)
    note = visuals._text(text, "a suggestion's note", visuals.MAX_NOTE) or ""
    visuals._refuse_secrets([("your suggestion", after), ("your note", note)])
    anchor = {"kind": "text", "section": sid, "start": pos, "end": pos + len(before), "quote": before}
    if not before:
        anchor.update(_context(_body(cur, sid), pos))
    anchor = _with_cursor(replica, anchor)
    return _add(db, p, p["rev"], "suggestion", anchor, author, note, _attachments(db, p, attachments), after=after,
                origin=origin)


def _target(p: dict, cur: dict, section: Any, start: Any, before: str) -> tuple[str, int]:
    body = _body(cur, section) if isinstance(section, str) else None
    if body is None:
        raise ServiceError("invalid", "name a section of this revision (or the lede)", 400)
    pos = _locate(body, start, before)
    if pos is None:
        raise ServiceError("stale", "that text isn't in this revision", 409, rev=p["rev"])
    return section, pos


def edit(db: DB, plan_id: str, rev: Any, section: Any, start: Any, before: Any, after: Any) -> dict:
    """The person's direct edit: ``before`` at ``start`` in ``section``
    becomes ``after``, as a new revision, or in the live draft of a shared
    plan that has one. Returns the revision, or the text with the draft's."""
    p = _plan(db, plan_id)
    require_draft(db, p)
    _on_screen(p, rev)
    replica = draft(db, p)
    cur = current(db, p, replica)
    before = _body_text(before, "the text to change", MAX_SECTION)
    after = _body_text(after, "the replacement", MAX_SECTION)
    sid, pos = _target(p, cur, section, start, before)
    if replica is not None:
        return _apply_draft(db, p, replica, sid, pos, before, after)
    return _apply(db, p, cur, sid, pos, before, after, "edit")


def restore_source(rev: int, from_rev: Any) -> int:
    if type(from_rev) is not int or not 0 < from_rev < rev:
        raise ServiceError("invalid", "choose an earlier revision to restore", 400)
    return from_rev


def live_restore(view: dict) -> bool:
    """Whether the Library takes ``POST /restore`` into an open live draft (``features`` of its design view)."""
    features = view.get("features")
    return isinstance(features, list) and "live_restore" in features


def require_revision_write(draft_state: Any, *, restoring_live: bool = False) -> None:
    """Refuse a whole-revision write the Library can't take: always while frozen, and with a
    live draft unless it is a restore into it (``restoring_live``: the server offers live_restore)."""
    if isinstance(draft_state, dict) and draft_state.get("frozen"):
        raise ServiceError("frozen", "This version is frozen for approval. Reopen it before changing the plan.", 409)
    if isinstance(draft_state, dict) and not restoring_live:
        raise ServiceError("live_draft", "The Library has a live draft and cannot restore a whole revision.", 409)


def restore(db: DB, plan_id: str, rev: Any, from_rev: Any, *, client=None, store=None) -> dict:
    """Append a preserved revision's content to the plan, if the confirmed head still matches."""
    with revision_guard(db, plan_id, restoring=True):
        return _restore(db, plan_id, rev, from_rev, client=client, store=store)


def _restore(db: DB, plan_id: str, rev: Any, from_rev: Any, *, client, store) -> dict:
    from brindle import plans
    from brindle.pro import shared_docs

    p = _plan(db, plan_id)
    require_draft(db, p)
    _on_screen(p, rev)
    from_rev = restore_source(rev, from_rev)
    old = revision(db, plan_id, from_rev)
    share = shared_docs.restore_link(db, p)
    published = shared_docs.restore_revision(db, p, share, old, from_rev=from_rev, client=client, store=store) \
        if share else None
    with db.tx() as c:
        p = _plan(db, plan_id)
        # Dismissing a session leaves its Library copy in place. Record a revision
        # the Library already accepted while preserving the plan's closed state.
        if published is None or p["state"] != plans.CLOSED:
            require_draft(db, p)
        _on_screen(p, rev)
        if share is None and shared_docs.restore_link(db, p) is not None:
            raise ServiceError("stale", "The plan was shared. Read it again before restoring.", 409)
        cur = revision(db, plan_id, rev)
        before = {s["id"]: s for s in cur["sections"]}
        after = {s["id"]: s for s in old["sections"]}
        changed = [sid for sid in dict.fromkeys([*before, *after]) if before.get(sid) != after.get(sid)]
        changed += [field for field in ("lede", "decisions", "split", "ask") if cur[field] != old[field]]
        now, new_rev = time.time(), db.next_plan_rev(c, plan_id)
        title = old.get("title") or plans._title(old["markdown"])
        keep(c, cur)
        c.execute("UPDATE plans SET rev=?, markdown=?, decisions=?, split=?, ask=?, updated_at=? WHERE id=?",
                  (new_rev, old["markdown"], json.dumps(old["decisions"]), json.dumps(old["split"]), old["ask"],
                   now, plan_id))
        c.execute("UPDATE visuals SET title=? WHERE id=?", (title, plan_id))
        insert_revision(c, plan_id, new_rev, PERSON, "restore", old["lede"], old["sections"], old["markdown"],
                        old["decisions"], old["split"], old["ask"], changed, now, title=title)
        if share is not None and published is not None:
            shared_docs.record_restore(db, c, plan_id, share, published, new_rev)
    _changed(db, p, new_rev)
    return revision(db, plan_id, new_rev)


def accept(db: DB, plan_id: str, thread_id: Any, rev: Any) -> dict:
    """The author accepts a suggestion: its change, made to the revision on
    screen (``rev``), is a new revision, or goes into the live draft of a
    shared plan that has one, where the suggestion's words are now."""
    p = _plan(db, plan_id)
    require_draft(db, p)
    _on_screen(p, rev)
    thread = _thread(db, p, thread_id)
    if thread["kind"] != "suggestion" or thread["status"] != "open":
        raise ServiceError("invalid", "that isn't an open suggestion", 409)
    replica = draft(db, p)
    cur = current(db, p, replica)
    where = _where(cur, _followed(replica, json.loads(thread["anchor"])))
    if where["state"] == "detached":
        raise ServiceError("stale", "the text this suggestion changes is gone; reject it or suggest again", 409)
    if replica is not None:
        return _apply_draft(db, p, replica, where["section"], where["start"], where["quote"], thread["after"],
                            thread["id"])
    return _apply(db, p, cur, where["section"], where["start"], where["quote"], thread["after"], "suggestion",
                  thread["id"])


def reject(db: DB, plan_id: str, thread_id: Any) -> None:
    p = _plan(db, plan_id)
    thread = _thread(db, p, thread_id)
    with db.tx() as c:
        done = c.execute("UPDATE plan_threads SET status='rejected', updated_at=? WHERE id=? AND kind='suggestion'"
                         " AND status='open'", (time.time(), thread["id"])).rowcount
    if not done:
        raise ServiceError("invalid", "that isn't an open suggestion", 409)
    _changed(db, p, p["rev"])


def _apply(db: DB, p: dict, cur: dict, sid: str, pos: int, before: str, after: str, source: str,
           thread_id: int | None = None) -> dict:
    from brindle import plans

    lede, sections = cur["lede"], [dict(s) for s in cur["sections"]]
    body = _body(cur, sid)
    new = body[:pos] + after + body[pos + len(before):]
    if len(new) > MAX_SECTION:
        raise ServiceError("too_big", f"a section may be at most {MAX_SECTION // 1024} KB", 400)
    if sid == LEDE:
        lede = new
    else:
        section = next(s for s in sections if s["id"] == sid)
        if section["kind"] == "svg":
            _svg(new, f"section {sid}")
        section["markdown"] = new
    markdown = render(lede, sections)
    if len(markdown.encode("utf-8")) > plans.MAX_MARKDOWN:
        raise ServiceError("too_big", f"a plan may be at most {plans.MAX_MARKDOWN // 1024} KB of markdown", 400)
    visuals._refuse_secrets([("your edit", after)])
    now = time.time()
    with revision_guard(db, p["id"]), db.tx() as c:
        rev = db.next_plan_rev(c, p["id"])
        # An accepted suggestion is matched to the revision it made by this time (shared_docs._pending_accepts),
        # and two accepts can read the same clock tick (about 16 ms on Windows).
        while c.execute("SELECT 1 FROM plan_revisions WHERE plan_id=? AND created_at=?", (p["id"], now)).fetchone():
            now = math.nextafter(now, math.inf)
        # Claimed from the revision on screen, while it is an open draft: a second edit made
        # against the same revision (another window), or one made after the person asked
        # for approval of it, is refused, never merged blind.
        claimed = c.execute("UPDATE plans SET rev=?, markdown=?, updated_at=? WHERE id=? AND rev=? AND state='open'"
                            " AND NOT EXISTS (SELECT 1 FROM plan_versions v WHERE v.plan_id=plans.id"
                            " AND v.rev=plans.rev)",
                            (rev, markdown, now, p["id"], p["rev"])).rowcount == 1
        if claimed:
            keep(c, cur)
            insert_revision(c, p["id"], rev, PERSON, source, lede, sections, markdown, cur["decisions"],
                            cur["split"], cur["ask"], [sid], now, title=cur.get("title"))
            if thread_id is not None and not c.execute(
                    "UPDATE plan_threads SET status='accepted', updated_at=? WHERE id=? AND status='open'",
                    (now, thread_id)).rowcount:
                raise ServiceError("invalid", "that suggestion was answered meanwhile", 409)
    if not claimed:
        now_p = plans._row(db, p["id"])
        if now_p["rev"] != p["rev"]:
            raise ServiceError("stale", f"the plan has a newer revision (r{now_p['rev']}); read that one", 409,
                               rev=now_p["rev"])
        require_draft(db, now_p)
    _changed(db, p, rev)
    return revision(db, p["id"], rev)


def _apply_draft(db: DB, p: dict, replica, sid: str, pos: int, before: str, after: str,
                 thread_id: int | None = None) -> dict:
    """``_apply`` on a shared plan's live draft: the change goes into the
    draft's text, merged with whatever others type, and makes no revision
    (the Library freezes versions). A suggestion it accepts is marked in the
    same transaction. Diagram sources are checked at the freeze, not here:
    a draft's diagram is often half written."""
    from brindle.plan_drafts import DraftGone, StaleDraft

    if sid not in replica.sections():
        raise ServiceError("stale", "that section isn't in the live draft; read the plan again", 409, rev=p["rev"])
    if len(replica.text(sid)) - len(before) + len(after) > MAX_SECTION:
        raise ServiceError("too_big", f"a section may be at most {MAX_SECTION // 1024} KB", 400)
    visuals._refuse_secrets([("your edit", after)])
    now = time.time()

    def answer(c) -> None:
        if thread_id is not None and not c.execute(
                "UPDATE plan_threads SET status='accepted', updated_at=? WHERE id=? AND status='open'",
                (now, thread_id)).rowcount:
            raise ServiceError("invalid", "that suggestion was answered meanwhile", 409)

    try:
        replica.replace(sid, pos, len(before), after, also=answer)
    except (StaleDraft, DraftGone):
        raise ServiceError("stale", "the live draft changed meanwhile; read the plan again", 409,
                           rev=p["rev"]) from None
    _changed(db, p, p["rev"])
    return current(db, p, replica)


# -- the supervisor in a live draft ------------------------------------------------------


def hand_over(db: DB, p: dict, replica) -> tuple[str, dict]:
    """The live draft as the supervisor is given it: its text is kept as a
    base, by the id the supervisor's write names (:func:`supervise`), so its
    changes are worked out against what it read. Only the newest MAX_BASES
    are kept; an older one is refused and the supervisor reads again.
    Returns the base's id and what it was given."""
    cur = current(db, p, replica)
    texts = replica.sections()
    base = secrets.token_hex(8)
    with db.tx() as c:
        c.execute("INSERT INTO plan_draft_bases (id, plan_id, doc_id, texts, created_at) VALUES (?,?,?,?,?)",
                  (base, p["id"], replica.doc_id, json.dumps(texts), time.time()))
        c.execute("DELETE FROM plan_draft_bases WHERE plan_id=? AND rowid NOT IN"
                  " (SELECT rowid FROM plan_draft_bases WHERE plan_id=? ORDER BY rowid DESC LIMIT ?)",
                  (p["id"], p["id"], MAX_BASES))
    return base, cur


class Look(NamedTuple):
    """A live draft's text as one call looked at it (:func:`look`): a base
    held only in that call, which writes against it (:func:`supervise`).
    Nothing is stored, so the bases handed over stay as they are."""
    doc_id: str
    texts: dict


def look(db: DB, p: dict, replica) -> tuple[Look, dict]:
    """The live draft as :func:`hand_over` gives it, without keeping a base:
    for a caller that reads and writes in one call (plans.edit)."""
    cur = current(db, p, replica)
    return Look(replica.doc_id, replica.sections()), cur


def supervise(db: DB, p: dict, replica, base: Any, was: dict, lede: str, sections: list[dict],
              changed: list[str]) -> Callable[[sqlite3.Connection], dict]:
    """Rebase the supervisor's edits against a snapshot of the live draft.

    The returned writer checks that the draft still matches the snapshot,
    applies independent edits under the supervisor's peer id, and files
    overlapping edits as suggestions. It records changes a draft can't hold
    (decisions, split, ask or section structure) in a comment.
    """
    from brindle import plan_rebase
    from brindle.plan_drafts import DraftGone, StaleDraft

    def stale_base() -> ServiceError:
        return ServiceError("stale_base", "that base isn't one brindle holds for this plan's live draft: "
                            "read it again with read_plan and revise from what it gives", 409)

    def stale_draft() -> ServiceError:
        return ServiceError("stale", "the live draft changed meanwhile; read it again with read_plan", 409)

    # A look is the text this very call read: it names no stored base, and needs none.
    looked = base if isinstance(base, Look) else None
    base_key = (None if looked else base, p["id"], replica.doc_id)
    with db.snapshot() as c:
        row = c.execute("SELECT texts FROM plan_draft_bases WHERE id=? AND plan_id=? AND doc_id=?",
                        base_key).fetchone() if isinstance(base, str) else None
        if row is None and (looked is None or looked.doc_id != replica.doc_id):
            raise stale_base()
        try:
            seq, present = replica.supervisor_snapshot(c)
        except DraftGone:
            raise stale_draft() from None
    texts = looked.texts if looked else json.loads(row["texts"])
    old = {s["id"]: s for s in was["sections"]}
    mine = {LEDE: lede, **{s["id"]: s["markdown"] for s in sections}}
    missed = [f"added {s['title']}" for s in sections if s["id"] not in old]
    # A draft keeps its sections: a removal is its text going, by the same
    # rule as any change, so text someone wrote there since the base stays
    # and its removal is the supervisor's suggestion.
    for sid, s in old.items():
        if sid not in mine:
            missed.append(f"removed {s['title']} (a live draft keeps the section: its text is cleared where "
                          "nobody changed it since, else suggested for removal)")
            mine[sid] = ""
    missed += [old[s["id"]]["title"] for s in sections if s["id"] in old
               and any(old[s["id"]].get(k) != s.get(k) for k in ("title", "kind", "caption"))]
    missed += changed
    todo = [sid for sid in [LEDE, *old] if sid in mine and sid in texts and mine[sid] != texts[sid]]
    # The Library keeps no text for an empty section: leaving one empty misses nothing.
    missed += [old[sid]["title"] for sid in old if mine.get(sid) and sid not in texts]
    edits, filed = [], []
    for sid in todo:
        if sid not in present:
            missed.append("the overview" if sid == LEDE else old[sid]["title"])
            continue
        result = plan_rebase.rebase(texts[sid], mine[sid], present[sid])
        if len(result.text) > MAX_SECTION:
            raise ServiceError("too_big", f"a section may be at most {MAX_SECTION // 1024} KB", 400)
        edits.extend((sid, h) for h in sorted(result.applied, key=lambda h: h.start, reverse=True))
        for collision in result.collisions:
            result = plan_rebase.apply_resolution(result, collision.id, "suggestion")
        filed.extend((sid, s) for s in result.suggestions if s.before != s.after)
    missed = list(dict.fromkeys(missed))

    def change(doc) -> None:
        for sid, h in edits:
            doc.replace(sid, h.start, h.end - h.start, h.text)

    def write(c: sqlite3.Connection) -> dict:
        if looked is None and not c.execute(
                "SELECT 1 FROM plan_draft_bases WHERE id=? AND plan_id=? AND doc_id=?", base_key).fetchone():
            raise stale_base()
        try:
            replica.supervise(c, change, expected_seq=seq)
        except (DraftGone, StaleDraft):
            raise stale_draft() from None
        for sid, s in filed:
            anchor = {"kind": "text", "section": sid, "start": s.start, "end": s.end, "quote": s.before}
            if not s.before:
                anchor.update(_context(replica.text(sid), s.start))
            tid = file_thread(c, p["id"], p["rev"], "suggestion", _with_cursor(replica, anchor), SUPERVISOR,
                              SUPERVISED, after=s.after)
            # These suggestions go up to the Library (shared_docs._unsent):
            # teammates wrote the words they would change.
            c.execute("UPDATE plan_threads SET from_supervisor=1 WHERE id=?", (tid,))
        if missed:
            note = ("The supervisor's revision also changed these, which a live draft can't hold, so they weren't "
                    f"applied: {', '.join(missed)}.")
            file_thread(c, p["id"], p["rev"], "comment", {"kind": "section", "section": was["sections"][0]["id"]},
                        SUPERVISOR, note[:visuals.MAX_NOTE])
        return {"applied": len(edits), "suggested": len(filed), "not_applied": missed}

    return write


# -- decisions ---------------------------------------------------------------------------


def confirm(db: DB, plan_id: str, rev: Any, decision: Any, option: Any, *, voter: str = PERSON) -> None:
    """The person's vote on a decision (Confirm A). It shapes the verdict's
    picks; like today's picks, it decides nothing until they approve or
    request changes."""
    p = _plan(db, plan_id)
    if p["state"] != "open":
        require_draft(db, p)
    _on_screen(p, rev)
    from brindle import plan_answers   # an own answer is picked like an option

    d = next((d for d in p["decisions"] if d["id"] == decision), None)
    if d is None or option not in plan_answers.choices(db.conn, p).get(d["id"], ()):
        raise ServiceError("invalid", "confirm one of this revision's decisions and one of its options", 400)
    with db.tx() as c:
        c.execute("INSERT INTO plan_votes (plan_id, decision_id, voter, option_id, rev, at) VALUES (?,?,?,?,?,?)"
                  " ON CONFLICT(plan_id, decision_id, voter) DO UPDATE SET option_id=excluded.option_id,"
                  " rev=excluded.rev, at=excluded.at", (p["id"], d["id"], voter, option, p["rev"], time.time()))
    _changed(db, p, p["rev"])


def _votes(db: DB, p: dict) -> dict[str, dict[str, str]]:
    """{decision: {voter: option}}, for this revision's decisions and options (own answers included) only."""
    from brindle import plan_answers

    valid = plan_answers.choices(db.conn, p)
    out: dict[str, dict[str, str]] = {}
    for r in db.conn.execute("SELECT decision_id, voter, option_id FROM plan_votes WHERE plan_id=?", (p["id"],)):
        if r["option_id"] in valid.get(r["decision_id"], ()):
            out.setdefault(r["decision_id"], {})[r["voter"]] = r["option_id"]
    return out


def confirmed(db: DB, p: dict) -> dict[str, str]:
    """The person's confirmed picks, which a verdict starts from."""
    return {d: v[PERSON] for d, v in _votes(db, p).items() if PERSON in v}


# -- what a verdict carries to the supervisor -------------------------------------------


def _snip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_SNIPPET else text[:MAX_SNIPPET - 1] + "…"


def _title(p: dict, cur: dict, anchor: dict) -> str:
    from brindle import plans

    if anchor["kind"] == "decision":
        d = next((d for d in cur["decisions"] if d["id"] == anchor["decision"]), None)
        name = f"Decision {anchor['decision']}" + (f" ({d['title']})" if d else "")
        return name + (f", option {anchor['option']}" if anchor.get("option") else "")
    if anchor["kind"] == "section":
        return plans.anchors(p).get(anchor["section"], anchor["section"])
    if anchor["section"] == LEDE:
        return "The overview"
    s = _section(cur, anchor["section"])
    title = s["title"] if s else anchor["section"]
    return f"the diagram in {title}" if anchor["kind"] == "diagram" else title


def pending(db: DB, p: dict, *, for_build: bool = False, again: int | None = None) -> tuple[list[str], list[str], list[int]]:
    """Feedback on the doc that hasn't reached the supervisor. Build carries
    the person's own open comments, suggestions and replies. A verdict also
    carries teammates' threads and edits since the supervisor's last revision. ``again``: the
    revision whose feedback went to a session that stopped before acting on it, carried once more. Returns the
    message's lines (with attachment references), the library record's lines
    (with file names) and the threads to mark sent with the verdict."""
    cur = revision(db, p["id"])
    message, record, ids = [], [], []
    rows = [dict(r) for r in db.conn.execute(
        # Questions go directly to the supervisor. System notes about failed delivery stay on the doc.
        # Resolving a comment hides its replies until reopened. Accepting a suggestion doesn't.
        "SELECT * FROM plan_threads AS t WHERE plan_id=? AND (author=? OR (? AND author LIKE ?))"
        " AND (sent_rev IS NULL OR sent_rev=?) AND status='open' AND question=0 AND failed_question_id IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM plan_threads AS parent WHERE parent.id=t.parent_id"
        " AND (parent.question=1 OR parent.status='resolved'))"
        " ORDER BY id", (p["id"], PERSON, not for_build, TEAMMATE + "%", again))]
    for t in rows:
        files = json.loads(t["attachments"])
        teammate = _shown_name(t) if t["author"].startswith(TEAMMATE) else None
        if t["kind"] == "reply":
            who = f"{teammate}'s" if teammate else "Their"
            line = f"{who} reply on thread #{t['parent_id']}: {t['body']}"
        else:
            where = _where(cur, json.loads(t["anchor"]))
            head = f"On \"{_title(p, cur, where)}\""
            if where["kind"] == "text":
                head += f" at \"{_snip(where['quote'])}\""
            elif where["kind"] == "diagram":
                head += _pin_words(cur, where)
            if teammate:
                head += f" (from {teammate})"
            if t["kind"] == "suggestion":
                line = f"{head}: they suggest \"{_snip(t['after'])}\"" + (f" ({t['body']})" if t["body"] else "")
            else:
                line = f"{head}: {t['body']}"
            line += f" [thread #{t['id']}]"
        message.append(" ".join([line, *(f["ref"] for f in files)]))
        record.append(line + "".join(f" (attached: {f['name']})" for f in files))
        ids.append(t["id"])
    if for_build:
        return message, record, ids
    last = db.conn.execute(f"SELECT MAX(rev) FROM plan_revisions WHERE plan_id=? AND author=? AND {REVISION}",
                           (p["id"], SUPERVISOR)).fetchone()[0] or 0
    for r in db.conn.execute("SELECT author, rev, source, changed FROM plan_revisions WHERE plan_id=?"
                             " AND (author=? OR author LIKE ?) AND rev>? AND discarded_at IS NULL ORDER BY rev",
                             (p["id"], PERSON, TEAMMATE + "%", last)):
        titles = [_title(p, cur, {"kind": "text", "section": s}) for s in json.loads(r["changed"])]
        how = "accepted a suggestion in" if r["source"] == "suggestion" else "edited"
        who = "They" if r["author"] == PERSON else teammate_names(db, p["id"]).get(r["author"][len(TEAMMATE):], "A teammate")
        line = (f"{who} {how} {', '.join(titles)} (r{r['rev']}); read the current text with "
                f"read_plan(plan_id=\"{p['id']}\") and revise that, passing the base it gives.")
        message.append(line)
        record.append(line)
    return message, record, ids


def mark_sent(c, ids: list[int], rev: int) -> None:
    """In the verdict's transaction: these threads went to the supervisor with it, ones sent
    before included, so a later verdict finds them all at the latest one's revision (pending's ``again``)."""
    if ids:
        c.execute(f"UPDATE plan_threads SET sent_rev=? WHERE id IN ({','.join('?' * len(ids))})", (rev, *ids))


# -- what the app shows -----------------------------------------------------------------


def _verdict_sent(t: dict) -> bool:
    return t["sent_rev"] is not None and not t["question"]


def _shown_name(t: dict) -> str | None:
    """A thread row's author by name: the one the Library wrote on it, else the member lookup's."""
    return t.get("written_name") or t.get("author_name") or ("A teammate" if t["author"].startswith(TEAMMATE) else None)


def _thread_dto(t: dict, cur: dict, replies: list[dict], replica=None) -> dict:
    out = {"id": t["id"], "kind": t["kind"], "rev": t["rev"], "author": t["author"], "text": t["body"],
           "author_name": _shown_name(t),
           "anchor": _where(cur, _followed(replica, json.loads(t["anchor"]), span=True)), "attachments": [f["name"] for f in
                                                                          json.loads(t["attachments"])],
           # A question's sent_rev is its delivery claim (claim_question): no verdict carried it.
           "status": t["status"], "sent": _verdict_sent(t), "at": t["created_at"],
           "resolved_by": t["resolved_by"], "resolved_by_name": t["resolved_by_name"], "resolved_at": t["resolved_at"],
           "question": bool(t["question"]),
           "replies": [{"id": r["id"], "author": r["author"], "text": r["body"], "at": r["created_at"],
                        "author_name": _shown_name(r),
                        "sent": _verdict_sent(r), "from_supervisor": bool(r["from_supervisor"]),
                        "question": bool(r["question"]), "failed_question_id": r["failed_question_id"],
                        "attachments": [f["name"] for f in json.loads(r["attachments"])]} for r in replies]}
    if t["kind"] == "suggestion":
        out.update(before=json.loads(t["anchor"])["quote"], after=t["after"])
    return out


def _revision_dto(r: dict) -> dict:
    from brindle.plans import _title

    return {"rev": r["rev"], "author": r["author"], "source": r["source"], "changed": r["changed"],
            "at": r["created_at"], "title": r.get("title") or _title(r["markdown"])}


def record_event(c, plan_id: str, key: str, kind: str, actor: str, at: float,
                 *, rev: int | None = None, version: int | None = None, observed: bool = False) -> None:
    """Append a confirmed action in its mutation's transaction; replay is harmless."""
    c.execute("INSERT OR IGNORE INTO plan_history_events"
              " (plan_id, event_key, kind, actor, rev, version, at, observed) VALUES (?,?,?,?,?,?,?,?)",
              (plan_id, key, kind, actor, rev, version, at, int(observed)))


def timeline(db: DB, plan_id: str) -> dict:
    """One timeline, newest first. Historical sign-offs survive withdrawal."""
    p = _plan(db, plan_id)
    revisions = {r["rev"]: r for r in _history(db, p)}
    events = [{"id": f"revision:{r['rev']}", "kind": "revision", "actor": r["author"],
               "rev": r["rev"], "version": None, "at": r["created_at"], "source": r["source"],
               "changed": r["changed"], **({"discarded": True} if r.get("discarded_at") is not None else {})}
              for r in revisions.values()]
    for event in events:
        n = event["rev"]
        previous = revisions.get(_baseline_rev(db, plan_id, n))
        if previous:
            event["summary"] = _change_summary(compare_revisions(revisions[n], previous)["changes"])
    events += [{"id": r["event_key"], "observed": bool(r["observed"]),
                **{k: r[k] for k in ("kind", "actor", "rev", "version", "at")},
                **({**dict(zip(("decision", "option"), r["event_key"].split(":")[1:3])),
                    "after_approval": r["event_key"].endswith(AFTER_APPROVAL)} if r["kind"] == PICK else {})}
               for r in db.conn.execute("SELECT * FROM plan_history_events WHERE plan_id=? AND kind<>?",
                                        (p["id"], DRAFT))]     # a draft is on the timeline as its revision
    return {"events": sorted(events, key=lambda e: (e["at"], e["id"]), reverse=True)}


def require_earlier(rev: int, against: int) -> None:
    """Refuse a comparison baseline that isn't earlier than the revision compared with it."""
    if against >= rev:
        raise ServiceError("invalid", "choose an earlier revision to compare with", 400)


def comparison(db: DB, plan_id: str, rev: Any, against: int | None = None) -> dict:
    """A revision against the preceding retained one, with spans the reader can mark in place.

    ``against`` names the baseline instead: any earlier revision that can be read, a discarded one too.

    A discarded draft is no baseline for a later revision, which wasn't written from it. Within a
    discarded draft each revision still compares with the one before it.
    Include removed sections and structural changes, even when the text is identical.
    A legacy revision with no retained baseline opens without invented additions.
    No draft or plan state changes while reading history.
    """
    p = _plan(db, plan_id)
    current = revision_dto(db, p["id"], rev)
    n = current["rev"]
    if against is not None:
        baseline = revision_dto(db, p["id"], str(against))
        require_earlier(n, against)
        return compare_revisions(current, baseline)
    retained = _baseline_rev(db, plan_id, n)
    previous = revision_dto(db, plan_id, str(retained)) if retained is not None else None
    return compare_revisions(current, previous)


def _baseline_rev(db: DB, plan_id: str, n: int) -> int | None:
    # After a discard, the next revision was written from the one the plan went back to (record_discard).
    # A discard from before that was recorded: a draft's first revision was written from the version it
    # was opened on (plans.start_draft).
    return db.conn.execute(
        "SELECT COALESCE((SELECT rev FROM plan_history_events WHERE plan_id=? AND event_key=?),"
        " (SELECT v.rev FROM plan_history_events e JOIN plan_versions v ON v.plan_id=e.plan_id"
        " AND v.version=e.version WHERE e.plan_id=? AND e.event_key=?),"
        f" (SELECT MAX(rev) FROM plan_revisions WHERE plan_id=? AND rev<? AND {REVISION}"
        " AND (discarded_at IS NULL OR EXISTS"
        " (SELECT 1 FROM plan_revisions WHERE plan_id=? AND rev=? AND discarded_at IS NOT NULL))))",
        (plan_id, f"{DISCARD}:{n}", plan_id, f"{DRAFT}:{n}", plan_id, n, plan_id, n)).fetchone()[0]


def _line_at(body: str, offset: int) -> tuple[int, str]:
    start = body.rfind("\n", 0, offset) + 1
    end = body.find("\n", offset)
    return start, body[start:end if end >= 0 else None]


def _span_lines(body: str, start: int, end: int):
    """Nonblank lines touched by one edit, with the position of its first changed word."""
    for match in re.finditer(r"[^\n]+", body[start:end]):
        part = match.group()
        if not part.strip():
            continue
        offset = start + match.start() + len(part) - len(part.lstrip())
        line_start, line = _line_at(body, offset)
        yield line_start, offset, line, line.strip() == part.strip()


def _change_summary(changes: list[dict]) -> list[dict]:
    """Name whole sections by title and show the edited line for a word-level change."""
    summary = []

    def add(kind: str, text: str) -> None:
        text = " ".join(text.split())
        summary.append({"kind": kind, "text": text[:159] + "…" if len(text) > 160 else text})

    for change in changes:
        old, new = change["before"], change["after"]
        if not old or not new:
            section = new or old
            add("added" if new else "removed", section["title"] or section["markdown"])
            continue
        if old["title"] != new["title"] or not change["spans"]:
            add("changed", new["title"])
        excerpts = {}
        for span in change["spans"]:
            size = max(len(span["before"].strip()), len(span["after"].strip()))
            before = list(_span_lines(old["markdown"], span["before_start"], span["before_end"]))
            after = list(_span_lines(new["markdown"], span["start"], span["end"]))
            for i in range(max(len(before), len(after))):
                if i < len(after):
                    start, offset, line, whole = after[i]
                    kind = "added" if whole and i >= len(before) else "changed"
                else:
                    start, offset, line, whole = before[i]
                    kind = "removed" if whole else "changed"
                    if not whole:
                        # Deleting part of a surviving line describes the resulting text.
                        offset = span["start"]
                        start, line = _line_at(new["markdown"], offset)
                if kind == "changed" and offset - start > 24:
                    # Prefer a nearby sentence boundary, otherwise start on a whole word.
                    context = new["markdown"][offset - 24:offset]
                    boundary = max(context.rfind(". "), context.rfind("! "), context.rfind("? "))
                    cut = boundary + 2 if boundary >= 0 else context.find(" ") + 1
                    if cut:
                        line = "…" + line[offset - 24 + cut - start:].strip()
                # Keep lines in document order and center each excerpt on its largest edit.
                key = kind, start
                if key not in excerpts or size >= excerpts[key][0]:
                    excerpts[key] = size, line or new["title"]
        for (kind, _), (_, line) in excerpts.items():
            add(kind, line)
    return summary


def compare_revisions(current: dict, previous: dict | None) -> dict:
    """Compare validated revisions from either the local plan or the Library."""
    n = current["rev"]
    baseline_available = previous is not None or n == 1
    before = {s["id"]: s for s in previous["sections"]} if previous else {}
    after = {s["id"]: s for s in current["sections"]}
    before = {LEDE: {"markdown": previous["lede"] if previous else "", "title": "Overview"}, **before}
    after = {LEDE: {"markdown": current["lede"], "title": "Overview"}, **after}

    def extra(r: dict | None) -> dict:
        if r is None:
            return {}
        out = {}
        for d in r["decisions"]:
            lines = [d.get("challenge") or "", f"Proposed option: {d['mine']}" if d.get("mine") else ""]
            for option in d["options"]:
                lines += [f"{option['id']}: {option['label']}", option.get("detail") or "",
                          *(f"+ {p}" for p in option.get("pros", [])),
                          *(f"− {p}" for p in option.get("cons", [])),
                          *option.get("touches", [])]
            out[f"decision:{d['id']}"] = {"title": d["title"], "markdown": "\n".join(filter(None, lines))}
        if r.get("ask"):
            out["ask"] = {"title": "Question", "markdown": r["ask"]}
        return out

    before.update(extra(previous))
    after.update(extra(current))
    changes = []
    for sid in dict.fromkeys([*after, *before]):
        old, new = before.get(sid), after.get(sid)
        if old == new or not baseline_available:
            continue
        left, right = (old or {}).get("markdown", ""), (new or {}).get("markdown", "")
        spans = [{"kind": kind, "before_start": a, "before_end": b, "start": x, "end": y,
                  "before": left[a:b], "after": right[x:y]}
                 for kind, a, b, x, y in textdiff.opcodes(left, right, autojunk=True)
                 if kind != "equal"]
        changes.append({"section": sid, "before": old, "after": new, "spans": spans})
    return {"revision": current, "previous": previous, "changes": changes,
            "baseline_available": baseline_available,
            "document": [{"id": sid, **s} for sid, s in after.items()]}


def revision_dto(db: DB, plan_id: str, rev: Any) -> dict:
    """One revision's full content, for reading an earlier one."""
    p = _plan(db, plan_id)
    n = int(rev) if isinstance(rev, str) and rev.isdigit() else 0
    # Discarding a draft moves the head back but keeps its later revisions readable.
    # Restore has a separate, strictly earlier source check in restore_source.
    r = revision(db, p["id"], n) if 1 <= n < 2**63 else None
    if r and n > p["rev"] and r.get("discarded_at") is None:
        r = None
    if r is None or db.conn.execute(f"SELECT 1 FROM plan_revisions WHERE plan_id=? AND rev=? AND NOT {REVISION}",
                                    (p["id"], n)).fetchone():
        raise ServiceError("not_found", "no such revision", 404)
    return detail(r)


def detail(r: dict) -> dict:
    """Stored revision ``r`` with its full text, as the reader takes it."""
    from brindle.service.dto import PlanRevisionDetailDTO

    return PlanRevisionDetailDTO(**_revision_dto(r), lede=r["lede"], sections=r["sections"], markdown=r["markdown"],
                                 decisions=r["decisions"], split=[], ask=r["ask"]).to_json()


def teammate_names(db: DB, plan_id: str) -> dict[str, str]:
    # One read: the member lookup's names first, then the names the Library wrote on threads, which win.
    return {r["sub"]: r["name"] for r in db.conn.execute(
        "SELECT sub, name, 0 AS o FROM plan_teammate_names WHERE plan_id=?"
        " UNION ALL SELECT substr(author, ?), written_name, id FROM plan_threads"
        " WHERE plan_id=? AND author LIKE ? AND written_name IS NOT NULL ORDER BY o",
        (plan_id, len(TEAMMATE) + 1, plan_id, TEAMMATE + "%"))}


def fields(db: DB, p: dict) -> dict:
    """The doc's part of a plan's DTO: the current revision's lede and
    sections (the live draft's text, when it has one), its decisions with
    their votes, every revision, the threads."""
    replica = draft(db, p)
    cur = _shown(db, p, revision(db, p["id"]), replica)
    from brindle import plan_answers

    votes = _votes(db, p)
    answers = plan_answers.dto(db.conn, p)
    decisions = []
    for d in p["decisions"]:
        mine = votes.get(d["id"], {})
        by_option: dict[str, list[str]] = {}
        for voter, option in sorted(mine.items()):
            by_option.setdefault(option, []).append(voter)
        decisions.append({**d, "votes": by_option, "confirmed": mine.get(PERSON), "answers": answers.get(d["id"], [])})
    rows = [dict(r) for r in db.conn.execute("SELECT * FROM plan_threads WHERE plan_id=? ORDER BY id", (p["id"],))]
    replies: dict[int, list[dict]] = {}
    for r in rows:
        if r["parent_id"] is not None:
            replies.setdefault(r["parent_id"], []).append(r)
    from brindle import plan_as_built, plans

    rows_of = db.plan_versions(p["id"])
    versions = _version_summaries(p, rows_of)
    return {"lede": cur["lede"], "sections": cur["sections"], "decisions": decisions,
            "phase": plans.phase_of(p, rows_of), "version": next((v for v in versions if not v.get("draft")), None),
            "versions": versions, "comparison": plan_as_built.dto(db, p, rows_of),
            "teammate_names": teammate_names(db, p["id"]),
            "revisions": [_revision_dto(r) for r in _history(db, p)],
            "threads": [_thread_dto(t, cur, replies.get(t["id"], []), replica) for t in rows
                        if t["parent_id"] is None],
            "can_edit": p["state"] == "open"}


# -- drafts and versions (docs/design/plan-versions.md) ---------------------------------


def require_draft(db: DB, p: dict) -> None:
    """Refuse a text change unless plan ``p``'s current revision is an open draft
    (``frozen`` on a version out for approval or building: start a draft first;
    ``archived`` on an earlier version, which is read-only). Replaces _editable's state
    checks for every write path (edit, accept, restore, supervise)."""
    if p["state"] == "approved":
        raise ServiceError("approved", "this plan is approved; start a new draft to change it", 409)
    if p["state"] != "open":
        raise ServiceError("redirected", "the supervisor is revising this plan; edit its next revision", 409)
    versions = db.plan_versions(p["id"])
    version = next((v for v in reversed(versions) if v["rev"] == p["rev"]), None)
    if version is None:
        return
    if version is not versions[-1]:
        raise ServiceError("archived", f"version {version['version']} is archived and read-only", 409)
    raise ServiceError("frozen", f"this is version {version['version']}, frozen for approval; start a new draft "
                                 "to change it", 409)


def discard_draft_revisions(c: sqlite3.Connection, plan_id: str, keep_rev: int, at: float) -> list[int]:
    """Mark the draft's revisions after ``keep_rev`` (the latest version's) discarded
    (plan_revisions.discarded_at), keeping them as history, and return their numbers."""
    return sorted(r[0] for r in c.execute(
        "UPDATE plan_revisions SET discarded_at=? WHERE plan_id=? AND rev>? AND discarded_at IS NULL RETURNING rev",
        (at, plan_id, keep_rev)).fetchall())


def record_discard(c: sqlite3.Connection, plan_id: str, next_rev: int, keep_rev: int, at: float) -> None:
    """Keep, in the discard's transaction, that revision ``next_rev`` will be written from ``keep_rev``.
    A second discard before any new revision (its version withdrawn meanwhile) replaces the first's."""
    c.execute("INSERT INTO plan_history_events (plan_id, event_key, kind, actor, rev, at) VALUES (?,?,?,?,?,?)"
              " ON CONFLICT(plan_id, event_key) DO UPDATE SET rev=excluded.rev, at=excluded.at",
              (plan_id, f"{DISCARD}:{next_rev}", DRAFT, PERSON, keep_rev, at))


def _version_summary(v: dict, latest: bool) -> dict:
    """Version row ``v`` as a list entry: every version but the latest is ``archived`` (read-only)."""
    return {"version": v["version"], "rev": v["rev"], "state": v["state"] if latest else "archived",
            "latest": latest, "asked_by": v["asked_by"], "asked_at": v["asked_at"],
            # Only the person approves a version (plans.approve_version).
            "approved_by": PERSON if v["approved_at"] is not None else None,
            "approved_at": v["approved_at"], "built_at": v["built_at"],
            "as_built": v["as_built_commit"] is not None, "as_built_commit": v["as_built_commit"],
            "as_built_by": v["as_built_by"]}


def _version_summaries(p: dict, versions: list[dict]) -> list[dict]:
    from brindle.plans import _draft_open

    out = [_version_summary(v, v is versions[-1]) for v in reversed(versions)]
    if _draft_open(p, versions[-1] if versions else None):
        out.insert(0, {"version": None, "rev": p["rev"], "state": "draft", "draft": True})
    return out


def version_dto(db: DB, plan_id: str, version: Any) -> dict:
    """Version ``version`` as the reader shows it, read-only: its frozen revision's text,
    its state (``archived`` for every version but the latest), who asked, who approved and
    when it built. The reader's version picker lists them (the plan's ``versions``). One approved while
    another machine held the plan is read from the Library (``rev`` is then the Library's)."""
    from brindle import plan_ownership, plans
    from brindle.service.dto import PlanVersionDTO

    p = _plan(db, plan_id)
    n = int(version) if isinstance(version, str) and version.isdigit() else version
    if not isinstance(n, int) or isinstance(n, bool):
        raise ServiceError("invalid", "version is a number from 1", 400)
    versions = db.plan_versions(p["id"])
    v = next((v for v in versions if v["version"] == n), None)
    there = plan_ownership.library_version(db, p, n, v)
    if there is not None:
        return PlanVersionDTO(version=n, plan_id=p["id"], **{**there, "split": []}).to_json()
    if v is None:
        raise ServiceError("not_found", f"this plan has no version {n}", 404)
    r = revision(db, p["id"], v["rev"])
    return PlanVersionDTO(**_version_summary(v, v is versions[-1]), plan_id=p["id"], lede=r["lede"],
                          sections=r["sections"],
                          markdown=r["markdown"], decisions=r["decisions"], split=[], ask=r["ask"],
                          title=r.get("title")).to_json()
