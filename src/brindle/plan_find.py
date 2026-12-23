"""Find plans and recover them into a supervisor's session."""
from __future__ import annotations

from contextlib import suppress
from urllib.parse import urlencode

from brindle import agents, identity_lock, paths, plans, sessions, tmux, visuals
from brindle.db import Agent, DB
from brindle.service.errors import ServiceError


def _local_rows(db: DB, *, root_id: str | None = None, repo_root: str | None = None,
                plan_id: str | None = None) -> list[dict]:
    """This machine's plans that the current account and Claude identity may see."""
    sql = ("SELECT p.id, p.root_id, p.rev, v.title, p.owner, s.owner AS shared_owner, "
           "COALESCE(NULLIF(p.library_doc_id, ''), s.doc_id) AS library_doc_id, s.doc_id AS shared_id "
           "FROM plans p JOIN visuals v ON v.id=p.id LEFT JOIN plan_shares s ON s.plan_id=p.id WHERE 1=1")
    args = []
    if plan_id is not None:
        sql += " AND p.id=?"
        args.append(plan_id)
    if root_id is not None:
        sql += " AND p.root_id=?"
        args.append(root_id)
    if repo_root is not None:
        sql += f" AND {paths.sql_same('v.repo_root')}"
        args.append(paths.sql_arg(repo_root))
    return _visible(db, [dict(row) for row in db.conn.execute(sql + " ORDER BY p.created_at DESC, p.id", args)])


def _visible(db: DB, rows: list[dict]) -> list[dict]:
    """The same boundary as the Library listing and archive."""
    from brindle.pro import shared_docs

    if not rows:
        return rows
    account = shared_docs.account()
    hidden = plans.hidden_kept_plans(db, [row["id"] for row in rows], account=account)
    return [row for row in rows
            if row["id"] not in hidden
            and (row["owner"] or row["shared_owner"]) in (None, "", account)
            and not identity_lock.locked_by(row["root_id"])]


def _summary(db: DB, row: dict) -> dict:
    return {"id": row["id"], "title": row["title"], "phase": plans.phase(db, row["id"]),
            "session": row["root_id"], "library_doc_id": row["library_doc_id"]}


def listed(db: DB, *, root_id: str | None = None, repo_root: str | None = None) -> list[dict]:
    return [_summary(db, row) for row in _local_rows(db, root_id=root_id, repo_root=repo_root)]


def shown(db: DB, repo_root: str, plan_id: str) -> tuple[dict, str] | None:
    for row in _local_rows(db, repo_root=repo_root):
        if row["id"] == plan_id:
            return _summary(db, row), plans.get(db, plan_id)["markdown"]
    return None


def line(plan: dict) -> str:
    return (f"{plan['id']}  {plan['title']}  {plan['phase']}  "
            f"session {plan['session']}  Library {plan['library_doc_id'] or '—'}")


def _matches(rows: list[dict], query: str, root_id: str) -> tuple[int, list[dict]]:
    ranked = []
    folded = query.casefold()
    for row in rows:
        title = (row.get("title") or "").casefold()
        if query in (row["id"], row.get("library_doc_id"), row.get("shared_id"), row.get("source_id")):
            rank = 0
        elif folded == title:
            rank = 1
        elif folded in title:
            rank = 2
        else:
            continue
        ranked.append(((rank, row.get("root_id") != root_id), row))
    if not ranked:
        return 3, []
    best = min(rank for rank, _ in ranked)
    return best[0], [row for rank, row in ranked if rank == best]


def _single(hits: list[dict]) -> dict:
    if len(hits) > 1:
        choices = ", ".join(f"{row['title']} ({row['id']})" for row in hits)
        raise ServiceError("ambiguous", f"Several plans match. Use a plan or Library id: {choices}", 409)
    return hits[0]


def _adopt(db: DB, row: dict, root_id: str, repo_root: str) -> dict:
    pages = []
    try:
        with db.tx() as c:
            plan = c.execute("SELECT root_id FROM plans WHERE id=?", (row["id"],)).fetchone()
            if plan is None:
                raise ServiceError("not_found", "That plan was removed while finding it.", 404)
            # The account or sign-in may have changed since the plan was matched.
            if not _local_rows(db, plan_id=row["id"]):
                raise ServiceError("not_found", "no such plan", 404)
            old_id = plan["root_id"]
            if old_id != root_id:
                old = db.get_agent(old_id)
                if old and _live(db, old):
                    name = f" ({old.name})" if old.name else ""
                    raise ServiceError("plan_live", f"Plan {row['id']} belongs to live supervisor {old_id}{name}.", 409)
                moved = sessions._move_plans(c, old_id, root_id, plan_id=row["id"], repo_root=repo_root)
                if not moved:
                    raise ServiceError("open_plan", f"Session {root_id} already has an open plan.", 409)
                try:
                    sessions._move_pages(old_id, root_id, moved, pages, target_repo=repo_root)
                except OSError as e:
                    raise ServiceError("plan_pages", f"Couldn't move the saved pages of plan {row['id']}.", 409) from e
    except BaseException:
        for src, dst in reversed(pages):
            with suppress(OSError):
                dst.rename(src)
        raise
    return _summary(db, {**row, "root_id": root_id})


def _live(db: DB, owner: Agent) -> bool:
    if not owner.tmux_window:
        return agents.alive_or_starting(owner)
    try:
        panes = agents.own_panes(owner)
    except tmux.TmuxError as e:
        raise ServiceError("busy", f"Couldn't determine whether supervisor {owner.id} is live.", 503) from e
    return agents.is_alive(owner, panes) and agents.owns_pane(db, owner, agents.pane_owners(db, panes))


def _library_matches(query: str, owner: str, root_id: str) -> tuple[int, list[dict]]:
    from brindle import keystore
    from brindle.pro import analysis_docs, auth, local_library

    kept = local_library.records()
    rows = {d["doc_id"]: {**d, "local": True, "shared_id": d.get("server_id")} for d in kept}
    params = urlencode({"scope_kind": "user", "scope_id": owner})
    try:
        docs = analysis_docs.api("GET", f"/analysis-docs?{params}").get("docs") or []
    except (RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        docs = []
        failure = e
    else:
        failure = None
    server_ids = {d.get("server_id") for d in kept}
    for doc in docs:
        if isinstance(doc, dict) and doc.get("doc_id") and doc["doc_id"] not in server_ids:
            rows.setdefault(doc["doc_id"], doc)
    candidates = [{**d, "id": d["doc_id"], "source_id": (d.get("source") or {}).get("ref")}
                  for d in rows.values() if d.get("kind") == "design" or (d.get("source") or {}).get("kind") == "goal"]
    rank, hits = _matches(candidates, query, root_id)
    if rank > 1 and failure is not None:     # the unread list may hold a better match than a partial one
        raise failure
    return rank, hits


def _file_view(doc: dict) -> dict:
    markdown = next((f["md"] for f in doc.get("files") or []
                     if isinstance(f, dict) and isinstance(f.get("md"), str)), "")
    return {"rev": doc.get("version", 1), "markdown": markdown}


def _library_plan(db: DB, hit: dict, owner: str, root_id: str, repo_root: str, org_id: str | None) -> dict:
    from brindle import keystore, plan_ownership
    from brindle.daemon.routes_actions import upstream_error
    from brindle.pro import analysis_docs, auth

    doc_id, server_id = hit["id"], hit.get("shared_id")
    aliases = {doc_id, server_id} - {None}
    rows = _local_rows(db)
    linked = [row for row in rows if aliases.intersection((row["library_doc_id"], row["shared_id"]))]
    if linked:
        own = [row for row in linked if row["root_id"] == root_id]
        return _adopt(db, _single(own or linked), root_id, repo_root)
    if original := next((row for row in rows if row["id"] == hit.get("source_id")), None):
        return _adopt(db, original, root_id, repo_root)

    try:
        local = bool(hit.get("local"))
        file_view = local
        if local:
            view = _file_view(hit)
        else:
            path = analysis_docs._doc_path(doc_id)
            try:
                view = analysis_docs.api("GET", path + "/design")
            except analysis_docs.Refused as e:
                if e.status != 404:
                    raise
                view, file_view = _file_view(analysis_docs.api("GET", path)), True
        ownership = view.get("ownership") or {}
        builder = ((ownership.get("build") or {}).get("by") or ownership.get("owner") or {})
        if builder.get("id") and builder["id"] != owner:
            raise ServiceError("plan_owned", f"Library plan {doc_id} belongs to {builder.get('name') or builder['id']}.",
                               409)
        if type(view.get("rev")) is not int:
            raise ServiceError("upstream", "The Library did not return a plan revision.", 502)
        plan_id = plan_ownership.recover_draft(db, doc_id, {**view, "title": hit.get("title")}, root_id=root_id,
                                               owner=owner, source_id=hit.get("source_id"), server_id=server_id,
                                               local=local, org_id=org_id, file_view=file_view)
    except (RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        raise upstream_error(e) from e
    # recover_draft returns an existing link whoever owns it.
    row = next((row for row in _local_rows(db) if row["id"] == plan_id), None)
    if row is None:
        raise ServiceError("not_found", "no such plan", 404)
    return _adopt(db, row, root_id, repo_root)


def find(db: DB, caller: Agent | None, query: str) -> dict:
    from brindle import keystore
    from brindle.daemon.routes_actions import _docs_entitlement, upstream_error
    from brindle.pro import auth

    visuals.require_enabled()
    root, ws = visuals._session(db, caller)
    if caller.id != root.id:
        raise ServiceError("forbidden", "Only the session's supervisor can find plans.", 403)
    query = query.strip()
    if not query:
        raise ServiceError("invalid", "Give a title, plan id or Library document id.", 400)
    local_rank, local = _matches(_local_rows(db), query, root.id)
    if local_rank == 0:
        return _adopt(db, _single(local), root.id, ws.repo_root)
    try:
        ent = _docs_entitlement(ws.repo_root)
        library_rank, library = _library_matches(query, ent.sub, root.id)
    except (ServiceError, RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        # A failed call says nothing of what the Library holds, so only an exact local match stands.
        # With no Library at all (signed out, no plan, air gap), the local plans are all there is.
        no_library = isinstance(e, ServiceError) and e.code == "not_entitled"
        if not local or (local_rank > 1 and not no_library):
            if isinstance(e, ServiceError):
                raise
            raise upstream_error(e) from e
    else:
        if library_rank < local_rank:
            return _library_plan(db, _single(library), ent.sub, root.id, ws.repo_root,
                                 getattr(ent, "org_id", None))
    if local:
        return _adopt(db, _single(local), root.id, ws.repo_root)
    raise ServiceError("not_found", f"No plan matches {query!r}.", 404)
