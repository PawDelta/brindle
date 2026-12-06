"""Library folders (private, team, org): the engine's client for the server's
``/analysis-folders`` API (pawdelta-web docs/shared-designs-api.md, "Folders").

Every function takes ``api(method, path, body=None) -> dict``, the call to the
library (analysis_docs.api by default; the daemon passes docs_api so an
unentitled person gets its 402). Folder names and settings are the server's to
keep; nothing is cached here.
"""
from __future__ import annotations

from typing import Callable
from urllib.parse import quote, urlencode

Api = Callable[..., dict]

SCOPE_KINDS = ("user", "group", "org")
VISIBILITIES = ("private", "shared")
CAN_ADD = ("owner", "members")
DESIGNS = "Designs"


def _default_api(method: str, path: str, body: dict | None = None) -> dict:
    from brindle.pro import analysis_docs

    return analysis_docs.api(method, path, body)


def _scope(kind: str, scope_id: str) -> dict:
    if kind not in SCOPE_KINDS or not scope_id:
        raise ValueError(f"scope kind is one of {', '.join(SCOPE_KINDS)}, with an id")
    return {"kind": kind, "id": scope_id}


def list_folders(kind: str, scope_id: str, *, api: Api = _default_api) -> list[dict]:
    """The folders the person can see in one scope, as the server lists them."""
    scope = _scope(kind, scope_id)
    got = api("GET", "/analysis-folders?" + urlencode({"scope_kind": scope["kind"], "scope_id": scope["id"]}))
    return [f for f in got.get("folders") or [] if isinstance(f, dict) and isinstance(f.get("id"), str)]


def list_all(scopes: list[dict], *, api: Api = _default_api,
             refusals: tuple[type[Exception], ...] = (RuntimeError,)) -> list[dict]:
    """``[{scope: {kind, id, name}, folders: [...]}]`` for each of ``scopes``
    (the server's scope rows). A scope the server refuses (``refusals``: a
    team without the team feature, say) is left out, unless every one
    refuses: then the first refusal is raised."""
    from concurrent.futures import ThreadPoolExecutor

    from brindle import spawn

    def ask(s: dict) -> tuple[list[dict] | None, Exception | None]:
        try:
            return list_folders(s["kind"], s["id"], api=api), None
        except refusals as e:
            return None, e

    # One server round trip per scope: all at once, not one after another (answers kept in scope order).
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(scopes)))) as pool:
        answers = list(pool.map(spawn.carry(ask), scopes))
    out = [{"scope": {"kind": s["kind"], "id": s["id"], "name": s.get("name")}, "folders": folders}
           for s, (folders, e) in zip(scopes, answers) if e is None]
    refused = next((e for _, e in answers if e is not None), None)
    if refused and not out:
        raise refused
    return out


def create(kind: str, scope_id: str, name: str, visibility: str = "private", can_add: str = "owner", *,
           api: Api = _default_api) -> dict:
    """Make a folder; the creator can always add to it."""
    name = (name or "").strip()
    if not name:
        raise ValueError("a folder needs a name")
    if visibility not in VISIBILITIES or can_add not in CAN_ADD:
        raise ValueError(f"visibility is one of {', '.join(VISIBILITIES)}; can_add one of {', '.join(CAN_ADD)}")
    return api("POST", "/analysis-folders", {"scope": _scope(kind, scope_id), "name": name,
                                            "visibility": visibility, "can_add": can_add})


def remember_repo(db, kind: str, scope_id: str, folder_id: str, repo: str | None) -> None:
    """Keep which repo a folder was made for (the server refuses a repo field,
    so it is this machine's record, table library_folder_repos)."""
    if not repo or not folder_id:
        return
    scope = _scope(kind, scope_id)
    with db.tx() as c:
        c.execute("INSERT INTO library_folder_repos (scope_kind, scope_id, folder_id, repo) VALUES (?,?,?,?) "
                  "ON CONFLICT (scope_kind, scope_id, folder_id) DO UPDATE SET repo=excluded.repo",
                  (scope["kind"], scope["id"], folder_id, repo))


def with_repos(db, groups: list[dict]) -> list[dict]:
    """``groups`` (as list_all gives them) with each folder's ``repo``: the one
    it was made for here, or None when this machine doesn't know (a folder made
    elsewhere, or a scope's default Designs folder)."""
    from brindle.service.dto import LibraryFolderDTO

    known = {(r["scope_kind"], r["scope_id"], r["folder_id"]): r["repo"]
             for r in db.conn.execute("SELECT * FROM library_folder_repos")}
    out = []
    for g in groups:
        folders = []
        for f in g["folders"]:
            try:
                folders.append(LibraryFolderDTO.model_validate(
                    dict(f, repo=known.get((g["scope"]["kind"], g["scope"]["id"], f["id"])))).to_json())
            except ValueError:
                continue    # a folder the server sent without a name is left out, not shown raw
        out.append(dict(g, folders=folders))
    return out


def plan_folder(db, owner: str, repo: str, *, api: Api = _default_api) -> dict | None:
    """The repo's personal Designs folder, if one is recorded and still exists.

    Without one, leaving the folder unset uses the Library's personal Designs
    folder. The desktop presents that same folder within each plan's repo.
    """
    from brindle import paths

    # The repo is kept as the app spelled it: compared by paths.key, it is found in any spelling.
    known = {r["folder_id"] for r in db.conn.execute(
        f"SELECT folder_id FROM library_folder_repos WHERE scope_kind='user' AND scope_id=? AND {paths.sql_same('repo')}",
        (owner, paths.sql_arg(repo)),
    )}
    if not known:
        return None
    matching = [f["id"] for f in list_folders("user", owner, api=api) if f["id"] in known and f.get("name") == DESIGNS]
    return {"scope": {"kind": "user", "id": owner}, "id": matching[-1]} if matching else None


def move_doc(doc_id: str, kind: str, scope_id: str, folder_id: str, *, api: Api = _default_api) -> dict:
    """Place a design in a folder (the design keeps exactly one)."""
    if not doc_id or not folder_id:
        raise ValueError("a plan and a folder are required")
    return api("PUT", f"/analysis-docs/{quote(doc_id, safe='')}/design/folder",
               {"folder": {"scope": _scope(kind, scope_id), "id": folder_id}})
