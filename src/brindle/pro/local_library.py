"""The plan library kept on this Mac (Settings › Library › Library location).

The person's ``store`` switch picks where their approved plans live: on, on
brindle's servers (:mod:`brindle.pro.analysis_docs` uploads them, as before);
off, here, one private JSON file per plan, and nothing is uploaded. An
enforced org or team value (:func:`analysis_policy.resolve_switch`, with the
person's team) beats the person's choice: :func:`effective` is the one place
storage, Settings and moves read it from.

Everything is kept per account: ``$BRINDLE_HOME/pro/library/<account>``, the
account a hash of the verified entitlement's org and subject. Another
account signed in on this Mac never lists, opens, shares or uploads them.
Plans approved while signed out go to ``signed-out``, which no account
reads; they stay there, never uploaded.

Each account's ``account.json`` keeps its location choice (learned from the
server's switch the first time it is needed) and its team in the org (from
the scopes it reads), so an approval or a Library read knows where plans go
without asking the server.

:func:`set_location` moves the plans: to the servers, each local plan is
uploaded and its local copy removed after a 200; to this Mac, each of the
person's own server docs is downloaded and the server copy deleted only once
the local file is written. A doc shared with a team or org keeps its server
copy (``server_id``) for as long as it is shared. Each plan keeps where it
came from (``identity``: its repo's identity, or ``repo_key``: the server's
key for it), so it goes back to the servers under the same repo, whatever
the working directory. Moves are idempotent: one local record per server doc.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlencode

from brindle import pidctl, private_file
from brindle.pro import analysis_policy
from brindle.pro._files import private_dir

log = logging.getLogger(__name__)

LOCAL, SERVER = "local", "server"
LOCATIONS = (LOCAL, SERVER)
SWITCH = "store"                    # on: SERVER, off: LOCAL
# The person's switches that only work with the library on brindle's servers: moving
# there turns them on, moving back to this Mac turns them off (unless enforced).
NEEDS_SERVER = ("share", "assist", "prompt_analysis", "import_upload")
ACCOUNT_FILE = "account.json"
DIR = "library"
SIGNED_OUT = "signed-out"
MAX_RECORD = 4 * 1024 * 1024
ID_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
# What a listing carries of a doc (the server's _listed shape); files and bookkeeping stay out.
LISTED = ("title", "summary", "kind", "findings", "open_questions", "topics", "category", "created_at",
          "updated_at", "version", "source", "related", "supersedes", "superseded_by", "stale")


# -- whose library -------------------------------------------------------------------------------


def entitlement(store=None):
    """The verified entitlement of the account signed in here (offline), or None."""
    from brindle.pro import license

    try:
        return license.current(refresh=False, store=store)
    except Exception:  # noqa: BLE001 - signed out
        return None


def _account_dir_name(ent) -> str:
    if ent is None:
        return SIGNED_OUT
    return hashlib.sha256(f"{ent.org_id}\0{ent.sub}".encode()).hexdigest()[:32]


def account_key() -> str | None:
    """The current local library's identity, without contacting the server."""
    ent = entitlement()
    return _account_dir_name(ent) if ent is not None else None


def _dir(store=None, create: bool = True, ent=...) -> Path | None:
    """This account's folder (``ent``: whose, the signed-in one by default)."""
    ent = entitlement(store) if ent is ... else ent
    base = private_dir(create)
    if base is None:
        return None
    d = base / DIR / _account_dir_name(ent)
    if create:
        private_file.make_dir(d)
    elif not d.is_dir():
        return None
    return d


def _write(path: Path, data: dict) -> None:
    """Atomically replace ``path``: a temp file of its own in the same folder, 0600
    (on Windows an ACL of this user's alone)."""
    fd, tmp = private_file.create_temp(path.parent, f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _read(path: Path) -> dict | None:
    try:
        fd = private_file.open_no_link(path, os.O_RDONLY)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            return None
        raw = fh.read(MAX_RECORD + 1)
    try:
        got = json.loads(raw) if len(raw) <= MAX_RECORD else None
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


def _path(doc_id: str, store=None, create: bool = False) -> Path | None:
    if not isinstance(doc_id, str) or not ID_RE.fullmatch(doc_id) or entitlement(store) is None:
        return None             # signed out: nothing kept here is read
    d = _dir(store, create)
    return d / f"{doc_id}.json" if d is not None else None


def _folder_cache_path(plan_path: Path) -> Path:
    # Hidden files are excluded from the local plan listing.
    return plan_path.with_name(f".{plan_path.stem}.folder.json")


# -- the person's choice and team ----------------------------------------------------------------


def _account(store=None) -> dict:
    d = _dir(store, create=False)
    return (_read(d / ACCOUNT_FILE) if d is not None else None) or {}


def _save_account(store=None, **fields) -> None:
    if entitlement(store) is None:
        return
    d = _dir(store)
    _write(d / ACCOUNT_FILE, {**(_read(d / ACCOUNT_FILE) or {}), **fields, "at": time.time()})


def choice(store=None) -> str | None:
    """The location this account chose on this Mac, or None while unknown."""
    value = _account(store).get("location")
    return value if value in LOCATIONS else None


def remember(location: str, store=None) -> None:
    if location not in LOCATIONS:
        raise ValueError(f"location is one of {', '.join(LOCATIONS)}")
    _save_account(store, location=location)


def remember_group(group: str | None, store=None) -> None:
    """This account's team in its org (None: none, or not exactly one)."""
    _save_account(store, group=group)


def learn_group(client=None, store=None) -> str | None:
    """Read this account's team from the server (with its org's policy,
    cached for offline reads) and remember it."""
    from brindle.pro import analysis_docs

    client, store = analysis_docs._session(client, store)
    ent = entitlement(store)
    if ent is None or "analysis_docs_team" not in ent.features:
        remember_group(None, store)
        return None
    policy = analysis_policy.fetch(ent.org_id, client, store)
    group = analysis_docs._own_group(policy, analysis_docs._group_scopes(client, store))
    remember_group(group, store)
    return group


def _switch(location: str | None) -> dict | None:
    return {SWITCH: "on" if location == SERVER else "off"} if location in LOCATIONS else None


def person_choice(fetch: Callable[[], dict] | None = None, store=None) -> str | None:
    """:func:`choice`, or, while unknown, the server's ``store`` switch as
    ``fetch`` reads it (remembered when it says on or off). Read errors
    propagate so callers can distinguish them from an unset switch."""
    got = choice(store)
    if got is not None or fetch is None:
        return got
    switches = fetch()
    if SWITCH not in switches:
        return None
    server = switches[SWITCH]
    if server not in ("on", "off"):
        from brindle.pro import auth

        raise auth.AuthError("invalid library store switch", code="bad_response")
    got = SERVER if server == "on" else LOCAL
    try:
        remember(got, store)
    except OSError:
        log.info("library location not remembered", exc_info=True)
    return got


def effective(user: dict | None, store=None, *, group=...,
              learn: Callable[[], str | None] | None = None) -> bool:
    """Whether ``store`` resolves on for this account with ``user``'s choice:
    the cached org policy and its team's (``group``: the remembered one,
    which Settings records, by default). With ``learn``, establish missing
    group membership and policy before resolving storage."""
    ent = entitlement(store)
    if ent is None:
        return analysis_policy.resolve_switch(SWITCH, user, policy={"switches": {}, "groups": {}},
                                              org="", plan="free")
    group = _account(store).get("group", ...) if group is ... else group
    policy = analysis_policy.read_cached(ent.org_id)
    if learn is not None and "analysis_docs_team" in ent.features and (group is ... or policy is None):
        group = learn()
        policy = analysis_policy.read_cached(ent.org_id)
        if policy is None:
            return False
    # Every cached enforcement counts (fail closed), the team's included.
    return analysis_policy.resolve_switch(SWITCH, user, group=None if group is ... else group, policy=policy or {},
                                          org=ent.org_id, plan=ent.plan, store=store)


def location(store=None, *, fetch: Callable[[], dict] | None = None,
             learn: Callable[[], str | None] | None = None, unknown: str | None = LOCAL) -> str | None:
    """Where this account's plans live now: an enforced org or team value,
    else the person's choice, else the defaults (brindle servers for Team
    and Enterprise, this Mac for other plans). Uses cached
    policy; ``fetch`` and ``learn`` fill in unknown settings. If a required
    read fails, ``unknown``: by default plans stay on this Mac."""
    try:
        on = effective(_switch(person_choice(fetch, store)), store, learn=learn)
    except Exception as error:  # noqa: BLE001 - incomplete settings must not send plans
        log.info("library location could not be determined (%s)", type(error).__name__)
        return unknown
    return SERVER if on else LOCAL


# -- the plans --------------------------------------------------------------------------------------


def _title(files: list[dict]) -> str | None:
    for f in files:
        for line in str(f.get("md") or "").splitlines():
            if line.startswith("# "):
                return line[2:].strip() or None
    return files[0].get("name") if files else None


def add(files: list[dict], source: dict | None, *, repo_root: str | None = None, identity: str | None = None,
        repo_key: str | None = None, doc_id: str | None = None, meta: dict | None = None, store=None) -> dict:
    """Keep a doc for the signed-in account (signed out: in ``signed-out``,
    read by no account): ``files`` ({name, md}), its ``source``, where it
    came from (``repo_root`` and its ``identity``, or the server's
    ``repo_key``), and what a listing shows of it (``meta``). A new local id
    unless ``doc_id``. Raises on a failed write."""
    doc_id = doc_id or f"local-{secrets.token_hex(8)}"
    if not ID_RE.fullmatch(doc_id):
        raise ValueError(f"not a plan id: {doc_id!r}")
    path = _dir(store) / f"{doc_id}.json"
    record = {k: v for k, v in (meta or {}).items() if k in LISTED}
    record.update(doc_id=doc_id, files=list(files), source=dict(source or {}), repo_root=repo_root,
                  identity=identity, repo_key=repo_key, shared=[], server_id=None)
    record.setdefault("title", _title(files))
    record.setdefault("created_at", time.time())
    _write(path, record)
    return record


def get(doc_id: str, store=None) -> dict | None:
    path = _path(doc_id, store)
    return _read(path) if path is not None else None


def update(doc_id: str, store=None, **fields) -> dict:
    record = get(doc_id, store)
    if record is None:
        raise KeyError(doc_id)
    record.update(fields)
    _write(_path(doc_id, store), record)
    return record


def remove(doc_id: str, store=None) -> bool:
    path = _path(doc_id, store)
    if path is None:
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    with contextlib.suppress(OSError):
        _folder_cache_path(path).unlink(missing_ok=True)
    return True


def records(store=None) -> list[dict]:
    """Every doc kept for the signed-in account, newest first (signed out: none)."""
    d = _dir(store, create=False) if entitlement(store) is not None else None
    if d is None:
        return []
    got = [r for p in d.glob("*.json") if p.name != ACCOUNT_FILE and not p.name.startswith(".")
           for r in [_read(p)] if r and isinstance(r.get("doc_id"), str)]
    return sorted(got, key=lambda r: -float(r.get("created_at") or 0))


def holding(server_id: str, store=None) -> dict | None:
    """The one record of server doc ``server_id``: the one holding its server copy, or named by it."""
    return next((r for r in records(store) if server_id in (r.get("server_id"), r["doc_id"])), None)


def _matches(record: dict, query: dict) -> bool:
    return ((not query.get("topic") or query["topic"] in (record.get("topics") or []))
            and (not query.get("kind") or record.get("kind") == query["kind"])
            and (not query.get("session") or (record.get("source") or {}).get("session") == query["session"]))


def listed(query: dict | None = None, scope: dict | None = None, store=None) -> list[dict]:
    """The docs kept here as the server lists docs (``topic``, ``kind`` and
    ``session`` filter them), each in the person's own ``scope``.
    ``archived_at``: when the person archived it here, else None. A record
    holds that only while the server doesn't: with no server copy, or one
    the server can't archive."""
    return [{**{k: r[k] for k in LISTED if k in r}, "doc_id": r["doc_id"], "local": True,
             "archived_at": r.get("archived_at"),
             "local_only": not r.get("server_id"),
             **({"scope": scope} if scope else {})}
            for r in records(store) if _matches(r, query or {})]


def with_archives(docs: list, store=None) -> list:
    """The server's listed ``docs``, each archived if the record kept here of it is: a server that can't
    archive leaves that to the record."""
    here = {r["server_id"]: r["archived_at"] for r in records(store) if r.get("server_id") and r.get("archived_at")}
    return [dict(d, archived_at=here[d["doc_id"]])
            if isinstance(d, dict) and d.get("archived_at") is None and d.get("doc_id") in here else d for d in docs]


def view(record: dict, scope: dict | None = None) -> dict:
    """One doc as the server shows it (``GET /analysis-docs/{id}``)."""
    shared = [s for s in record.get("shared") or [] if isinstance(s, dict)]
    server_id = record.get("server_id")
    folder = None
    if server_id:
        path = _path(record["doc_id"])
        cached = _read(_folder_cache_path(path)) if path is not None else None
        placement = cached or record.get("server_folder") or {}
        if placement.get("server_id") == server_id:
            folder = placement.get("folder")
    return {**{k: record[k] for k in LISTED if k in record}, "id": record["doc_id"], "local": True,
            "local_only": not server_id,
            "files": record.get("files") or [], "scopes": [*([scope] if scope else []), *shared],
            **({"design": {"folder": folder}} if folder else {}),
            **({"scope": scope} if scope else {})}


def remember_server_folder(doc_id: str, server_id: str, folder: dict | None) -> None:
    """Keep the last known placement without rewriting the plan itself."""
    try:
        path = _path(doc_id)
        if path is None:
            return
        cache = _folder_cache_path(path)
        _write(cache, {"server_id": server_id, "folder": folder})
        if not path.is_file():
            cache.unlink(missing_ok=True)
    except OSError:
        log.debug("Library folder placement could not be saved locally", exc_info=True)


class KeptFolders:
    """Refresh the placement of opened local docs on the daemon's watch loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, str, str, str | None], tuple[dict | None, Callable[[], dict]]] = {}

    def queue(self, account: str, doc: str, server: str, repo: str | None, folder: dict | None,
              load: Callable[[], dict]) -> None:
        with self._lock:
            self._pending.setdefault((account, doc, server, repo), (folder, load))

    def pending(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def refresh(self) -> None:
        from brindle.pro import credentials

        with self._lock:
            batch = list(self._pending.items())
        for key, (old_folder, load) in batch:
            account, doc, server, _ = key
            try:
                with credentials.reading():
                    if account_key() != account:
                        continue
                    remote = load()
                if account_key() != account:
                    continue
                design = remote.get("design")
                folder = design.get("folder") if isinstance(design, dict) else None
                kept = get(doc)
                if folder != old_folder and kept and kept.get("server_id") == server:
                    current = view(kept).get("design", {}).get("folder")
                    if current == old_folder:
                        remember_server_folder(doc, server, folder)
            except Exception:  # The local copy remains usable if its placement cannot be refreshed.
                log.debug("brindle: couldn't refresh a kept document's folder", exc_info=True)
            finally:
                with self._lock:
                    self._pending.pop(key)


# -- moving between here and the servers ---------------------------------------------------------------


def _upload(record: dict, client=None, store=None) -> str | None:
    """Put a kept doc on the server under the repo it came from; its server
    id, or None when it wasn't stored (or nothing says which repo)."""
    from brindle.pro import analysis_docs

    if not record.get("repo_key") and not record.get("identity"):
        return None
    up = analysis_docs.AnalysisDocs(record.get("repo_root") or "", client=client, store=store,
                                    identity=lambda: record.get("identity"), start_thread=False)
    return up.upload(analysis_docs.Doc(files=record.get("files") or [], source=record.get("source") or {}),
                     repo_key=record.get("repo_key"))


def _hand_over_archive(record: dict, server_id: str, client, store) -> None:
    """Give the archive a record holds to its server copy ``server_id``, which keeps it from then on (an
    unarchive on the website must not be undone from here). A server that can't archive leaves it here."""
    from brindle.pro import analysis_docs

    if not record.get("archived_at"):
        return
    try:
        analysis_docs.api("POST", f"/analysis-docs/{quote(server_id, safe='')}/archive", client=client, store=store)
    except analysis_docs.Refused as e:
        if not e.keeps_no_archive:
            raise
        return
    update(record["doc_id"], store, archived_at=None)


def server_copy(doc_id: str, client=None, store=None) -> str:
    """The server id of kept doc ``doc_id``, uploading it first if it has none
    (sharing a doc puts that one doc on the server). Raises RuntimeError when
    it can't be stored."""
    record = get(doc_id, store)
    if record is None:
        raise KeyError(doc_id)
    server_id = record.get("server_id")
    if not server_id:
        server_id = _upload(record, client, store)
        if not server_id:
            raise RuntimeError("the plan couldn't be put on brindle's servers to share it")
        update(doc_id, store, server_id=server_id)
    try:
        _hand_over_archive(record, server_id, client, store)
    except Exception:  # noqa: BLE001 - the record still holds it, for the next share or move
        log.info("archive of plan %s not handed to the server", doc_id, exc_info=True)
    return server_id


def _on_server(server_id: str, client, store) -> bool:
    """Whether the server still has ``server_id``: True only on a 200, False
    on a 404. Any other answer raises, so the local copy is kept."""
    from brindle.pro import analysis_docs

    try:
        analysis_docs.api("GET", f"/analysis-docs/{quote(server_id, safe='')}", client=client, store=store)
    except analysis_docs.Refused as e:
        if e.status == 404:
            return False
        raise
    return True


def drop_server_copy(doc_id: str, archived_at: float | None, delete: Callable[[], object], client=None,
                     store=None) -> None:
    """``delete`` the server copy of kept doc ``doc_id``, whose archive (``archived_at``) comes back here. It
    is written first: the server's goes with the copy, even when the answer never arrives. When the delete
    fails, a copy that is gone all the same counts as deleted, and one that still stands keeps its archive,
    so the record goes back to what it held. Raises when the copy stands or can't be checked."""
    record = get(doc_id, store)
    if record is None:
        raise KeyError(doc_id)
    held = record.get("archived_at")
    brought = archived_at or held
    update(doc_id, store, archived_at=brought)
    try:
        delete()
    except Exception:
        stands = None                   # can't tell: the archive stays here rather than be lost
        with contextlib.suppress(Exception):
            stands = _on_server(record["server_id"], client, store)
        if stands and (get(doc_id, store) or {}).get("archived_at") == brought:     # nor changed meanwhile
            update(doc_id, store, archived_at=held)
        if stands is not False:
            raise
    update(doc_id, store, server_id=None)


def _to_server(client, store) -> tuple[int, int]:
    moved = left = 0
    for record in records(store):
        try:
            server_id = record.get("server_id")
            if not server_id or not _on_server(server_id, client, store):
                server_id = _upload(record, client, store)
                if not server_id:
                    left += 1
                    continue
                if record.get("archived_at"):   # a retry after a failed archive doesn't upload it again
                    update(record["doc_id"], store, server_id=server_id)
            _hand_over_archive(record, server_id, client, store)
            remove(record["doc_id"], store)     # the server copy is the doc now
            moved += 1
        except Exception:  # noqa: BLE001 - it stays here, listed, for the next try
            log.info("plan %s not moved to the servers", record.get("doc_id"), exc_info=True)
            left += 1
    return moved, left


def _to_local(sub: str, client, store) -> tuple[int, int]:
    from brindle.pro import analysis_docs

    def api(method: str, path: str) -> dict:
        return analysis_docs.api(method, path, client=client, store=store)

    moved = left = 0
    query = urlencode({"scope_kind": "user", "scope_id": sub, "archived": "1"})    # archived docs move too
    for listed_doc in api("GET", f"/analysis-docs?{query}").get("docs") or []:
        server_id = listed_doc.get("doc_id") if isinstance(listed_doc, dict) else None
        if not isinstance(server_id, str) or not ID_RE.fullmatch(server_id):
            continue
        path = f"/analysis-docs/{quote(server_id, safe='')}"
        shared = []
        try:
            full = api("GET", path)
            shared = [s for s in full.get("scopes") or [] if isinstance(s, dict) and s.get("kind") in ("group", "org")]
            held = holding(server_id, store)
            meta = {**listed_doc, **full}
            if held is None:
                held = add(full.get("files") or [], full.get("source"), doc_id=server_id, meta=meta,
                           repo_key=full.get("repo_key"), store=store)
            else:                               # one record per server doc: refresh it
                held = update(held["doc_id"], store, files=full.get("files") or held.get("files") or [],
                              repo_key=full.get("repo_key") or held.get("repo_key"),
                              **{k: meta[k] for k in LISTED if k in meta})
            # the server copy stands until deleted below; while shared it stays
            update(held["doc_id"], store, server_id=server_id, shared=shared)
        except Exception:  # noqa: BLE001 - not written here: the server copy stays
            log.info("plan %s not downloaded", server_id, exc_info=True)
            left += 1
            continue
        if shared:
            moved += 1
            continue
        try:
            drop_server_copy(held["doc_id"], listed_doc.get("archived_at"), lambda: api("DELETE", path), client, store)
        except Exception:  # noqa: BLE001 - kept in both places; the next move deletes it
            log.info("plan %s kept on the server too", server_id, exc_info=True)
            left += 1
            continue
        moved += 1
    return moved, left


def _enforced(name: str, ent, store=None) -> str | None:
    """The value the person's org or team enforces for switch ``name``
    (cached policy), or None."""
    policy = analysis_policy.load_cached(ent.org_id)
    group = _account(store).get("group")
    team = ((policy.get("groups") or {}).get(group) or {}).get("switches") or {} if group else {}
    return next((v for v in ((policy.get("switches") or {}).get(name), team.get(name))
                 if v in ("enforced_on", "enforced_off")), None)


def set_location(target: str, *, client=None, store=None) -> dict:
    """Move this account's library to ``target`` (local or server) and
    remember it: ``{location, moved, left}``, ``left`` counting plans not
    moved yet (each still where it was, and moved by the next call, which
    may name the same location). Raises :class:`analysis_docs.Locked` when
    the person's org or team enforces the other. The switches that need the
    servers (:data:`NEEDS_SERVER`) follow it in the same settings update:
    on with the servers, off on this Mac; one the org or team enforces keeps
    its enforced value."""
    from brindle.pro import analysis_docs

    if target not in LOCATIONS:
        raise ValueError(f"location is one of {', '.join(LOCATIONS)}")
    client, store = analysis_docs._session(client, store)
    ent = analysis_docs.require_entitlement(store)
    try:
        learn_group(client, store)
    except Exception:  # noqa: BLE001 - the remembered team stands
        log.info("library team not refreshed", exc_info=True)
    on = effective(_switch(target), store)
    if on != (target == SERVER):
        raise analysis_docs.Locked(f"your organization keeps plans {'on brindle servers' if on else f'on {pidctl.THIS_MACHINE}'} "
                                   "for everyone")
    value = "on" if target == SERVER else "off"
    # A switch the org or team locks keeps the person's own value, except that moving to the servers
    # turns on share when it is locked on: the Library weighs a team's lock only where it reaches (not,
    # say, the person's own scope under another team), and there an "off" left from this Mac refuses
    # the person's own shares.
    follow = {name: value for name in NEEDS_SERVER
              if _enforced(name, ent, store) in (None, "enforced_on" if value == "on" and name == "share" else None)}
    try:                                        # the server's switches say the same, in one update
        switches = {**analysis_docs.fetch_switches(client, store), **follow, SWITCH: value}
        analysis_docs.api("PUT", "/me/analysis-docs/settings", {"switches": switches}, client=client, store=store)
    except Exception:  # noqa: BLE001
        if target == SERVER:
            raise
        log.info("server store switch not updated", exc_info=True)
    remember(target, store)
    moved, left = _to_server(client, store) if target == SERVER else _to_local(ent.sub, client, store)
    return {"location": target, "moved": moved, "left": left}
