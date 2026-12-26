"""Offline suggestions for an Inbox question. Indexed text is display data."""

from __future__ import annotations

import json
import re
from collections import OrderedDict
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from threading import Lock
from time import monotonic
from typing import Literal

from brindle import company_identity, kb, paths, plans, signin_pause, visuals
from brindle.db import DB, _file_id
from brindle.pro.orgkey import normalize_remote
from brindle.redact import mask

Kind = Literal["document", "plan", "session"]
Source = tuple[Kind, int | str]


@dataclass(frozen=True)
class RelatedTarget:
    kind: Literal["document", "local_plan", "shared_plan", "session"]
    id: int | str
    section: str | None = None
    repo: str | None = None
    revision: int | None = None


@dataclass(frozen=True)
class RelatedResult:
    kind: Kind
    title: str
    snippet: str
    target: RelatedTarget
    requires_claude_identity: bool = False


@dataclass(frozen=True)
class _Match:
    result: RelatedResult
    score: tuple[bool, int, int]
    version: str
    chunk_id: str | None = None


_WORD = re.compile(r"[^\W_]+")
_DOTTED_TOKEN = re.compile(r"[\w-]+(?:\.[\w-]+)+")
_URL_HOST = re.compile(r"\b(?:https?://|www\.)[\w.-]+", re.I)
_DOMAIN_SUFFIXES = frozenset({"com", "dev", "edu", "gov", "io", "net", "org", "uk"})
_FILE_EXTENSIONS = frozenset("""
    bash bat c cc cfg cmake conf cpp cs css csv dart env ex exs go gradle h hpp html ini java js json jsonl jsx
    kt lock lua markdown md mjs mm mod php plist proto ps1 py rb rst rs scala scss sh sql sum svg swift tf toml
    ts tsx txt vue xml yaml yml zsh
""".split())
_PR = re.compile(r"(?:\b(?:pr|pull request)\s*#?\s*|(?<!\w)#|/pull/)([0-9]+)\b", re.I)
_COMMON = frozenset("""
    about after again all also and any are back because been before being both but can change changes could
    did does doesn doing don done each else even file files find first for from get give going good had has have help her
    here him his how into isn its just know latest like look make many may more most much need new not now off one only
    other our out over
    please plan plans question really same see should show some still take tell than that the their them
    then there these they thing things this those through time too under use used using want was way well
    were what when where which while who why will with work would yes yet you your
""".split())
_BUDGET = 0.2
_SEARCH_BUDGET = 1.0
_MAX_ACTIVE = 2
_MAX_CACHED = 128
_MAX_MATCHES = 24
_pool = ThreadPoolExecutor(max_workers=_MAX_ACTIVE, thread_name_prefix="inbox-related")
_lock = Lock()
_active: set[tuple] = set()
_cache: OrderedDict[tuple, list[_Match]] = OrderedDict()


def related(db: DB, question: str, *, repo_root: str, person: str | None,
            quote: str | None = None, source: Source | None = None,
            repo_key: str | None = None, readable_shared_plans: Collection[str] = (),
            claude_identity: str | None = None, deadline: float | None = None) -> list[RelatedResult] | None:
    """Find up to three destinations, explicit references first.

    Return None when the lookup cannot complete, and [] after a completed lookup with no readable match.
    ``person`` is the verified Brindle account ID, or None when signed out.
    Supply the caller's resolved KB repo key for repos indexed by remote;
    otherwise the checkout path is the key. ``source`` is the item's own
    (kind, ID). ``readable_shared_plans`` contains Library document IDs the
    caller has already confirmed this person can read for this request.
    ``claude_identity`` is the verified provider identity for this request.
    Protected sessions require that identity to match their recorded owner.
    """
    now = monotonic()
    deadline = min(now + _BUDGET, deadline) if deadline is not None else now + _BUDGET
    if now >= deadline:
        return None
    if not repo_root or not (question.strip() or (quote or "").strip()):
        return []
    key = (db.path, repo_root, repo_key if repo_key is not None else str(Path(repo_root).resolve()), person, claude_identity,
           kb.content_hash(json.dumps([question, quote])))
    shared = frozenset(readable_shared_plans) if person else frozenset()
    with _lock:
        if key in _active or len(_active) >= _MAX_ACTIVE:
            return None
        _active.add(key)
    try:
        job = _pool.submit(copy_context().run, _lookup, key, question, quote, source, shared, deadline)
    except RuntimeError:
        with _lock:
            _active.remove(key)
        return None
    try:
        remaining = max(0, deadline - monotonic())
        return job.result(timeout=remaining)
    except Exception:  # noqa: BLE001 - an optional suggestion must never break the Inbox
        return None


def inbox_deadline() -> float:
    """One budget for all suggestions on a single Inbox read."""
    return monotonic() + _BUDGET


def _lookup(key: tuple, question: str, quote: str | None, source: Source | None,
            shared: frozenset[str], deadline: float) -> list[RelatedResult] | None:
    db_path, repo, repo_key, person, claude_identity, _ = key
    try:
        file_id = _file_id(db_path)
        # Own a connection outside the request reader pool. The caller can
        # release its reader independently when its budget expires.
        db = DB(db_path)
        try:
            db.conn.execute("PRAGMA query_only=ON")
            identities = _identities()
            plans_enabled = visuals.enabled()
            # Bind the marker and the search to one committed state. End this
            # snapshot before revalidating so changes during a search count.
            with db.snapshot() as conn:
                revision = conn.execute("SELECT revision FROM inbox_related_revision").fetchone()[0]
                cache_key = (*key, file_id, revision, plans_enabled,
                             json.dumps(identities, sort_keys=True))
                with _lock:
                    matches = _cache.get(cache_key)
                    if matches is not None:
                        _cache.move_to_end(cache_key)
                if matches is None:
                    search_deadline = monotonic() + _SEARCH_BUDGET
                    matches = _search(db, repo, repo_key, person, claude_identity, f"{question}\n{quote or ''}",
                                      identities, plans_enabled, search_deadline)
                    if matches is None or monotonic() >= search_deadline:
                        return None
                    with _lock:
                        _cache[cache_key] = matches
                        if len(_cache) > _MAX_CACHED:
                            _cache.popitem(last=False)
            if monotonic() >= deadline:
                return None
            results = _readable(db, repo, repo_key, person, claude_identity, matches, source, shared, deadline)
            return results if monotonic() < deadline else None
        finally:
            db.conn.close()
    finally:
        with _lock:
            _active.remove(key)


def _terms(text: str) -> set[str]:
    text = _URL_HOST.sub(" ", text.casefold())
    text = _DOTTED_TOKEN.sub(
        lambda token: " " if token.group().rsplit(".", 1)[-1] in _DOMAIN_SUFFIXES else token.group(), text)
    return {w for w in _WORD.findall(text) if len(w) >= 3 and not w.isdecimal()} - _COMMON


def _is_file(name: str) -> bool:
    return name.rsplit(".", 1)[-1] in _FILE_EXTENSIONS


def _safe(value: str) -> str:
    return mask(kb.redact(value)) if not kb.quarantine_reason(value) else ""


def _match(kind: Kind, target: RelatedTarget, title: str, body: str, terms: set[str], explicit: str,
           version: str, *, chunk_id: str | None = None) -> _Match | None:
    if not title:
        return None
    title_hits = _terms(title) & terms
    hits = title_hits | (_terms(body) & terms)
    if not explicit and len(hits) < 2:
        return None
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    reference = explicit.casefold()
    line = max(lines, key=lambda line: (bool(reference and reference in line.casefold()),
                                        len(_terms(line) & terms)), default="")
    line_hits = len(_terms(line) & terms)
    if (not reference or reference not in line.casefold()) and (not line_hits or line_hits < len(title_hits)):
        line = explicit or title
    return _Match(RelatedResult(kind, title, line[:240], target),
                  (bool(explicit), len(hits), len(title_hits)), version, chunk_id)


def _identities() -> dict | None:
    state = signin_pause._read_state()
    identities = state.get("identity", {}) if state is not None else None
    return identities if isinstance(identities, dict) else None


def _identity_allows(kind: Kind, row, identities: dict, claude_identity: str | None, person: str | None) -> bool:
    if row["root_id"] in identities:
        recorded = identities[row["root_id"]]
        return isinstance(recorded, str) and company_identity.matches(recorded, claude_identity)
    if kind == "plan" and row["kept"]:
        return bool(row["owner"]) or (row["owner"] == "" and person is None)
    return True


def _plans(db: DB, repo: str, person: str | None, target: str | None = None):
    sql = ("SELECT p.id, p.root_id, v.title, p.markdown AS body, p.rev, p.owner,"
           f" (p.rev>0 AND {plans.ENDED_SESSION_SQL}) AS kept,"
           " COALESCE(s.doc_id, NULLIF(p.library_doc_id,'')) AS shared_id,"
           " CASE WHEN s.doc_id IS NOT NULL THEN NULLIF(s.remote_rev,0) END AS shared_rev, s.access_refused"
           " FROM plans p JOIN visuals v ON v.id=p.id"
           " LEFT JOIN agents a ON a.id=p.root_id LEFT JOIN plan_shares s ON s.plan_id=p.id"
           " LEFT JOIN supervisor_accounts sa ON sa.agent_id=p.root_id"
           f" WHERE {paths.sql_same('v.repo_root')} AND v.kind='plan'"
           " AND (COALESCE(NULLIF(p.owner,''), NULLIF(s.owner,''), sa.owner) IS NULL"
           " OR COALESCE(NULLIF(p.owner,''), NULLIF(s.owner,''), sa.owner)=?)")
    args = (paths.sql_arg(repo), person)
    if target is not None:
        return db.conn.execute(sql + " AND p.id=?", (*args, target)).fetchall()
    return db.conn.execute(sql + " ORDER BY p.updated_at DESC, p.id", args)


def _sessions(db: DB, repo: str, person: str | None, target: str | None = None):
    sql = ("SELECT a.id, a.id AS root_id, COALESCE(NULLIF(a.name,''), NULLIF(g.goal,''), w.name) AS title,"
           " COALESCE(g.goal,'') AS body, (SELECT json_group_array(url) FROM (SELECT pr.url FROM session_prs pr"
           " WHERE pr.root_id=a.id AND pr.url IS NOT NULL ORDER BY pr.branch)) AS urls"
           " FROM agents a JOIN workspaces w ON w.id=a.workspace_id LEFT JOIN autopilot g ON g.root_id=a.id"
           " LEFT JOIN supervisor_accounts sa ON sa.agent_id=a.id"
           f" WHERE {paths.sql_same('w.repo_root')} AND a.parent_id IS NULL AND a.mode='interactive'"
           " AND (sa.owner IS NULL OR sa.owner=?)")
    args = (paths.sql_arg(repo), person)
    if target is not None:
        return db.conn.execute(sql + " AND a.id=?", (*args, target)).fetchall()
    return db.conn.execute(sql + " ORDER BY a.created_at DESC, a.id", args)


def _version(kind: Kind, row) -> str:
    # Keep destination access out of the content stamp. It is checked on every read.
    detail = row["rev"] if kind == "plan" else row["urls"]
    return kb.content_hash(json.dumps([row["id"], row["root_id"], row["title"], row["body"], detail]))


def _documents(db: DB, repo_key: str, files: set[str], chunks: list[str]):
    match = "c.id IN (SELECT value FROM json_each(?))"
    args = (repo_key, json.dumps(chunks))
    if files:
        match += (" OR EXISTS (SELECT 1 FROM json_each(?) f WHERE lower(d.external_id)=f.value"
                  " OR substr(lower(d.external_id), -length(f.value)-1)='/' || f.value)")
        args += (json.dumps(sorted(files)),)
    return db.conn.execute(
        "SELECT d.id, d.title, d.external_id, d.content_hash, c.id AS chunk_id, c.heading_path, c.text"
        " FROM kb_chunks c JOIN kb_docs d ON d.id=c.doc_id JOIN kb_sources s ON s.id=d.source_id"
        " WHERE s.repo_key=? AND s.kind='folder' AND s.visibility='repo' AND NOT d.tombstoned"
        f" AND c.quarantined IS NULL AND ({match}) ORDER BY d.id, c.rowid", args)


def _search(db: DB, repo: str, repo_key: str, person: str | None, claude_identity: str | None,
            text: str, identities: dict | None, plans_enabled: bool, deadline: float) -> list[_Match] | None:
    terms = _terms(text)
    files = {name for name in _DOTTED_TOKEN.findall(_URL_HOST.sub(" ", text.lower())) if _is_file(name)}
    prs = set(_PR.findall(text))
    phrase = " " + " ".join(_WORD.findall(text.casefold())) + " "
    matches = []
    if files or len(terms) >= 2:
        sources = [row["id"] for row in db.conn.execute(
            "SELECT id FROM kb_sources WHERE repo_key=? AND kind='folder' AND visibility='repo'", (repo_key,))]
        hits = kb.search(db, repo_key, " ".join(sorted(terms)[:32]), sources=sources, k=_MAX_MATCHES)
        for row in _documents(db, repo_key, files, [hit["chunk_id"] for hit in hits]):
            if monotonic() >= deadline:
                return None
            name = PurePosixPath(row["external_id"]).name
            body = _safe(row["text"])
            explicit = _safe(name) if name.lower() in files else _file_reference(body, files)
            section = _safe(row["heading_path"])
            if row["heading_path"] and not section:
                continue
            target = RelatedTarget("document", row["id"], section=section or None, repo=repo)
            hit = _match("document", target, _safe(row["title"] or name), body,
                         terms, explicit, row["content_hash"], chunk_id=row["chunk_id"])
            if hit:
                matches.append(hit)

    if identities is not None:
        path_key = paths.same(repo_key, Path(repo).resolve())     # no remote: the key is the folder (knowledge.repo_key)
        for kind, rows in (("plan", _plans(db, repo, person) if plans_enabled else ()),
                           ("session", _sessions(db, repo, person))):
            for row in rows:
                if monotonic() >= deadline:
                    return None
                if not _identity_allows(kind, row, identities, claude_identity, person):
                    continue
                title = _safe(row["title"])
                exact = " " + " ".join(_WORD.findall(title.casefold())) + " "
                explicit = title if kind == "plan" and _terms(title) and exact in phrase else ""
                if kind == "session" and prs:
                    numbers = {number for url in json.loads(row["urls"])
                               if path_key or normalize_remote(url.split("/pull/")[0]) == repo_key
                               for number in _PR.findall(url)}
                    if found := sorted(prs & numbers):
                        explicit = f"#{found[0]}"
                body = row["body"]
                # First screen for relevance, then rank only the safe text.
                if explicit or _file_reference(body, files) or len((_terms(title) | _terms(body)) & terms) >= 2:
                    safe_body = kb._safe_text(body) or ""
                    if title in body and title not in safe_body:
                        continue
                    explicit = explicit or _file_reference(safe_body, files)
                    target = (RelatedTarget("local_plan", row["id"], repo=repo, revision=row["rev"])
                              if kind == "plan" else RelatedTarget("session", row["id"], repo=repo))
                    hit = _match(kind, target, title, safe_body, terms, explicit, _version(kind, row))
                    if hit:
                        matches.append(hit)
    unique = {}
    for match in sorted(matches, key=lambda match: match.score, reverse=True):
        unique.setdefault((match.result.kind, match.result.target.id), match)
    return list(unique.values())[:_MAX_MATCHES]


def _file_reference(body: str, files: set[str]) -> str:
    if not files:
        return ""
    return next((name for name in _DOTTED_TOKEN.findall(_URL_HOST.sub(" ", body)) if name.lower() in files), "")


def _readable(db: DB, repo: str, repo_key: str, person: str | None, claude_identity: str | None, matches: list[_Match],
              source: Source | None, shared: frozenset[str], deadline: float) -> list[RelatedResult] | None:
    candidates = []
    excluded = (source[0], str(source[1])) if source is not None else None
    identities = _identities()
    seen = set()
    for match in matches:
        if monotonic() >= deadline:
            return None
        result = match.result
        if (result.kind, str(result.target.id)) == excluded:
            continue
        if result.kind == "document":
            if not _document_open(db, repo_key, match):
                continue
        else:
            result = _local_result(db, repo, person, claude_identity, match, identities, shared, excluded)
        if result is None or (result.target.kind, result.target.id) in seen:
            continue
        candidates.append(match)
        seen.add((result.target.kind, result.target.id))
        if len(candidates) == 3:
            break
    # Opening a document can take a filesystem read. Check local ownership again
    # after those reads so a change while they were in progress takes effect.
    identities = _identities()
    results = []
    seen.clear()
    for match in candidates:
        result = match.result
        if result.kind != "document":
            result = _local_result(db, repo, person, claude_identity, match, identities, shared, excluded)
        if result is not None and (result.target.kind, result.target.id) not in seen:
            results.append(result)
            seen.add((result.target.kind, result.target.id))
    return results


def _local_result(db: DB, repo: str, person: str | None, claude_identity: str | None, match: _Match,
                  identities: dict | None, shared: frozenset[str], excluded: tuple[Kind, str] | None) -> RelatedResult | None:
    if identities is None or (match.result.kind == "plan" and not visuals.enabled()):
        return None
    result = match.result
    target = str(result.target.id)
    rows = _plans(db, repo, person, target) if result.kind == "plan" else _sessions(db, repo, person, target)
    if (not rows or not _identity_allows(result.kind, rows[0], identities, claude_identity, person)
            or _version(result.kind, rows[0]) != match.version):
        return None
    if rows[0]["root_id"] in identities:
        result = replace(result, requires_claude_identity=True)
    if result.kind == "plan" and (shared_id := rows[0]["shared_id"]):
        if excluded == ("plan", shared_id):
            return None
        if shared_id in shared and not rows[0]["access_refused"]:
            return replace(result, target=RelatedTarget("shared_plan", shared_id, repo=repo,
                                                         revision=rows[0]["shared_rev"]))
    return result


def _document_open(db: DB, repo_key: str, match: _Match) -> bool:
    result = match.result
    row = next(_documents(db, repo_key, set(), [match.chunk_id]), None)
    if row is None or row["id"] != result.target.id or row["content_hash"] != match.version:
        return False
    doc = kb.document(db, repo_key, row["id"])
    if doc is None or _safe(doc["title"] or PurePosixPath(row["external_id"]).name) != result.title:
        return False
    name = PurePosixPath(row["external_id"])
    if result.title not in {_safe(name.name), _safe(name.stem)} and not any(
            heading.group(2) == result.title for heading in map(kb._HEADING.match, doc["text"].splitlines()) if heading):
        return False
    labels = {result.title[:240], _safe(name.name)[:240]}
    return any((chunk.heading_path or None) == result.target.section
               and (result.snippet in labels or any(line.strip().startswith(result.snippet)
                                                   for line in chunk.text.splitlines()))
               for chunk in kb.chunk_markdown(doc["text"]))
