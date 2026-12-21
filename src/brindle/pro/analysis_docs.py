"""The personal analysis-doc library client (brindle Pro).

Docs are free-form files written on the person's request in the branch's docs folder
outside the repo (:func:`brindle.pro.analysis_brief.docs_dir`). When the
branch merges they are uploaded together, with their source, to ``POST
/analysis-docs`` with scope ``user``, from a small bounded queue drained by
one background thread, so brindle never waits on the network and nothing
raises into it. Milestone landings keep pending documents in SQLite across
process exits and full queues. Other uploads can be dropped when the queue is full. After a 200 the
local copies are deleted; on any failure they stay.

Nothing is sent in air-gap mode, without the ``analysis_docs`` entitlement
(the docs then stay in the folder, a Knowledge source), or when the library
location is this Mac (the ``store`` switch resolves to off:
:func:`brindle.pro.local_library.location`); an approved plan is then kept in
the library on this Mac instead. The first upload prints a one-time notice
naming ``brindle docs off``. ``repo_key`` is the org-key HMAC
of the repo's identity (:mod:`brindle.pro.orgkey`); without an org key or an
identity nothing is sent.

The ``brindle docs`` commands (:func:`api`, :func:`set_switch`) talk to the
same endpoints for listing, showing, deleting, sharing and exporting.

Sessions also read and edit docs already in the library (see "shared
editing" below): reads are pinned to a version, edits of a living doc go to a
server-side draft published on merge, and a session is told when a doc it
read has a newer version.
"""

from __future__ import annotations

import atexit
import json
import logging
import queue
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urlencode
from uuid import NAMESPACE_URL, uuid5

from brindle import paths
from brindle.pro import analysis_policy
from brindle.pro.orgkey import OrgKeys, repo_identity
from brindle.redact import mask_data

log = logging.getLogger(__name__)

FEATURE = "analysis_docs"
UPDATED_ITEM = "analysis_doc_updated"
QUEUE_SIZE = 64
FLUSH_AT_EXIT = 2.0
SEND_WAIT = 8.0
MAX_FILE = 512 * 1024
MAX_FILES = 20
SWITCHES = ("standard", "store", "share", "assist", "prompt_analysis")
PLAN_DEFAULT_ON = analysis_policy.PLAN_DEFAULT_ON
NOTICE_MARK = "analysis-docs-notice"
NOTICE = ("brindle stores your approved plans encrypted in your personal library on brindle's servers. "
          "Keep them on this Mac instead any time with `brindle docs off`.")


# -- switches -----------------------------------------------------------------------------------


def resolve_switch(name: str, user: dict | None = None, *, store=None) -> bool:
    """Resolve the switch using the cached org policy and the user's choice."""
    return analysis_policy.resolve_switch(name, user, store=store)


# -- reading docs --------------------------------------------------------------------------------


@dataclass
class Doc:
    files: list[dict]                                    # {name, md}, named below the docs folder
    source: dict                                         # {kind, ref}
    paths: list[tuple[Path, bytes]] = field(default_factory=list)   # each local copy and what was sent
    plan: bool = False      # an approved plan: kept in the library on this Mac when it isn't uploaded
    owner: dict[str, str] | None = None  # authorized recipient of a deferred landing upload
    repo_identity: str | None = None
    delivery_id: str | None = None  # derived from the durable row when drained

    def landing_snapshot(self) -> dict:
        return dict(files=self.files, source=self.source, paths=[str(path) for path, _ in self.paths],
                    plan=self.plan, owner=self.owner, repo_identity=self.repo_identity)

    @classmethod
    def from_landing_snapshot(cls, saved: dict) -> Doc:
        paths = [(Path(path), file["md"].encode("utf-8")) for path, file in zip(saved["paths"], saved["files"])]
        return cls(saved["files"], saved["source"], paths, saved["plan"], saved.get("owner"),
                   saved.get("repo_identity"))


def _read(path: Path) -> bytes | None:
    """The whole file, or None when it is over MAX_FILE or isn't UTF-8 text."""
    with open(path, "rb") as fh:
        data = fh.read(MAX_FILE + 1)
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return data if len(data) <= MAX_FILE else None


def collect(repo_root: str, branch: str, source: dict, *, landing: bool = False) -> list[Doc]:
    """The doc written for ``branch``: every document in its docs folder (as
    a Knowledge folder source would read them) small enough to upload whole.
    A larger file is left out, and so never deleted."""
    from brindle import kb
    from brindle.pro.analysis_brief import docs_dir

    folder = docs_dir(repo_root, branch)
    files, paths = [], []
    try:
        if folder.is_symlink() or not folder.is_dir():
            return []
        candidates = kb._folder_paths(folder)
        if not candidates:
            return []
        owner = None
        identity = None
        if landing:
            from brindle.pro import local_library

            sender = _uploader(repo_root)._landing_sender()
            if sender is None or not local_library.may_queue_upload(sender._store):
                return []  # keep the files local
            owner = sender._store.owner
            identity = sender._identity()
            if not identity:
                return []
        for name, p in candidates:
            data = _read(p)
            if data is not None and len(files) < MAX_FILES:
                files.append({"name": name, "md": data.decode("utf-8")})
                paths.append((p, data))
    except OSError:
        log.info("analysis doc for %s unreadable; skipped", branch)
        return []
    return [Doc(files=files, source=source, paths=paths, owner=owner, repo_identity=identity)] if files else []


def _delete_local(doc: Doc) -> None:
    """Remove the uploaded local copies, leaving any file changed since it was read."""
    for p, sent in doc.paths:
        try:
            if _read(p) == sent:
                p.unlink()
        except OSError:
            log.info("analysis doc copy %s not removed", p.name)


# -- the uploader ----------------------------------------------------------------------------------


def _say(text: str) -> None:
    import sys

    print(f"brindle: {text}", file=sys.stderr)


@dataclass(frozen=True)
class _PendingLandings:
    db_path: str


def _upload_owner(record: dict) -> dict[str, str] | None:
    from brindle import airgap
    from brindle.pro import auth, license

    if airgap.enabled() or not record.get("refresh_token"):
        return None
    base = auth.base_url(record.get("base_url"))
    ent = license.verify(record.get("entitlement") or "", issuer=base)
    if FEATURE in ent.features and not ent.in_grace and ent.sub and ent.org_id:
        return {"backend": base, "subject": ent.sub, "org": ent.org_id}
    return None


class _LandingStore:
    """Auth reads this for every token, including reads under the refresh lock."""

    def __init__(self, store, owner: dict[str, str]):
        self.store = store
        self.owner = owner

    def load(self):
        from brindle.pro import auth

        record = self.store.load() or {}
        if _upload_owner(record) != self.owner:
            raise auth.AuthError("the landing belongs to another sign-in", code="record_changed")
        return record

    def save(self, record):
        self.store.save(record)

    def delete(self):
        self.store.delete()


class AnalysisDocs:
    def __init__(self, repo_root: str, *, client=None, store=None, key_store=None,
                 identity: Callable[[], str | None] | None = None,
                 notice: Callable[[str], None] | None = None,
                 start_thread: bool = True) -> None:
        self.repo_root = repo_root
        self._client, self._store = client, store
        self._key_store = key_store
        self.keys = OrgKeys(store=store, client=client, key_store=key_store)
        self._identity = identity or (lambda: repo_identity(repo_root))
        self._notice = notice or _say
        self.queue: queue.Queue = queue.Queue(maxsize=QUEUE_SIZE)
        self.dropped = 0
        self._thread = None
        if start_thread:
            self._thread = threading.Thread(target=self._sender, name="brindle-pro-analysis-docs",
                                            daemon=True)
            self._thread.start()
            atexit.register(self.flush, FLUSH_AT_EXIT)

    def _deps(self):
        from brindle.pro import auth, credentials

        if self._store is None:
            self._store = credentials.default_store()
        if self._client is None:
            creds = self._store.load() or {}
            self._client = auth.Client(creds.get("base_url"), _library_transport())
        return self._client, self._store

    def entitlement(self):
        """The verified entitlement when it includes the library, else None
        (always None in air-gap mode). Offline verification only."""
        from brindle import airgap

        if airgap.enabled():
            return None
        try:
            from brindle.pro import license

            ent = license.current(refresh=False, store=self._store)
            return ent if FEATURE in ent.features and not ent.in_grace else None
        except Exception:  # noqa: BLE001 - fail closed: send nothing
            return None

    def submit(self, docs: list[Doc]) -> None:
        """Queue ``docs`` for upload. Never blocks, never raises."""
        try:
            if not docs:
                return
            if self.entitlement() is None:          # nothing is sent: plans stay on this Mac
                for d in docs:
                    if d.plan:
                        self._keep_local(d)
                return
            for d in docs:
                try:
                    self.queue.put_nowait(d)
                except queue.Full:
                    self.dropped += 1
        except Exception:  # noqa: BLE001
            log.info("analysis doc submit skipped", exc_info=True)

    def _storage_location(self) -> str | None:
        """The effective library location, or None while required settings are unavailable."""
        from brindle.pro import local_library

        client, store = self._deps()
        return local_library.location(store, fetch=lambda: fetch_switches(client, store),
                                      learn=lambda: local_library.learn_group(client, store), unknown=None)

    def _keep_local(self, doc: Doc) -> None:
        from brindle.pro import local_library

        try:
            local_library.add(doc.files, doc.source, repo_root=self.repo_root, identity=self._identity(),
                              store=self._store)
            self._plan_filed(doc)
        except Exception:  # noqa: BLE001 - never raises into an approval
            log.info("plan not kept in the local library", exc_info=True)

    def _send_one(self, doc: Doc, *, deferred: bool = False) -> bool:
        from brindle.pro import local_library

        try:
            location = self._storage_location()
            if location != local_library.SERVER:
                if location is None and deferred:
                    return False
                if doc.plan:
                    self._keep_local(doc)
                return True
            if self.upload(doc, notice=True) is not None:
                _delete_local(doc)
                self._plan_filed(doc)
                return True
        except Exception as e:  # noqa: BLE001
            log.info("analysis doc not sent (%s)", type(e).__name__)
        return False

    def _drain_landings(self, db_path: str) -> None:
        from brindle import filelock
        from brindle.db import DB

        db = DB(db_path)
        try:
            # Different processes can wake senders for the same documents. Read
            # under a process lock, without holding a SQLite transaction during upload.
            with filelock.locked(f"{db_path}.landing-docs.lock"):
                rows = db.conn.execute(f"SELECT rowid FROM landing_docs WHERE {paths.sql_same('repo_root')} "
                                       "ORDER BY rowid", (paths.sql_arg(self.repo_root),)).fetchall()
                for (row_id,) in rows:
                    saved, intent, part = db.conn.execute(
                        "SELECT document, intent_id, part FROM landing_docs WHERE rowid=?", (row_id,)).fetchone()
                    snapshot = json.loads(saved)
                    owner = snapshot.get("owner")
                    if not owner or not snapshot.get("repo_identity"):  # older snapshots cannot be routed safely
                        continue
                    sender = self._landing_sender(owner)
                    doc = Doc.from_landing_snapshot(snapshot)
                    doc.delivery_id = str(uuid5(NAMESPACE_URL, json.dumps(["brindle/landing-docs", intent, part])))
                    if sender is None or not sender._send_one(doc, deferred=True):
                        continue
                    db.conn.execute("DELETE FROM landing_docs WHERE rowid=?", (row_id,))
        finally:
            db.conn.close()

    def _landing_sender(self, owner: dict[str, str] | None = None) -> AnalysisDocs | None:
        """Use the same authorized sign-in for settings, org keys and the document POST."""
        from brindle.pro import auth, credentials

        store = self._store or credentials.default_store()
        try:
            current = _upload_owner(store.load() or {})
            if not current or (owner is not None and current != owner):
                return None
            pinned = _LandingStore(store, current)
            transport = self._client.transport if self._client else _library_transport()
            return AnalysisDocs(self.repo_root, client=auth.Client(current["backend"], transport), store=pinned,
                                key_store=self._key_store, identity=self._identity, notice=self._notice,
                                start_thread=False)
        except Exception:  # An unreadable or unverifiable sign-in cannot own a delivery.
            return None

    def _deliver(self, item: Doc | _PendingLandings) -> None:
        if isinstance(item, _PendingLandings):
            try:
                self._drain_landings(item.db_path)
            except Exception as e:
                log.info("pending landing docs not processed (%s)", type(e).__name__)
        else:
            self._send_one(item)

    def _plan_filed(self, doc: Doc) -> None:
        if not doc.plan:
            return
        from brindle import bus
        from brindle.db import DB

        db = DB()
        try:
            bus.publish(db, "library.plan_filed", repo_root=self.repo_root, root_id=doc.source.get("session"))
        finally:
            db.conn.close()

    def upload(self, doc: Doc, *, notice: bool = False, repo_key: str | None = None) -> str | None:
        """Store ``doc`` in the person's library on the server, whatever the
        library location, under ``repo_key`` (the server's key for its repo)
        or else the key of this uploader's repo identity: its doc id, or None
        when it wasn't stored."""
        from brindle.pro import auth

        ent = self.entitlement()
        if ent is None:
            return None
        if not repo_key:
            identity = doc.repo_identity if doc.owner is not None else self._identity()
            if identity is None:
                return None
            repo_key = self.keys.get(ent.org_id).repo_key(identity)
        if notice:
            self._first_notice()
        client, store = self._deps()
        body = {"scope": {"kind": "user", "id": ent.sub}, "files": mask_data(doc.files),
                "source": mask_data(doc.source), "repo_key": repo_key}
        doc_id = None
        if doc.delivery_id:
            # The Library stores and lists source.ref. Keep the branch visible
            # and distinguish separate deliveries even when their files match.
            suffix = f"@{doc.delivery_id}"
            body["source"]["ref"] = body["source"].get("ref", "") + suffix
            query = urlencode({"scope_kind": "user", "scope_id": ent.sub})
            listed = api("GET", f"/analysis-docs?{query}", client=client, store=store)
            for existing in listed["docs"]:
                ref = (existing.get("source") or {}).get("ref")
                if isinstance(ref, str) and ref.endswith(suffix):
                    doc_id = existing["doc_id"]
                    break
        if doc_id is None:
            status, resp = auth.authed(client, store, "POST", "/analysis-docs", auth.JSONBody(body))
            if status != 200:
                log.info("analysis doc not stored (HTTP %s)", status)
                return None
            doc_id = (resp.get("doc_id") or resp.get("id")) if isinstance(resp, dict) else None
        session = doc.source.get("session")
        if doc.plan and isinstance(doc_id, str) and doc_id:
            self._place_uploaded_plan(doc_id, ent.sub, client, store)
        if isinstance(session, str) and session and isinstance(doc_id, str):
            from brindle import knowledge
            from brindle.db import DB

            db = DB()
            try:
                knowledge.record_receipt(db, session, [(UPDATED_ITEM, doc_id, "uploaded")])
            finally:
                db.conn.close()
        return doc_id if isinstance(doc_id, str) else ""     # stored, even without an id to name it

    def _place_uploaded_plan(self, doc_id: str, owner: str, client, store) -> None:
        from brindle.db import DB
        from brindle.pro import library_folders

        def call(method: str, path: str, body: dict | None = None) -> dict:
            return api(method, path, body, client=client, store=store)

        try:
            db = DB()
            try:
                folder = library_folders.plan_folder(db, owner, self.repo_root, api=call)
            finally:
                db.conn.close()
            if folder:
                library_folders.move_doc(doc_id, "user", owner, folder["id"], api=call)
        except Exception:  # noqa: BLE001 - the plan was saved even if folder placement is unavailable
            log.info("approved plan folder placement unavailable")

    def _first_notice(self) -> None:
        from brindle.pro._files import private_dir, write_private

        try:
            mark = private_dir() / NOTICE_MARK
            if mark.exists():
                return
            write_private(mark, b"1")
        except Exception:  # noqa: BLE001 - at worst the notice shows again
            log.info("analysis doc notice marker unavailable", exc_info=True)
        self._notice(NOTICE)

    def _sender(self) -> None:
        while True:
            doc = self.queue.get()
            try:
                self._deliver(doc)
            finally:
                self.queue.task_done()

    def flush(self, wait: float = FLUSH_AT_EXIT) -> bool:
        """Wait up to ``wait`` seconds for queued uploads (or, with no sender
        thread, send them inline). True when the queue drained."""
        if self._thread is None:
            while True:
                try:
                    doc = self.queue.get_nowait()
                except queue.Empty:
                    return True
                self._deliver(doc)
                self.queue.task_done()
        waiter = threading.Thread(target=self.queue.join, daemon=True)
        waiter.start()
        waiter.join(wait)
        return not self.queue.unfinished_tasks


_instances: dict[str, AnalysisDocs] = {}
_instances_lock = threading.Lock()


def _uploader(repo_root: str) -> AnalysisDocs:
    with _instances_lock:
        up = _instances.get(repo_root)
        if up is None:
            up = _instances[repo_root] = AnalysisDocs(repo_root)
        return up


def schedule_landing_docs(db, repo_root: str) -> None:
    if db.conn.execute(f"SELECT 1 FROM landing_docs WHERE {paths.sql_same('repo_root')} LIMIT 1",
                       (paths.sql_arg(repo_root),)).fetchone():
        try:
            _uploader(repo_root).queue.put_nowait(_PendingLandings(db.path))
        except queue.Full:
            pass  # A subsequent turn wakes the sender. The documents stay in SQLite.


def on_merged(repo_root: str, docs: list[Doc]) -> None:
    """Called once a branch has merged. Never blocks and never raises."""
    try:
        _uploader(repo_root).submit(docs)
    except Exception:  # noqa: BLE001
        log.info("analysis docs not queued", exc_info=True)


# -- the library API (brindle docs) ------------------------------------------------------------------


def _library_transport():
    """The transport of a Library client: no cap on the response's size, since a
    plan with its revisions and threads can be far larger than the cap kept on
    sign-in, token and entitlement calls."""
    from brindle.pro import auth

    return auth.UrllibTransport(timeout=SEND_WAIT, max_bytes=None)


def _session(client=None, store=None):
    from brindle.pro import auth, credentials

    store = store or credentials.request_store() or credentials.default_store()
    # The daemon's warm sign-in holds it in memory: its requests read no keychain, and the
    # client, entitlement and token all come from the one sign-in pinned here.
    pinned = auth.warm_pin(store)
    if pinned is not None:
        store, creds = pinned
        if client is None:
            client = auth.Client(creds.get("base_url"), _library_transport())
        return client, store
    if client is None:
        creds = credentials.request_load(store) or {}
        client = auth.Client(creds.get("base_url"), _library_transport())
    return client, store


class SignInBusy(RuntimeError):
    """The Library could not read the sign-in to check its entitlement."""


class NotEntitled(RuntimeError):
    """The local sign-in or configuration doesn't allow Library access."""


def require_entitlement(store=None):
    """The verified entitlement, or ``RuntimeError`` (before anything is sent)
    in air-gap mode or without the ``analysis_docs`` feature."""
    from brindle import airgap, keystore
    from brindle.pro import auth, credentials, license

    if airgap.enabled():
        raise NotEntitled("Air-gap mode is on. The Library is unavailable.")
    try:
        if store is None:
            store = credentials.request_store()
            if auth._warm is not None:
                # The daemon's warm sign-in holds the entitlement in memory.
                default = store if store is not None else credentials.default_store()
                view = auth.warm_view(default)
                if view is not default:
                    store = view
        ent = license.current(refresh=False, store=store)
    except Exception as e:  # noqa: BLE001
        if isinstance(e, license.LicenseError) and isinstance(e.__cause__, keystore.KeychainReadBlocked):
            raise SignInBusy(str(e.__cause__)) from e
        raise NotEntitled("You're not logged in to brindle. Sign in to use the Library.") from e
    if FEATURE not in ent.features or ent.in_grace:
        raise NotEntitled("The Library is unavailable on your current plan.")
    return ent


def _call(method: str, path: str, body: dict | None = None, *, client=None, store=None,
          keys: dict | None = None) -> tuple[int, dict]:
    """Call a Bearer endpoint once entitled: ``(status, response)``. ``keys`` are fields added to
    ``body`` as they are, never masked: identifiers such as a repository key, which masking would
    mistake for a secret, as ``Uploader.upload`` sends them."""
    from brindle.pro import auth

    client, store = _session(client, store)
    require_entitlement(store)
    masked = mask_data(body) if body is not None else ({} if keys else None)   # briefs, drafts: agent text
    sent = auth.JSONBody({**masked, **(keys or {})}) if masked is not None else None
    status, resp = auth.authed(client, store, method, path, sent)
    return status, resp if isinstance(resp, dict) else {}


def _request_bytes(body: dict | None) -> int | None:
    """The size of ``body`` as :func:`_call` sends it; None without one."""
    return None if body is None else len(json.dumps(mask_data(body), separators=(",", ":")).encode())


# A change the firewall refused, as the plan outboxes name it (plan_outbox, shared_docs.author_delivery).
FIREWALL = "firewall"


def firewall_refused(status: int, resp: dict) -> bool:
    """Whether a non-200 answer came from the firewall in front of the Library.
    The Library always names its own refusals, so a 403 without a Library error
    code was refused before the Library read the request. The firewall lets
    large bodies through to the brindle API (measured 2026-12-04: the Library
    itself answers 413), but refuses a body holding HTML or SVG markup."""
    code = resp.get("error")
    return status == 403 and not (isinstance(code, str) and code)


def why_refused(status: int, resp: dict, body: dict | None = None) -> str:
    """The reason for a non-200 answer that carries no Library error code. A
    firewall's refusal says it was the content, with the HTTP status and the
    request's size."""
    if not firewall_refused(status, resp):
        return f"HTTP {status}"
    size = _request_bytes(body)
    sent = "" if size is None else f", request size {-(-size // 1024)} KB"
    return ("pawdelta.com's firewall refused the request's content before the Library read it: it refuses "
            f"HTML or SVG markup in a request (HTTP 403{sent})")


class Refused(RuntimeError):
    """The Library answered with a non-200 status. ``status`` and ``code`` let a
    route pass a 4xx on (a stale version stays a 409) instead of calling it a 502."""

    def __init__(self, message: str, status: int, code: str | None = None, reason: str | None = None,
                 request_bytes: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.reason = reason            # the Library's own error_description, when it gave one
        self.request_bytes = request_bytes
        self.firewall_message: str | None = None

    @property
    def facts(self) -> dict:
        """What a route's error keeps of the refusal: nothing the answer or the request held."""
        return {"status": self.status, "request_bytes": self.request_bytes}

    @classmethod
    def from_response(cls, status: int, resp: dict, body: dict | None = None, message: str | None = None) -> Refused:
        code = resp.get("error")
        code = code if isinstance(code, str) and code else None
        reason = resp.get("error_description")
        why = why_refused(status, resp, body)
        error = cls(message or code or why, status, code,
                    reason if isinstance(reason, str) and reason.strip() else None, _request_bytes(body))
        if firewall_refused(status, resp):
            error.firewall_message = why
        return error


def api(method: str, path: str, body: dict | None = None, *, client=None, store=None) -> dict:
    """Call a Bearer endpoint; raises ``RuntimeError`` (a :class:`Refused`)
    with a readable reason on a non-200 answer, ``auth.AuthError`` when not
    logged in or offline."""
    from brindle.pro import auth

    status, resp = _call(method, path, body, client=client, store=store)
    if status != 200:
        raise Refused.from_response(status, resp, body)
    if isinstance(resp, dict) and auth.BINARY_KEY in resp:
        return resp
    return resp if isinstance(resp, dict) else {}


def fetch_switches(client=None, store=None) -> dict:
    from brindle.pro import auth

    sw = api("GET", "/me/analysis-docs/settings", client=client, store=store).get("switches")
    if not isinstance(sw, dict):
        raise auth.AuthError("missing library switches", code="bad_response")
    return sw


class Locked(RuntimeError):
    """The person's org enforces the switch: their own choice wouldn't apply."""


ENFORCED = ("enforced_on", "enforced_off")


def _group_scopes(client, store) -> set[str]:
    """The ids of the group scopes the person reads."""
    from brindle.pro import auth

    listed = api("GET", "/analysis-docs/scopes", client=client, store=store).get("scopes")
    if not isinstance(listed, list):
        raise auth.AuthError("missing library scopes", code="bad_response")
    groups = set()
    for scope in listed:
        if not isinstance(scope, dict) or not isinstance(scope.get("kind"), str) or not scope["kind"]:
            raise auth.AuthError("invalid library scope", code="bad_response")
        if scope["kind"] == "group":
            group_id = scope.get("id")
            if not isinstance(group_id, str) or not group_id.strip():
                raise auth.AuthError("invalid library group scope", code="bad_response")
            groups.add(group_id)
    return groups


def _own_group(policy: dict, mine: set[str]) -> str | None:
    """The person's group in the org whose ``policy`` this is: the one group
    scope they read (``mine``) that the policy names. None when there isn't
    exactly one (never a guess)."""
    found = sorted(mine & set(policy.get("groups") or {}))
    return found[0] if len(found) == 1 else None


def switch_states(client=None, store=None) -> list[dict]:
    """The person's own switches (:data:`analysis_policy.SWITCHES`), each as
    ``{name, on, choice, locked, org}``: ``choice`` is their own "on" or "off"
    (None while unset), ``on`` what applies, and ``locked`` whether their org
    enforces it (an Enterprise org's own switches, or their group's in a Team
    or Enterprise org), with the enforced value in ``org``."""
    from concurrent.futures import ThreadPoolExecutor

    from brindle import spawn

    client, store = _session(client, store)
    ent = require_entitlement(store)
    policy, group = {"switches": {}, "groups": {}}, None
    if "analysis_docs_team" not in ent.features:
        choices = fetch_switches(client, store)
    else:
        # Three Library round trips that don't wait on each other: all at once.
        with ThreadPoolExecutor(max_workers=3) as pool:
            asked_choices = pool.submit(spawn.carry(fetch_switches), client, store)
            asked_policy = pool.submit(spawn.carry(analysis_policy.fetch), ent.org_id, client, store)
            asked_scopes = pool.submit(spawn.carry(_group_scopes), client, store)
        choices, got = asked_choices.result(), asked_policy.result()
        # the server weighs the org's own switches only on Enterprise; groups from Team up
        policy = {"switches": got["switches"] if "analysis_docs_enterprise" in ent.features else {},
                  "groups": got["groups"]}
        group = _own_group(policy, asked_scopes.result())
    from brindle.pro import local_library

    if "analysis_docs_team" in ent.features:
        local_library.remember_group(group, store)          # where approvals go reads the same team
    kept = local_library.person_choice(lambda: choices, store)   # the library location chosen on this Mac
    if kept is not None:
        choices = {**choices, "store": "on" if kept == local_library.SERVER else "off"}
    states = []
    for name in analysis_policy.SWITCHES:
        enforced = next((v for v in (policy["switches"].get(name),
                                     ((policy["groups"].get(group) or {}).get("switches") or {}).get(name)
                                     if group else None) if v in ENFORCED), None)
        states.append({"name": name, "choice": choices.get(name) if choices.get(name) in ("on", "off") else None,
                       "on": analysis_policy.resolve_switch(name, choices, group=group, policy=policy,
                                                            org=ent.org_id, plan=ent.plan),
                       "locked": enforced is not None, "org": enforced,
                       "reason": f"Set by your organization's admin ({ent.org_id})." if enforced else None})
    return states


def set_switch(on: bool, *, name: str = "store", client=None, store=None) -> dict:
    """Set the person's own ``name`` switch, keeping the others. Raises
    :class:`Locked` when their org enforces it. ``store`` is the library
    location (on: brindle's servers, off: this Mac), and setting it moves the
    plans there (:func:`local_library.set_location`)."""
    if name not in analysis_policy.SWITCHES:
        raise RuntimeError(f"no switch {name!r}: one of {', '.join(analysis_policy.SWITCHES)}")
    client, store = _session(client, store)
    state = next(s for s in switch_states(client, store) if s["name"] == name)
    if state["locked"]:
        raise Locked(f"your organization has {name} {'on' if state['org'] == 'enforced_on' else 'off'} "
                     "for everyone")
    if name == "store":
        from brindle.pro import local_library

        return local_library.set_location(local_library.SERVER if on else local_library.LOCAL,
                                          client=client, store=store)
    switches = {**fetch_switches(client, store), name: "on" if on else "off"}
    return api("PUT", "/me/analysis-docs/settings", {"switches": switches}, client=client, store=store)


TEAM_PLANS = ("team", "enterprise")      # the plans whose orgs have teams in the Library


def _org_plans(client, store) -> dict[str, str | None]:
    """Every org the person belongs to (``GET /orgs``), with its plan."""
    from brindle.pro import auth

    status, body = auth.authed(client, store, "GET", "/orgs")
    if status != 200 or not isinstance(body.get("orgs"), list):
        raise auth.AuthError("couldn't list the person's orgs", code="bad_response")
    return {str(o["org_id"]): o.get("plan") for o in body["orgs"] if isinstance(o, dict) and o.get("org_id")}


def _own_choice_decides(name: str, team: str, ent, client, store) -> bool:
    """Whether the person's own ``name`` switch alone decides a share from
    their own scope to their ``team``, as the Library weighs it, all read
    live (never the cache).

    ``team`` must be the active org's: one its policy names, or any, when no
    other org the person is in has a plan with teams. A person holds one team
    per org, so it is then also the team the Library weighs for their own
    scope, and both checks come out the same. A team the policy doesn't name
    has no setting of its own there. Then no enforced value may apply: the
    team's, or the org's own on Enterprise (by the org's live plan). A team
    that can't be placed in the active org (another org's): False."""
    plans = _org_plans(client, store)
    plan = plans.get(ent.org_id)
    if plan not in TEAM_PLANS or team not in _group_scopes(client, store):
        return False
    policy = analysis_policy.fetch(ent.org_id, client, store)
    others = [p for org, p in plans.items() if org != ent.org_id and p not in ("free", "pro")]
    if team not in policy["groups"] and others:
        return False
    values = [((policy["groups"].get(team) or {}).get("switches") or {}).get(name)]
    if plan == "enterprise":
        values.append(policy["switches"].get(name))
    return not any(v in ("enforced_on", "enforced_off") for v in values)


def own_switch_back_on(name: str, team: str, *, client=None, store=None) -> bool:
    """Turn the person's own ``name`` switch on when it is off (as moving their
    plans to this Mac leaves it) and it alone refused their share to ``team``
    (see :func:`_own_choice_decides`); otherwise write nothing. Returns whether
    it was turned on. Raises when the settings or the policy can't be read."""
    client, store = _session(client, store)
    ent = require_entitlement(store)
    switches = fetch_switches(client, store)
    if switches.get(name) != "off" or not _own_choice_decides(name, team, ent, client, store):
        return False
    api("PUT", "/me/analysis-docs/settings", {"switches": {**switches, name: "on"}}, client=client, store=store)
    return True


# -- shared editing ----------------------------------------------------------------------------------
#
# The server holds every doc as a chain of versions. A session reads a doc at
# a version (pinned in its receipt) and edits a living doc in a draft on the
# server tied to its session and branch, on top of that version. The draft
# publishes when the branch merges and is dropped when the branch is removed
# unmerged. The server combines edits to different sections; a clash on the
# same section is kept as a draft and sent to the session's supervisor to
# reconcile. Snapshot docs are never edited: new work supersedes them.
#
# Each draft is a row of its own (``analysis_drafts``: session, branch, doc,
# the workspace it was saved in and its drafter), apart from the agent and
# workspace rows, which may go first (a finished handoff's worker is
# removed before its branch merges). Its state: "open" while the branch is
# unmerged, "clash" once sent to the supervisor, and "publish" or "drop"
# while the server hasn't confirmed that yet (owed: sent again at the end of
# any agent's turn, :func:`on_turn`, whatever became of its session).

TOLD_ITEM = "analysis_doc_told"        # the newest version of a doc the agent was told about
CHECKED_ITEM = "analysis_docs_checked"  # when the agent's reads were last checked
CHECK_EVERY = 300.0                    # seconds between an agent's checks of its reads
SNAPSHOT = ("{doc} is a snapshot doc: it is never edited. Write a new doc for this work instead; "
            "it supersedes the old one.")


def _doc_path(doc_id: str, tail: str = "") -> str:
    from urllib.parse import quote

    return f"/analysis-docs/{quote(doc_id, safe='')}{tail}"


def _pins(db, agent_id: str, kind: str) -> dict[str, str]:
    from brindle import knowledge

    return {item: value for k, item, value in knowledge.receipt(db, agent_id) if k == kind}


def _version(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def read_doc(db, agent_id: str, doc_id: str, *, client=None, store=None) -> dict:
    """``doc_id`` at its newest version, pinned: the version is recorded as
    what ``agent_id`` read (as a brief's citations are)."""
    from brindle import knowledge
    from brindle.pro.analysis_brief import DOC_ITEM

    doc = api("GET", _doc_path(doc_id), client=client, store=store)
    knowledge.record_receipt(db, agent_id, [(DOC_ITEM, doc_id, str(doc.get("version", "")))])
    return doc


def drafts(db, session: str) -> dict[tuple[str, str], dict]:
    """The session's drafts: ``(branch, doc id)`` -> ``{"state", "by"}``."""
    rows = db.conn.execute("SELECT branch, doc_id, state, drafter FROM analysis_drafts WHERE session = ?",
                           (session,)).fetchall()
    return {(r["branch"], r["doc_id"]): {"state": r["state"], "by": r["drafter"]} for r in rows}


def _set_draft(db, session: str, branch: str, doc_id: str, state: str, by: str,
               workspace_id: str | None = None) -> None:
    """Record the draft's state; ``workspace_id`` is kept from its first save."""
    with db.tx() as c:
        c.execute("INSERT INTO analysis_drafts (session, branch, doc_id, workspace_id, drafter, state)"
                  " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (session, branch, doc_id) DO UPDATE SET"
                  " state = excluded.state, drafter = excluded.drafter,"
                  " workspace_id = COALESCE(excluded.workspace_id, workspace_id)",
                  (session, branch, doc_id, workspace_id, by, state))


def _forget_draft(db, session: str, branch: str, doc_id: str) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM analysis_drafts WHERE session = ? AND branch = ? AND doc_id = ?",
                  (session, branch, doc_id))


def save_draft(db, agent, branch: str, doc_id: str, files: list[dict], *, clashed_branch: str | None = None,
               client=None, store=None) -> str:
    """Put ``agent``'s edit of ``doc_id`` in its session's draft for
    ``branch``, on top of the version it read. When the session's supervisor
    reconciles a clash (on ``clashed_branch``, which may be left out when
    only one draft of the doc clashes), that draft is rebased instead and
    published at once (its branch has merged). Raises ``RuntimeError`` with
    the reason."""
    from brindle import autopilot
    from brindle.pro.analysis_brief import DOC_ITEM

    base = _version(_pins(db, agent.id, DOC_ITEM).get(doc_id))
    if base is None:
        raise RuntimeError(f"read {doc_id} first: an edit goes on top of the version you read")
    session = autopilot.root_of(db, agent.id)
    clashed = sorted(b for (b, d), s in drafts(db, session).items()
                     if d == doc_id and s.get("state") == "clash") if session == agent.id else []
    if clashed_branch is not None and clashed_branch not in clashed:
        raise RuntimeError(f"no clashed draft of {doc_id} on {clashed_branch}")
    if clashed_branch is None and len(clashed) > 1:
        raise RuntimeError(f"drafts of {doc_id} clash on branches {', '.join(clashed)}: name the one "
                           "to reconcile (clashed_branch)")
    target = clashed_branch or (clashed[0] if clashed else None)
    body = {"session": session, "branch": target or branch, "base_version": base, "files": files}
    status, resp = _call("PUT", _doc_path(doc_id, "/draft"), body, client=client, store=store)
    if status == 409 and resp.get("error") == "snapshot_doc":
        raise RuntimeError(SNAPSHOT.format(doc=doc_id))
    if status != 200:
        raise RuntimeError(resp.get("error") or f"HTTP {status}")
    if target:
        state = _settle(db, session, target, doc_id, "publish", agent.id, client, store)
        return {"done": f"Reconciled {doc_id} on {target}: published.",
                "clash": f"{doc_id} on {target} still clashes: see the message sent to you."
                }.get(state, f"Reconciled {doc_id} on {target}; brindle sends it again until the server takes it.")
    _set_draft(db, session, branch, doc_id, "open", agent.id, agent.workspace_id)
    return f"Draft of {doc_id} saved on version {base}; it publishes when {branch} merges."


def owed(db) -> dict[tuple[str, str, str], dict]:
    """The unconfirmed publishes and drops: ``(session, branch, doc id)`` ->
    ``{"op", "by"}``."""
    rows = db.conn.execute("SELECT session, branch, doc_id, state, drafter FROM analysis_drafts"
                           " WHERE state IN ('publish', 'drop')").fetchall()
    return {(r["session"], r["branch"], r["doc_id"]): {"op": r["state"], "by": r["drafter"]} for r in rows}


def _settle(db, session: str, branch: str, doc_id: str, op: str, by: str, client=None, store=None) -> str:
    """``op`` ("publish" or "drop") the session's draft of ``doc_id`` on
    ``branch``: owed (its state) until the server confirms. Returns "done",
    "clash" (the session's supervisor is told to reconcile it, never the
    person; with no session left, the draft is dropped instead) or the op
    still owed. Never raises."""
    from urllib.parse import urlencode

    from brindle import gates, knowledge

    _set_draft(db, session, branch, doc_id, op, by)
    ref = {"session": session, "branch": branch}
    try:
        if op == "publish":
            status, resp = _call("POST", _doc_path(doc_id, "/draft/publish"), ref, client=client, store=store)
        else:
            status, resp = _call("DELETE", _doc_path(doc_id, f"/draft?{urlencode(ref)}"), client=client, store=store)
    except Exception as e:  # noqa: BLE001 - owed: settled at a later turn
        log.info("analysis doc draft not settled (%s)", type(e).__name__)
        return op
    if status == 200:
        _forget_draft(db, session, branch, doc_id)
        if op == "publish":
            from brindle import knowledge

            knowledge.record_receipt(db, session, [(UPDATED_ITEM, doc_id, "published")])
        version = _version(resp.get("version"))
        if op == "publish" and version is not None:   # the drafter made this version: nothing to tell it
            knowledge.record_receipt(db, by, [(TOLD_ITEM, doc_id, str(version))])
            tell_readers(db, doc_id, version)
        return "done"
    if op == "publish" and status == 409 and resp.get("error") == "section_clash":
        if db.get_agent(session) is None:   # the session is gone: nobody is left to reconcile it
            return _settle(db, session, branch, doc_id, "drop", by, client, store)
        clashes = [str(c) for c in resp.get("clashes") or [] if isinstance(c, (str, int))]   # the sections' keys
        where = ", ".join(json.dumps(c) for c in clashes) or "a section"
        newest = _version(resp.get("head_version"))
        _set_draft(db, session, branch, doc_id, "clash", by)
        gates.tell(db, session,
                   f"[brindle] Your session's edit of analysis doc {doc_id} on branch {branch} clashes "
                   f"with version {newest or 'newer'} on {where}. Reconcile it: read the doc again "
                   f"(read_analysis_doc) and save the combined text with edit_analysis_doc "
                   f"(clashed_branch {json.dumps(branch)}); it publishes then.")
        return "clash"
    log.info("analysis doc draft not settled (HTTP %s)", status)
    return op


def _branch_drafts(db, ws, state: str) -> list[tuple[str, str, str]]:
    """``(session, doc id, drafter)`` of each draft saved in ``ws`` on its
    branch in ``state``: by the draft's own row, so it doesn't matter whether
    the agents that saved it are still there."""
    rows = db.conn.execute("SELECT session, doc_id, drafter FROM analysis_drafts"
                           " WHERE workspace_id = ? AND branch = ? AND state = ?",
                           (ws.id, ws.branch, state)).fetchall()
    return [(r["session"], r["doc_id"], r["drafter"]) for r in rows]


def publish_drafts(db, ws, *, client=None, store=None) -> None:
    """``ws``'s branch merged: publish its drafts. Never raises."""
    for session, doc_id, by in _branch_drafts(db, ws, "open"):
        _settle(db, session, ws.branch, doc_id, "publish", by, client, store)


def drop_drafts(db, ws, *, client=None, store=None) -> None:
    """``ws`` is being removed unmerged: drop its drafts. Never raises."""
    for session, doc_id, by in _branch_drafts(db, ws, "open"):
        _settle(db, session, ws.branch, doc_id, "drop", by, client, store)


def settle_owed(db, *, client=None, store=None) -> None:
    """Send again every publish and drop the server hasn't confirmed yet,
    whatever became of the session that owes it."""
    for (session, branch, doc_id), d in owed(db).items():
        if d.get("op") in ("publish", "drop"):
            _settle(db, session, branch, doc_id, d["op"], d.get("by", session), client, store)


def _tell_stale(db, agent_id: str, doc_id: str, version: int) -> bool:
    """Tell ``agent_id`` once that ``doc_id``, which it read at an older
    version, now has ``version``. Only the session is told, never the person."""
    from brindle import gates
    from brindle.pro.analysis_brief import DOC_ITEM

    read = _version(_pins(db, agent_id, DOC_ITEM).get(doc_id))
    told = _version(_pins(db, agent_id, TOLD_ITEM).get(doc_id))
    if read is None or version <= max(read, told or 0):
        return False
    key = (agent_id, TOLD_ITEM, doc_id)
    with db.tx() as c:
        previous = c.execute("SELECT content_hash FROM context_receipts WHERE task_id=?"
                             " AND item_kind=? AND item_id=?", key).fetchone()
        claim = c.execute(
            "INSERT INTO context_receipts (task_id, item_kind, item_id, content_hash) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (task_id, item_kind, item_id) DO UPDATE SET content_hash=excluded.content_hash"
            " WHERE CAST(context_receipts.content_hash AS INTEGER) < CAST(excluded.content_hash AS INTEGER)",
            (*key, str(version)))
        if not claim.rowcount:
            return False
    try:
        gates.tell(db, agent_id, f"[brindle] Analysis doc {doc_id}, which you read at version {read}, now has "
                                 f"version {version}. Read it again (read_analysis_doc) before you rely on it.")
    except Exception:
        with db.tx() as c:
            if previous is None:
                c.execute("DELETE FROM context_receipts WHERE task_id=? AND item_kind=? AND item_id=?"
                          " AND content_hash=?", (*key, str(version)))
            else:
                c.execute("UPDATE context_receipts SET content_hash=? WHERE task_id=? AND item_kind=?"
                          " AND item_id=? AND content_hash=?", (previous[0], *key, str(version)))
        raise
    return True


def tell_readers(db, doc_id: str, version: int) -> None:
    """Tell each running agent that read ``doc_id`` before ``version``."""
    from brindle.pro.analysis_brief import DOC_ITEM

    rows = db.conn.execute("SELECT task_id FROM context_receipts WHERE item_kind = ? AND item_id = ?",
                           (DOC_ITEM, doc_id)).fetchall()
    for (agent_id,) in rows:
        agent = db.get_agent(agent_id)
        if agent is not None and agent.result is None:
            _tell_stale(db, agent_id, doc_id, version)


def _newer(db, agent_id: str, client=None, store=None) -> list[tuple[str, int, int]]:
    """``(doc id, version read, newest version)`` of each doc ``agent_id``
    read that has a newer version (``POST /analysis-docs/versions``)."""
    from brindle.pro.analysis_brief import DOC_ITEM

    read = {d: v for d, v in ((d, _version(v)) for d, v in _pins(db, agent_id, DOC_ITEM).items()) if v is not None}
    if not read:
        return []
    versions = api("POST", "/analysis-docs/versions", {"doc_ids": sorted(read)}, client=client, store=store)
    return [(d, read[d], _version(v)) for d, v in sorted((versions.get("versions") or {}).items())
            if d in read and _version(v) is not None and _version(v) > read[d]]


def check_reads(db, agent_id: str, *, client=None, store=None) -> None:
    """Tell ``agent_id`` about the docs it read that changed since."""
    for doc_id, _, version in _newer(db, agent_id, client, store):
        _tell_stale(db, agent_id, doc_id, version)


def stale_before_result(db, agent_id: str, *, client=None, store=None) -> str | None:
    """Before ``agent_id``'s result (a report or a review verdict) is
    accepted: why it can't be yet, when a doc it read has a newer version
    it hasn't read. None to go ahead, also when the server can't be asked
    (the docs are context, never a reason to hold work up)."""
    from brindle import knowledge

    try:
        newer = _newer(db, agent_id, client, store)
    except Exception as e:  # noqa: BLE001
        log.info("analysis doc reads not checked (%s)", type(e).__name__)
        return None
    if not newer:
        return None
    knowledge.record_receipt(db, agent_id, [(TOLD_ITEM, d, str(v)) for d, _, v in newer])
    docs = ", ".join(f"{d} (you read version {r}, it is now at {v})" for d, r, v in newer)
    return (f"Not recorded yet: analysis docs you read have changed: {docs}. Read them again "
            "(read_analysis_doc), check your result still holds, then submit it again.")


def on_turn(db, agent, now: float | None = None) -> None:
    """At the end of ``agent``'s turn, at most every CHECK_EVERY seconds:
    tell it about docs it read that changed since (here or elsewhere), and
    send what any session still owes the server. Nothing is sent without
    reads to check or anything owed. Never raises."""
    import time

    from brindle import knowledge
    from brindle.pro.analysis_brief import DOC_ITEM

    any_owed = bool(owed(db))
    pending_repos = db.conn.execute("SELECT DISTINCT repo_root FROM landing_docs").fetchall()
    if not pending_repos and not any_owed and not _pins(db, agent.id, DOC_ITEM):
        return
    now = time.time() if now is None else now
    try:
        last = float(_pins(db, agent.id, CHECKED_ITEM).get("reads", "0"))
    except ValueError:
        last = 0.0
    if now - last < CHECK_EVERY:
        return
    knowledge.record_receipt(db, agent.id, [(CHECKED_ITEM, "reads", str(now))])
    for (repo_root,) in pending_repos:
        schedule_landing_docs(db, repo_root)
    try:
        check_reads(db, agent.id)
    except Exception as e:  # noqa: BLE001
        log.info("analysis doc reads not checked (%s)", type(e).__name__)
    if any_owed:
        settle_owed(db)
