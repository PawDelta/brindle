"""Connect GitHub: brindle's own sign-in to github.com.

A person connects once: with GitHub's device flow (:func:`device_start`, once
brindle's GitHub App has a client ID), a copy of their GitHub CLI sign-in (taken
at their click, the one moment gh's keychain item is read) or a fine-grained token
they paste. brindle keeps that credential itself, and git signs in to
``https://github.com`` through brindle's credential helper alone (:func:`answer`,
wired in by :mod:`brindle.git`): in the fetches brindle starts on its own, a clone
or push it runs for the person, and agents' panes. git's keychain helper and gh's
keychain item are never asked on those paths, so no dialog can come of them.

Where the token is kept (``storage`` in :func:`status`):

* ``keychain``: under the desktop app, whose daemon runs as the engine's signed
  helper app. The token is a keychain item only that program made and reads
  (brindle.mac_keychain), so macOS asks before giving it to anything else
  (``security``, another app, a script on brindle's own python3). Every other
  brindle process (the CLI, a hook, git's helper) asks the daemon. Reads never
  show a dialog: a locked keychain just means no answer, until it is unlocked.
  Only connecting, which the person clicked, may ask them to unlock it.
* ``file``: everywhere else (a CLI install, a build without the helper, a daemon
  that isn't the helper), and by choice (``brindle github connect --file``, or
  ``BRINDLE_GITHUB_STORE=file``): a 0600 file in a 0700 folder under brindle's
  home, which no dialog can stand in front of.

Beside it, in that folder, is what isn't secret: who is connected, how, and until
when. So "is there a connection" never touches the keychain.

What none of this does is keep the credential from agents. They run as the
person: a command brindle's rules don't recognise can read the file, or ask the
daemon the way git's helper in their own pane must be able to. The rules are not
a sandbox. What a taken credential is worth is set by its kind: a fine-grained
token reaches the repositories and permissions it was made for until it expires;
a copy of gh's sign-in reaches everything gh does and doesn't expire; a device
flow's token reaches the repositories the person installed the app on, for eight
hours, and is renewed (:func:`_renew`) with a refresh token kept beside it.

Nothing here logs or raises a token. The credential helper writes the token to
stdout only as Git's credential-protocol reply, which Git consumes to sign in.
"""

from __future__ import annotations

import contextlib
import contextvars
import ctypes
import functools
import hashlib
import http.client
import json
import math
import os
import re
import secrets
import shlex
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from brindle import filelock, keystore, mac_keychain, private_file, spawn

SERVICE = "brindle-github"
ITEM_ACCOUNT = "connection"
# What git must be asking about for the helper to answer: never another host or scheme,
# whatever a repo's config has git ask.
ORIGIN = ("https", "github.com")
# The helper's word to git that nobody else is to be asked: no other helper, askpass or terminal.
QUIT = "quit=true\n"
API = "https://api.github.com"
ROUTES = ("gh", "token", "device")
# brindle's GitHub App (getbrindle, owned by PawDelta), both public. With no client ID
# there is no device flow. The slug only makes the link for choosing repositories.
CLIENT_ID = "Iv23liqhCOQwF1qqR89e"
CLIENT_ID_ENV = "BRINDLE_GITHUB_CLIENT_ID"
APP_SLUG = "getbrindle"
APP_SLUG_ENV = "BRINDLE_GITHUB_APP_SLUG"
DEVICE_CODE_URL = "https://github.com/login/device/code"
TOKEN_URL = "https://github.com/login/oauth/access_token"
DEVICE_URL = "https://github.com/login/device"
RENEW_EARLY_SECONDS = 300.0      # a token this close to its end is renewed before git is given it
RENEW_LOCK_FILE = "renew.lock"
_renewing = threading.Lock()
STORE_ENV = "BRINDLE_GITHUB_STORE"
REFUSED_FILE = "refused"            # holds the generation GitHub (or the keychain) no longer takes
ITEMS_FILE = "items"                # every generation that may have a keychain item (see "the store")
STAGING_PREFIX = "staging-"         # a generation's staging lock file
LOCK_FILE = "lock"
ATTEMPT_FILE = "attempt"            # the device flow that may still connect (see "the device flow")
_threads = threading.Lock()
CONNECTION_PATH = "/v1/github/connection"
CREDENTIAL_PATH = "/v1/github/credential"     # git's helper asking the daemon: see daemon.auth
REQUEST_PATH = "/v1/github/request"           # a pull request or CI read the daemon makes (api), for agents too
WRITE_PATH = f"{REQUEST_PATH}/write"          # a change it makes (api): a person's route, not an agent's
HELPER_APP = "Library/LoginItems/brindle.app"   # in the app's Contents, beside the engine
MAX_TOKEN = 255
HTTP_SECONDS = 15.0
GRAPHQL_BYTES = 4 * 1024 * 1024
GH_COPY_SECONDS = 60.0       # the keychain may ask the person to unlock it: they clicked, so it may wait for them
ASK_DAEMON_SECONDS = 10.0
CONNECT_SECONDS = 90.0       # a connect sent on to the daemon, which may be waiting at that dialog
_EXPIRY_FORMATS = ("%Y-%m-%d %H:%M:%S %Z", "%Y-%m-%d %H:%M:%S %z")


class ConnectError(Exception):
    """Connecting didn't work. ``code`` is the service error's; the message never carries a token."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# -- which program this is --------------------------------------------------------------------------


@functools.lru_cache
def is_helper() -> bool:
    """Whether this process is the engine's signed helper app (the app's daemon): the one
    program that makes and reads the keychain item. ``sys.executable`` says python3 there
    too, so the process's own image is asked."""
    if sys.platform != "darwin":
        return False
    size = ctypes.c_uint32(4096)
    image = ctypes.create_string_buffer(size.value)
    if ctypes.CDLL(None)._NSGetExecutablePath(image, ctypes.byref(size)) != 0:
        return False
    return os.path.realpath(image.value.decode()).endswith(f"/{HELPER_APP}/Contents/MacOS/brindle")


def helper_installed() -> bool:
    """Whether this engine is the desktop app's, with its helper app: connections made
    here belong in that helper's keychain item, so they go through the daemon."""
    parents = Path(sys.executable).resolve().parents    # <app>/Contents/Resources/engine/python/bin/python3
    return (sys.platform == "darwin" and len(parents) > 4 and parents[4].name == "Contents"
            and (parents[4] / HELPER_APP).is_dir())


def _file_chosen(file: bool) -> bool:
    return file or os.environ.get(STORE_ENV, "").strip().lower() == "file"


# -- the store ----------------------------------------------------------------------------------
#
# A connection is one generation: a record (who, how, until when, where the token is) and
# the token it names. A change stages the new generation's token where nothing reads it yet
# (a keychain item under a name of its own; with ``file`` storage, inside the new record's
# own temp file), publishes the record with one rename, and only then removes the token of
# the generation before. So:
#
# * a reader finds a record and the token that goes with it, never one side of a change;
# * a change that fails, at either step, leaves the old connection whole, also when it was
#   moving between the keychain and the file;
# * a removal that fails leaves an orphan to remove at a later change, never a record
#   without its token.
#
# No keychain item is ever without something that names it. Three things say what an item
# is, and none of them is a guess about time:
#
# * the list (ITEMS_FILE): a generation goes on it before its item is made, making the
#   item waits on that write, and it comes off only once the item's removal has succeeded;
# * the record: the generation it names is the live one;
# * the generation's staging lock: the connect that stages it holds that from before it
#   is listed until it has published it or taken it back, however long a dialog keeps it.
#   The system gives the lock back if the process dies.
#
# A listed generation that is not the live one and whose staging lock is free is in
# nobody's use: an old one replaced, one disconnected, or one a connect left behind. That
# is all clearing away removes, so whatever fails on the way (a publish, a removal, a write
# of the list itself, the process), a later change still finds the item and removes it,
# and never one a connect is still about to make or publish.
#
# Publishing, the memory of a refusal and that list change under one lock, across threads
# and processes. Staging, which may wait at a keychain dialog, and reading don't take it.


def _dir() -> Path:
    from brindle.config import brindle_home

    return brindle_home() / SERVICE


def _store():
    """The connection's record: what isn't secret, and with ``file`` storage the token too.
    Its save is one rename of a file written under a name of its own."""
    return keystore.FileStore(_dir(), "connection")


def _generation(record: dict) -> str:
    return record.get("generation") or ""


def _item(record: dict) -> mac_keychain.Item:
    """The keychain item of ``record``'s generation."""
    generation = _generation(record)
    return mac_keychain.Item(SERVICE, f"{ITEM_ACCOUNT}-{generation}" if generation else ITEM_ACCOUNT)


def store_paths() -> list[str]:
    """What holds the credential on disk, for the lists of what agents may not read."""
    return [str(_dir())]


@contextlib.contextmanager
def _lock(name: str = LOCK_FILE, threads: threading.Lock = _threads):
    """Alone among brindle's threads and processes in changing what is committed (or, by
    another ``name``, in renewing a token). Never taken twice by one thread, and never
    held across anything that can wait on a person."""
    folder = _dir()
    private_file.make_dir(folder)
    fd = os.open(folder / name, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        with threads:
            filelock.acquire(fd)
            yield
    finally:
        os.close(fd)        # which gives the lock back


def _write(name: str, text: str) -> None:
    """``text`` as the small file ``name`` beside the record, whole or not at all, and
    this user's alone (on Windows an ACL of its own, not the folder's)."""
    private_file.write_text(_dir() / name, text)


def _load() -> dict | None:
    try:
        record = _store().load()
    except (keystore.CredentialError, OSError):
        return None     # a store that can't be trusted is no connection
    return record if record and record.get("route") in ROUTES else None


def _refused(record: dict) -> bool:
    """Whether ``record``'s generation is the one on record as no use: a refusal of an
    earlier generation, arriving late, says nothing of this one."""
    try:
        return (_dir() / REFUSED_FILE).read_text(encoding="utf-8") == _generation(record)
    except OSError:
        return False


def note_refused(record: dict) -> None:
    """``record``'s credential is no use any more (GitHub turned it down, or its keychain
    item is gone or no longer this program's): it isn't given to git again until the person
    connects again, so no poll keeps trying it. Nothing, if another connection was committed
    meanwhile."""
    with contextlib.suppress(OSError), _lock():
        committed = _load()
        if committed is not None and _generation(committed) == _generation(record):
            _write(REFUSED_FILE, _generation(record))


def _items() -> dict[str, float]:
    """Every generation that may have a keychain item, with when it was listed. OSError
    when the list is there and can't be read: it is never taken for empty, as the next
    write would then forget what it named."""
    try:
        listed = json.loads((_dir() / ITEMS_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        raise OSError("brindle's list of keychain items can't be read") from None
    if not isinstance(listed, dict):
        raise OSError("brindle's list of keychain items can't be read")
    return {g: at for g, at in listed.items() if isinstance(at, (int, float))}


def _list_item(generation: str) -> None:
    """Put ``generation`` on the list, before its item is made. OSError when that can't be
    written: the caller then makes no item."""
    with _lock():
        listed = _items()
        listed[generation] = time.time()
        _write(ITEMS_FILE, json.dumps(listed))


@contextlib.contextmanager
def _staging(generation: str, wait: bool = True):
    """The staging lock of ``generation``: held, for all of it, by the connect that lists,
    makes and publishes (or takes back) its item. ``wait`` off is clearing away looking in:
    it yields False when that connect is still at work, in any thread or process. Taken
    before the lock on what is committed, never the other way round."""
    folder = _dir()
    private_file.make_dir(folder)
    fd = os.open(folder / f"{STAGING_PREFIX}{generation}", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            filelock.acquire(fd, blocking=wait)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)        # which gives the lock back


def _remove_item(generation: str) -> None:
    """Remove ``generation``'s keychain item and, only once it is gone, take it off the
    list. With its staging lock held. A removal that doesn't work leaves it listed."""
    if not _item({"generation": generation}).delete():
        return
    with _lock():
        listed = _items()
        listed.pop(generation, None)
        if listed:
            _write(ITEMS_FILE, json.dumps(listed))
        else:
            (_dir() / ITEMS_FILE).unlink(missing_ok=True)
    (_dir() / f"{STAGING_PREFIX}{generation}").unlink(missing_ok=True)


def _clean_up() -> None:
    """Remove the keychain items in nobody's use: each listed generation that is not the
    live one and that no connect is staging. Nothing here can break a connection, and
    nothing it fails at is forgotten: an item leaves the list only after it is gone."""
    if not is_helper():
        return      # the items are the helper's to remove: they stay listed for it
    try:
        with _lock():
            listed = list(_items())
    except OSError:
        return
    for generation in listed:
        with contextlib.suppress(OSError, keystore.CredentialError), _staging(generation, wait=False) as free:
            if not free:
                continue        # its connect is still at work: it may yet make the item, or publish it
            # Read strictly (a record that can't be read is not "no connection"), and with that
            # connect out of the way: only it could have made this generation the live one.
            committed = _store().load()
            if (committed is not None and committed.get("storage") == "keychain"
                    and _generation(committed) == generation):
                continue
            _remove_item(generation)


def _past(when: object) -> bool:
    return isinstance(when, (int, float)) and when <= time.time()


def _ends_at(record: dict) -> float | None:
    """When the person has to connect again: for a token that renews, when its refresh
    token runs out, not the token itself."""
    return record.get("refresh_expires_at") or record.get("expires_at")


def _expired(record: dict) -> bool:
    return _past(_ends_at(record))


def _committed() -> tuple[dict, str | None] | None:
    """The committed connection and its token, of one generation; None without a
    connection. The token is None where it can't be had: in a process that isn't the one
    holding it, or from a keychain that is locked (which passes) or no longer gives it
    (which goes on record). Read without any dialog."""
    record = _load()
    for _ in range(2):      # a reconnect may publish between the record's read and the item's: once more
        if record is None:
            return None
        if record.get("storage") != "keychain":
            return record, record.get("token")
        if not is_helper():
            return record, None
        try:
            secret = _item(record).load()
        except mac_keychain.Refused as e:
            if not e.locked:
                note_refused(record)
            return record, None
        if secret is not None:
            return record, secret.decode()
        latest = _load()
        if latest is not None and _generation(latest) == _generation(record):
            note_refused(record)        # still the committed one, and its item is gone
            return record, None
        record = latest
    return (record, None) if record is not None else None


def connected() -> bool:
    """Whether the person connected GitHub, working or not. Reads nothing secret."""
    return _load() is not None


def credential() -> tuple[str, str] | None:
    """(username, password) for git on github.com, in the process that holds the token."""
    record = _load()
    if record is None or _refused(record) or _expired(record):
        return None
    _renew(record)
    got = _committed()
    if got is None or not got[1] or _refused(got[0]) or _past(got[0].get("expires_at")):
        return None
    return got[0].get("login") or "x-access-token", _token_of(got[1])


def _token_of(secret: str) -> str:
    """The token in what is stored: a renewable one has its refresh token after a space."""
    return secret.partition(" ")[0]


def _grant(record: dict, token: str, grant: dict, client: str) -> str:
    """Put a device flow (or renewal) answer's times on ``record``; what to store for it."""
    now = time.time()
    lasts, refresh, renews = (grant.get(k) for k in ("expires_in", "refresh_token", "refresh_token_expires_in"))
    if isinstance(lasts, (int, float)):
        record["expires_at"] = now + lasts
    if not isinstance(refresh, str) or not refresh or not isinstance(renews, (int, float)):
        return token
    record.update(refresh_expires_at=now + renews, client_id=client)
    return f"{token} {refresh}"


def _renewable(record: dict) -> bool:
    """Whether ``record``'s token is at its end and there is a refresh token to use."""
    return (bool(record.get("refresh_expires_at")) and not _refused(record) and not _expired(record)
            and _past((record.get("expires_at") or 0) - RENEW_EARLY_SECONDS))


def _renew(record: dict) -> None:
    """Renew a device flow's token that is running out. A refresh token works once, so one
    renewal runs at a time, across processes, and reads the connection again once it is
    its turn. Never raises and never asks the person anything: a renewal that fails leaves
    the connection as it is, on record as refused only when GitHub refuses the refresh
    token."""
    if not _renewable(record):
        return
    with contextlib.suppress(ConnectError, mac_keychain.Refused, keystore.CredentialError, OSError), \
            _lock(RENEW_LOCK_FILE, _renewing):
        got = _committed()
        if got is None or not got[1] or not _renewable(got[0]):
            return
        record, secret = got
        # A renewal's answer is the only copy of the next refresh token, so don't spend this
        # one unless the store takes a write: save what is already there over itself.
        proven = {**record, "generation": secrets.token_hex(8)}
        if not _keep(proven, secret, ask=False, replacing=_generation(record)):
            return
        record = proven
        _code, _headers, body = _http(TOKEN_URL, "", urllib.parse.urlencode({
            "client_id": record["client_id"], "grant_type": "refresh_token",
            "refresh_token": secret.partition(" ")[2]}).encode())
        token = body.get("access_token")
        if body.get("error") == "bad_refresh_token":
            note_refused(record)
        elif isinstance(token, str) and token:
            renewed = {**record, "generation": secrets.token_hex(8)}
            del renewed["refresh_expires_at"]
            renewed.pop("token", None)
            # Not over a connect or disconnect made while GitHub was answering.
            _keep(renewed, _grant(renewed, token, body, record["client_id"]), ask=False,
                  replacing=_generation(record))


# -- what the app, the CLI and doctor show ---------------------------------------------------------


def gh_available() -> bool:
    """Whether a copy of gh's sign-in can be offered: gh is installed and signed in to
    github.com. Asks gh's config only, which reads no keychain item."""
    from brindle import git

    return git.gh_credential_helper() is not None


def status() -> dict:
    """The connection as GET /v1/github/connection gives it. Never the token, and no
    keychain read."""
    record = _load()
    return {
        "connected": record is not None,
        "login": record.get("login") if record else None,
        "route": record["route"] if record else None,
        "storage": (record.get("storage") or "file") if record else None,
        "expires_at": _ends_at(record) if record else None,
        "needs_reconnect": record is not None and (_refused(record) or _expired(record)),
        "gh_available": gh_available(),
        "device_available": bool(client_id()),
        "install_url": install_url() if record and record["route"] == "device" else None,
    }


def client_id() -> str:
    """The GitHub App's client ID; "" while there is none."""
    return os.environ.get(CLIENT_ID_ENV, "").strip() or CLIENT_ID


def install_url() -> str:
    """Where the person chooses which repositories a device flow's token reaches: those
    they install brindle's GitHub App on."""
    slug = os.environ.get(APP_SLUG_ENV, "").strip() or APP_SLUG
    return f"https://github.com/apps/{slug}/installations/new" if slug else "https://github.com/settings/installations"


def describe(state: dict) -> str:
    """``status()`` in a sentence, for `brindle github status` and doctor."""
    if not state["connected"]:
        return "not connected: git uses your own credentials" + (
            " (`brindle github connect` can copy your GitHub CLI sign-in)" if state["gh_available"]
            else " (`brindle github connect --token` gives brindle its own sign-in)")
    how = {"gh": "a copy of your GitHub CLI sign-in", "token": "a token you pasted",
           "device": "GitHub's sign-in for brindle's app"}[state["route"]]
    where = "brindle's keychain item" if state["storage"] == "keychain" else "a 0600 file"
    line = f"connected as {state['login']} with {how}, kept in {where}"
    if state["expires_at"]:
        line += f", expires {time.strftime('%Y-%m-%d', time.localtime(state['expires_at']))}"
    if state["needs_reconnect"]:
        return line + "; it no longer works: connect again"
    if state.get("install_url"):
        line += f". It reaches the repositories you install the app on: {state['install_url']}"
    return line


# -- asking the daemon ----------------------------------------------------------------------------


def _daemon(method: str, body: dict | None = None, path: str = CONNECTION_PATH) -> dict:
    """``method`` on one of the daemon's person routes (by default the connection's), as the
    person (its token): for a CLI under the desktop app, whose connection lives in the
    daemon's keychain item. The daemon refuses an agent's processes."""
    from brindle.daemon import holds, lifecycle

    closed = ConnectError("daemon_unavailable", "under the desktop app brindle keeps this sign-in in its keychain "
                          "item, which only the running app can reach: open brindle and try again, or pass --file "
                          "to keep it in a 0600 file instead")
    token = (lifecycle.read_info() or {}).get("token")
    if not token:
        raise closed
    seconds = CONNECT_SECONDS
    if path == WRITE_PATH:
        _request_limit(seconds)
        spawn.begin_write()
        seconds = _request_limit(seconds)
    conn = holds.daemon_connection(seconds)
    try:
        conn.request(method, path, json.dumps(body or {}),
                     {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        resp = conn.getresponse()
        data = json.loads(resp.read() or b"{}")
    except (OSError, ValueError, http.client.HTTPException):
        raise closed from None
    finally:
        conn.close()
    if not isinstance(data, dict):
        raise closed
    if resp.status != 200:
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        raise ConnectError(str(error.get("code") or "internal"), str(error.get("message") or "brindle refused"))
    return data


def _through_daemon(file: bool) -> bool:
    """Whether a connect made in this process belongs to the daemon instead."""
    return helper_installed() and not is_helper() and not _file_chosen(file)


# -- connecting ---------------------------------------------------------------------------------


def login() -> str | None:
    """The connected account's login. Reads nothing secret."""
    record = _load()
    return record.get("login") if record else None


def graphql(query: str) -> dict | None:
    """GitHub's GraphQL answer to ``query`` as the connected person, in the process that
    holds the token; None without a usable credential or an answer."""
    got = credential()
    if got is None:
        return None
    status_code, _headers, body = _http(f"{API}/graphql", got[1], json.dumps({"query": query}).encode(),
                                        limit=GRAPHQL_BYTES)
    return body if status_code == 200 else None


def identity() -> str | None:
    """The connected account's login, or None without a connection. Where this process can't
    tell by itself (it can't read brindle's store, or a sandbox shows it an empty one while its
    pane signs git in through brindle) the daemon is asked. ConnectError when neither can say."""
    try:
        record, unreadable = _store().load(), False
    except (keystore.CredentialError, OSError):
        record, unreadable = None, True
    if record and record.get("route") in ROUTES:
        return record.get("login")
    if not unreadable and "_github-credential" not in os.environ.get("GIT_CONFIG_PARAMETERS", ""):
        return None
    return _ask_request({}).get("login")


# The REST requests brindle's pull requests and CI reads make, and so all the daemon makes for another process.
_REQUESTS = {"GET": r"pulls(?:/\d+(?:/commits)?)?|commits/[0-9A-Za-z]+/(?:pulls|status|check-runs)",
             "POST": r"pulls", "PUT": r"pulls/\d+/merge", "PATCH": r"pulls/\d+"}
_REPO = r"repos/(?!\.\.?/)[\w.-]+/(?!\.\.?/)[\w.-]+"
_request_end: contextvars.ContextVar[float | None] = contextvars.ContextVar("github_request_end", default=None)


@contextlib.contextmanager
def request_budget(seconds: float | None = None, *, end: float | None = None):
    """One budget for the whole command, including a deadline sent by a local caller."""
    if end is not None and not -math.inf < end < math.inf:
        raise ConnectError("invalid", "invalid GitHub request deadline")
    ends = [value for value in (_request_end.get(), end) if value is not None]
    if seconds is not None:
        ends.append(time.monotonic() + seconds)
    token = _request_end.set(min(ends, default=None))
    try:
        yield
    finally:
        _request_end.reset(token)


def _request_limit(seconds: float) -> float:
    dl = spawn.current()
    end = _request_end.get()
    if end is not None:
        now = time.monotonic()
        seconds = min(now + seconds, end) - now
    seconds = spawn.left(seconds)
    if seconds <= 0 or (dl is not None and not dl.committed and dl.stopped):
        raise ConnectError("deadline", "the GitHub request deadline passed or the request stopped")
    return seconds


def _effective_end() -> float | None:
    dl = spawn.current()
    end = _request_end.get()
    if dl is not None and not dl.committed:
        end = dl.at if end is None else min(end, dl.at)
    return end


def _request_body(body: dict) -> dict:
    """Carry the caller's absolute bound over the local daemon socket."""
    end = _effective_end()
    return body if end is None else {**body, "deadline": end}


def api(method: str, path: str, body: dict | None = None, *, local: bool = False,
        start_by: float | None = None) -> tuple[int, dict | list]:
    """``method`` on GitHub's REST ``path`` as the connected person, from any of brindle's
    processes: (status, JSON body). A process that doesn't hold the token has the daemon make
    the request (``local``: this is the daemon) and gets only the answer; it makes a change
    only for the person, never for an agent's processes. ConnectError without a usable
    sign-in, or an answer."""
    pattern = _REQUESTS.get(method)
    repository = method == "GET" and re.fullmatch(_REPO, path)     # the repository itself: is it a fork
    if not repository and (pattern is None or not re.fullmatch(rf"{_REPO}/(?:{pattern})(?:\?[\w.=&%~-]*)?", path)
                           or method == "PATCH" and set(body or {}) != {"body"}):
        raise ConnectError("invalid", "not a request brindle makes")
    if method == "PUT":
        head = (body or {}).get("sha")
        if not isinstance(head, str) or not re.fullmatch(r"[a-fA-F0-9]{40}", head):
            raise ConnectError("invalid", "brindle can't merge this PR without its expected head SHA")
    _request_limit(HTTP_SECONDS)
    record = _load()
    if not local and (record is None or record.get("storage") == "keychain" and not is_helper()):
        asked = {"method": method, "path": path, "body": body}
        if method == "GET":
            got = _ask_request(asked)
        else:
            # The request's deadline governs admission. Only the command's
            # own budget still applies once the daemon starts the write.
            asked.update(deadline=_request_end.get(), start_by=_effective_end())
            got = _daemon("POST", asked, WRITE_PATH)
        return got["status"], got["body"]
    usable = credential()
    if usable is None:
        raise ConnectError("github_token_invalid", "brindle's GitHub sign-in can't be used: connect again")
    data = None if body is None else json.dumps(body).encode()
    _request_limit(HTTP_SECONDS)
    if method != "GET":
        if start_by is not None and not time.monotonic() < start_by < math.inf:
            raise ConnectError("deadline", "the GitHub request deadline passed before the write")
        spawn.begin_write()
    status_code, _headers, answered = _http(f"{API}/{path}", usable[1], data, limit=GRAPHQL_BYTES, method=method)
    if status_code == 401:
        # On record as when git is turned down: only if it is still the connection's token.
        answer("erase", f"protocol={ORIGIN[0]}\nhost={ORIGIN[1]}\npassword={usable[1]}\n", local=True)
    if method == "GET":
        _request_limit(HTTP_SECONDS)
    return status_code, answered


def _ask_request(body: dict) -> dict:
    """The daemon's answer on its GitHub request route (empty ``body``: who is connected)."""
    from brindle.daemon import holds

    seconds = _request_limit(HTTP_SECONDS + ASK_DAEMON_SECONDS)
    got = holds.call(REQUEST_PATH, _request_body(body), seconds)
    _request_limit(HTTP_SECONDS)
    if got is None:
        raise ConnectError("daemon_unavailable", "brindle's app couldn't be asked about its GitHub sign-in")
    return got


def _http(url: str, token: str, data: bytes | None = None, *, limit: int = keystore.MAX_BLOB,
          method: str | None = None) -> tuple[int, dict[str, str], dict]:
    """GET ``url`` as ``token`` (POST with ``data``, else ``method``; with no token, as brindle's app, to
    github.com's sign-in): (status, headers, JSON body). ConnectError when GitHub can't be reached, or air-gap mode forbids asking."""
    from brindle import airgap

    try:
        airgap.guard(url, "GitHub sign-in check")
    except airgap.AirGapError as e:
        raise ConnectError("github_unreachable", str(e)) from None
    sent = {"Accept": "application/vnd.github+json" if token else "application/json", "User-Agent": "brindle"}
    if token:
        sent["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=sent, method=method)
    context = ssl.create_default_context()
    seconds = _request_limit(HTTP_SECONDS) if method is not None else HTTP_SECONDS
    try:
        with urllib.request.urlopen(request, timeout=seconds, context=context) as resp:
            status_code, headers, raw = resp.status, resp.headers, resp.read(limit)
    except urllib.error.HTTPError as e:
        status_code, headers, raw = e.code, e.headers, b""
        if not token:       # the sign-in names what went wrong in the body
            with contextlib.suppress(OSError):
                raw = e.read(limit)
    except (urllib.error.URLError, OSError, ValueError):
        raise ConnectError("github_unreachable", "couldn't reach GitHub to check the sign-in") from None
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        body = {}
    return (status_code, {k.lower(): v for k, v in (headers or {}).items()},
            body if isinstance(body, (dict, list)) else {})


def _expiry(header: str | None) -> float | None:
    """When GitHub says the token expires (its ``github-authentication-token-expiration``
    header), as a timestamp; None for one that doesn't, or a date it words another way."""
    for form in _EXPIRY_FORMATS:
        try:
            when = datetime.strptime((header or "").strip(), form)
        except ValueError:
            continue
        return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()
    return None


def _connect(route: str, token: str, file: bool, grant: dict | None = None,
             attempt: str | None = None) -> dict:
    """Check ``token`` with GitHub, then keep it as the connection. The old one stays
    until the new one is known to work."""
    token = token.strip()
    if not token or len(token) > MAX_TOKEN or not token.isascii() or not token.isprintable() or " " in token:
        raise ConnectError("github_token_invalid", "that doesn't look like a GitHub token")
    status_code, headers, body = _http(f"{API}/user", token)
    if status_code in (401, 403):
        raise ConnectError("github_token_invalid", "GitHub didn't accept that token: it may be expired, revoked, "
                                                   "or waiting for an organization's approval")
    login = body.get("login")
    if status_code != 200 or not isinstance(login, str) or not login:
        raise ConnectError("github_unreachable", f"GitHub answered the sign-in check with HTTP {status_code}")
    in_keychain = is_helper() and not _file_chosen(file)
    record = {"route": route, "login": login, "saved_at": time.time(), "generation": secrets.token_hex(8),
              "storage": "keychain" if in_keychain else "file",
              "expires_at": _expiry(headers.get("github-authentication-token-expiration"))}
    secret = token if grant is None else _grant(record, token, grant, client_id())
    try:
        if not _keep(record, secret, ask=True, attempt=attempt):
            raise _device_error("cancelled")
    except (mac_keychain.Refused, keystore.CredentialError, OSError) as e:
        if isinstance(e, mac_keychain.Refused):
            raise ConnectError("not_stored", "the keychain didn't take the sign-in (locked, or its dialog was "
                                             "dismissed): unlock it and connect again") from None
        raise ConnectError("not_stored", f"couldn't keep the connection: {e}") from None
    return status()


def _keep(record: dict, secret: str, *, ask: bool, replacing: str | None = None,
          attempt: str | None = None) -> bool:
    """Make ``record``, with ``secret``, the connection (see "the store"). ``ask``: the
    keychain may have the person unlock it. ``replacing``: a renewal, kept only if that
    generation is still the committed one. ``attempt``: a device flow's, kept only if it
    is still the current one. Whether it was kept."""
    generation = _generation(record)
    staged = _item(record) if record["storage"] == "keychain" else None
    try:
        # This connect's own lock on its generation, for as long as it may yet make or publish
        # the item: clearing away, here or in another process, leaves the generation alone meanwhile.
        with _staging(generation) if staged is not None else contextlib.nullcontext():
            listed = False
            try:
                # Stage: nothing reads this generation yet. Its item is on the list before it
                # exists. The person asked, so macOS may have them unlock the keychain, and the
                # lock on what is committed is not held while it does.
                if staged is not None:
                    _list_item(generation)
                    listed = True
                    staged.save(secret.encode(), ask=ask)
                else:
                    record["token"] = secret
                # Publish: from this rename on, this is the connection.
                with _lock():
                    with contextlib.suppress(OSError):
                        for abandoned in _dir().glob(".connection.*.tmp"):  # a write that died half way: no writer is in here now
                            abandoned.unlink(missing_ok=True)
                    if replacing is not None:
                        committed = _load()
                        current = committed is not None and _generation(committed) == replacing
                    else:
                        current = attempt is None or _current_attempt() == attempt
                    if current:
                        if replacing is None:       # a flow still waiting mustn't replace this one
                            _end_attempt()
                        _store().save(record)
                        # Past the rename nothing may fail this connect: what was staged is the connection now.
                        with contextlib.suppress(OSError):
                            (_dir() / REFUSED_FILE).unlink(missing_ok=True)
            except (mac_keychain.Refused, keystore.CredentialError, OSError):
                # The connection before this one is as it was. Take back what was staged: now
                # if that works, and if not, it stays on the list for a later change.
                if listed:
                    with contextlib.suppress(OSError):
                        _remove_item(generation)
                raise
    finally:
        # Only now the token of the generation before, if it has one of its own, and any left from earlier.
        _clean_up()
    return current


def connect_token(token: str, *, file: bool = False, local: bool = False) -> dict:
    """Connect with a token the person pasted (a fine-grained one, made for the repositories
    brindle should reach). ``file``: keep it in the 0600 file whatever this install would
    choose. ``local``: this process is the one to keep it (the daemon, answering its route)."""
    if not isinstance(token, str):
        raise ConnectError("github_token_invalid", "that doesn't look like a GitHub token")
    if not local and _through_daemon(file):
        return _daemon("POST", {"route": "token", "token": token})
    return _connect("token", token, file)


def connect_gh(*, file: bool = False, local: bool = False) -> dict:
    """Connect with a copy of the GitHub CLI's sign-in, taken now, because the person asked.
    This is the one place gh's own store is read: on macOS that is its keychain item, so a
    locked keychain may ask here, once, with the person there to answer. brindle then has the
    same access gh has."""
    if not local and _through_daemon(file):
        return _daemon("POST", {"route": "gh"})
    unavailable = ConnectError("github_gh_unavailable", "the GitHub CLI isn't installed, or isn't signed in to "
                               "github.com: run `gh auth login` first, or connect with a token instead")
    exe = shutil.which("gh")
    if exe is None or not gh_available():
        raise unavailable
    try:
        proc = spawn.read([exe, "auth", "token", "-h", ORIGIN[1]], timeout=GH_COPY_SECONDS, to_its_end=True)
    except (OSError, subprocess.SubprocessError, spawn.Busy):
        raise unavailable from None
    token = proc.stdout.strip() if proc.returncode == 0 else ""
    if not token:
        raise unavailable
    return _connect("gh", token, file)


# -- the device flow ------------------------------------------------------------------------------
#
# GitHub's sign-in for an app with no secret: brindle asks for a code, the person types it
# at DEVICE_URL, and brindle polls until GitHub hands over the token. The caller drives the
# polling (the app, or device_wait for the CLI), so nothing is held between two polls.
#
# A start or a poll can be on its way to GitHub while the person cancels, starts again,
# connects another way or disconnects. So one attempt is current (ATTEMPT_FILE): a start
# claims it before asking GitHub (then holds it as a hash of its device code), each of
# those takes it away, before changing anything else, and a start's code is given out,
# or a poll's token kept, only if its attempt is still the one.

_DEVICE_ERRORS = {
    "expired_token": ("github_device_expired", "the code ran out before GitHub was told: connect again"),
    "access_denied": ("github_device_denied", "the sign-in was cancelled on GitHub"),
    "device_flow_disabled": ("github_device_disabled", "brindle's GitHub app doesn't allow this sign-in: "
                                                       "paste a token instead"),
    "cancelled": ("github_device_cancelled", "this sign-in was cancelled or replaced by another"),
}


def _attempt(device_code: str) -> str:
    return hashlib.sha256(device_code.encode()).hexdigest()


def _current_attempt() -> str | None:
    try:
        return (_dir() / ATTEMPT_FILE).read_text(encoding="utf-8")
    except OSError:
        return None


def _end_attempt() -> None:
    """No flow is current any more. With the lock held; OSError when that can't be made so."""
    (_dir() / ATTEMPT_FILE).unlink(missing_ok=True)


def device_cancel(device_code: str, *, file: bool = False, local: bool = False) -> dict:
    """End the flow of ``device_code``, if it is still the current one; ``status()`` as it
    then stands (connected, when its token was published before this)."""
    if not local and _through_daemon(file):
        return _daemon("POST", {"route": "device", "device_code": device_code, "cancel": True})
    try:
        with _lock():
            if _current_attempt() == _attempt(device_code):
                _end_attempt()
    except OSError as e:
        raise ConnectError("not_stored", f"couldn't cancel the sign-in: {e}") from None
    return status()


def _device_error(error: object) -> ConnectError:
    return ConnectError(*_DEVICE_ERRORS.get(str(error), (
        "github_device_failed", "GitHub refused the sign-in: connect again, or paste a token instead")))


def _device_client() -> str:
    client = client_id()
    if not client:
        raise ConnectError("github_device_unavailable", "this brindle has no GitHub app to sign in with: "
                                                        "connect with a token instead")
    return client


def device_start(*, file: bool = False, local: bool = False) -> dict:
    """Ask GitHub for a code: ``status()`` with ``device``, holding the ``user_code`` to
    show, where to type it, and what :func:`device_poll` needs."""
    if not local and _through_daemon(file):
        return _daemon("POST", {"route": "device"})
    asked = urllib.parse.urlencode({"client_id": _device_client()}).encode()
    claim = secrets.token_hex(16)
    try:
        with _lock():       # the newest start holds it, whichever GitHub answers first
            _write(ATTEMPT_FILE, claim)
    except OSError as e:
        raise ConnectError("not_stored", f"couldn't start the sign-in: {e}") from None
    status_code, _headers, body = _http(DEVICE_CODE_URL, "", asked)
    if body.get("error"):
        raise _device_error(body["error"])
    code, shown = body.get("device_code"), body.get("user_code")
    if not isinstance(code, str) or not code or not isinstance(shown, str) or not shown:
        raise ConnectError("github_unreachable", f"GitHub answered the sign-in request with HTTP {status_code}")
    try:
        with _lock():
            if _current_attempt() != claim:
                raise _device_error("cancelled")
            _write(ATTEMPT_FILE, _attempt(code))
    except OSError as e:
        raise ConnectError("not_stored", f"couldn't start the sign-in: {e}") from None
    return {**status(), "device": {"user_code": shown, "verification_uri": DEVICE_URL, "device_code": code,
                                   "interval": int(body.get("interval") or 5),
                                   "expires_in": int(body.get("expires_in") or 900)}}


def device_poll(device_code: str, interval: int, *, file: bool = False, local: bool = False) -> dict:
    """Ask GitHub once whether the person entered the code. Connected: ``status()`` with
    no ``device``. Not yet: ``device.interval``, the seconds to wait before asking again."""
    if not local and _through_daemon(file):
        return _daemon("POST", {"route": "device", "device_code": device_code, "interval": interval})
    status_code, _headers, body = _http(TOKEN_URL, "", urllib.parse.urlencode({
        "client_id": _device_client(), "device_code": device_code,
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}).encode())
    error = body.get("error")
    if error == "slow_down":
        interval = int(body.get("interval") or interval + 5)
    if error in ("authorization_pending", "slow_down"):
        return {**status(), "device": {"interval": interval}}
    if error:
        raise _device_error(error)
    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        raise ConnectError("github_unreachable", f"GitHub answered the sign-in check with HTTP {status_code}")
    try:
        return _connect("device", token, file, body, _attempt(device_code))
    except ConnectError as e:
        if e.code != "github_unreachable":
            raise
        # The code is used up, so polling on can't get this token again: the flow is over.
        raise ConnectError("github_device_failed", "GitHub signed you in but couldn't be reached to "
                                                   "finish: connect again for a new code") from None


def device_wait(flow: dict, *, file: bool = False, wait=None) -> dict:
    """Poll for ``flow`` (``device_start``'s ``device``), as often as GitHub allows, until
    connected, refused or the code runs out. GitHub being unreachable once ends nothing."""
    wait = wait or threading.Event().wait
    interval, deadline = flow["interval"], time.monotonic() + flow["expires_in"]
    try:
        while time.monotonic() < deadline:
            wait(interval)
            try:
                state = device_poll(flow["device_code"], interval, file=file)
            except ConnectError as e:
                if e.code != "github_unreachable":
                    raise
                continue
            if not state.get("device"):
                return state
            interval = state["device"]["interval"]
    except KeyboardInterrupt:       # a poll already sent to the daemon mustn't connect after all
        with contextlib.suppress(ConnectError):
            device_cancel(flow["device_code"], file=file)
        raise
    raise _device_error("expired_token")


def disconnect(*, local: bool = False) -> dict:
    """Forget the connection. Nothing is revoked on GitHub: a copied sign-in is still gh's
    own, and a pasted token may be in use elsewhere; the person deletes a token on GitHub.
    ConnectError when the record couldn't be removed: the connection is then still there,
    and nothing says otherwise. Clearing its token away afterwards can't fail it."""
    record = _load()
    if record is not None and record.get("storage") == "keychain" and not is_helper() and not local:
        return _daemon("DELETE")
    try:
        with _lock():
            _end_attempt()          # nor may a waiting flow connect again; first, so a failure changes nothing
            _store().delete()       # from here on there is no connection
            # Past that nothing may fail this disconnect.
            with contextlib.suppress(OSError):
                (_dir() / REFUSED_FILE).unlink(missing_ok=True)
    except (keystore.CredentialError, OSError) as e:
        # Still connected, and said so: git and agents can use the credential as before.
        raise ConnectError("not_disconnected", f"couldn't forget the connection, which is still in place: {e}") from None
    # Only then its token, if it has one of its own: still listed if it can't be removed
    # now, and never removed while the record names it.
    _clean_up()
    return status()


# -- git's credential helper ----------------------------------------------------------------------


def helper_command() -> str:
    """The helper as git's config names it: this brindle, asked for ``_github-credential``."""
    from brindle.providers import brindle_invocation

    return "!" + shlex.join([*brindle_invocation(), "_github-credential"])


def git_helper() -> str | None:
    """The helper for git to ask, for as long as the person is connected: also once
    GitHub has stopped taking the credential or it has run out, when the helper ends
    git's asking (QUIT). Dropping it then would hand github.com back to git's keychain helper, or
    to gh's, just when the person has to connect again: a dialog, or another account's
    credential used without a word. Only disconnecting gives their helpers back."""
    return helper_command() if connected() else None


def answer(action: str, request: str, *, local: bool = False) -> str:
    """What the helper tells git (gitcredentials' protocol: ``key=value`` lines in and out).

    ``get`` gives the connection's credential, for ``https://github.com`` only. ``erase``
    is git saying GitHub refused what it was given: when that was this credential, it goes
    on record (note_refused). ``store`` keeps nothing: brindle already has it.

    A process that can't answer by itself passes git's question on to the daemon
    (``local``: this is the daemon answering). That is every process but the daemon
    when the token is in its keychain item, and one that can't read brindle's store at
    all: git under Codex's sandbox, which is denied the folder (and sees it as absent).

    A ``get`` that a connection can't answer (refused, run out, its keychain locked, the
    daemon not there to ask) ends git's asking (QUIT): with an empty answer git would go
    on to an askpass program or the terminal, which can raise a dialog or sign in as
    someone else. Only with no connection at all is the answer empty."""
    fields = dict(line.split("=", 1) for line in request.splitlines() if "=" in line)
    if (fields.get("protocol"), fields.get("host")) != ORIGIN:
        return ""
    stop = QUIT if action == "get" else ""
    record = _load()
    if record is None or record.get("storage") == "keychain" and not is_helper():
        if local:
            return stop if record is not None else ""
        return _ask_daemon(action, request, stop)
    if action == "get":
        got = credential()
        return f"username={got[0]}\npassword={got[1]}\n" if got else stop
    if action == "erase":
        got = _committed()
        if got is not None and got[1] and fields.get("password") == _token_of(got[1]):
            note_refused(got[0])
    return ""


def _ask_daemon(action: str, request: str, unanswered: str) -> str:
    """git's question, answered by the daemon over its Unix socket; ``unanswered`` when it
    isn't there to ask."""
    from brindle.daemon import holds

    got = holds.call(CREDENTIAL_PATH, {"action": action, "request": request}, ASK_DAEMON_SECONDS)
    return got["answer"] if got and isinstance(got.get("answer"), str) else unanswered


def main(argv: list[str]) -> int:
    """``brindle _github-credential <get|store|erase>``, as git runs it. git only does for
    github.com, so a ``get`` that goes wrong here ends its asking too, rather than leaving
    it to go on to an askpass program."""
    action = argv[0] if argv else ""
    try:
        said = answer(action, sys.stdin.read())
    except Exception:  # noqa: BLE001 - whatever broke, git must not fall through to a prompt
        said = QUIT if action == "get" else ""
    # CodeQL py/clear-text-logging-sensitive-data (alert #19): this is Git's
    # credential-protocol channel, not a log. Git consumes the password field
    # from stdout to authenticate; redacting it would break the helper.
    sys.stdout.write(said)
    return 0
