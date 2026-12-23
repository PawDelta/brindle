"""Debug logs for confirmed brindle staff accounts, uploaded to brindle.

* :func:`record` appends one JSON line to ``$BRINDLE_HOME/debug/debug.log``
  (rotated to ``debug.log.1`` past :data:`MAX_BYTES`), only while the
  current sign-in is known to be staff and hasn't turned logging off.
  Secret-shaped values are redacted and the home directory becomes ``~``
  before anything is written. It never raises.
* Logging defaults to on once ``/me`` confirms staff. A saved choice to turn
  it off persists. A failed staff check keeps the last confirmed answer for
  local recording. A sign-in change or confirmed loss of staff access stops it.
* :class:`Uploader` runs in the daemon and posts what was written since its
  last upload to ``POST /debug/logs`` on the account's brindle Pro base URL,
  every :data:`INTERVAL_S`, after a fresh staff check with the account's auth.

Recovery timings are buffered separately, then emitted to the daemon log
only for a confirmed staff account. Account checks run after recovery on
a detached observer thread, independent of the debug-upload setting.

Sidebar call site (watch.py, where it logs a caught draw error or a restart):
``debuglog.record("sidebar", "error", str(e), {"traceback": traceback.format_exc()})``.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import platform
import re
import threading
import time
import uuid
from pathlib import Path

import brindle
from brindle import config, filelock, private_file, sweep_timing

log = logging.getLogger(__name__)

SETTING = "debug_logs"          # ~/.brindle/config.json: an explicit user choice
MAX_BYTES = 1024 * 1024         # debug.log is rotated past this (one old file is kept)
MAX_TEXT = 2000                 # a message or detail string is cut to this
MAX_ENTRY = 32 * 1024           # an entry's encoded size; a bigger detail is replaced by a marker
MAX_BATCH = 500                 # entries per upload
INTERVAL_S = 180.0
STAFF_TTL_S = 300.0
# After ``/me`` couldn't be asked (offline, a server error), no process asks
# again for this long: an offline install doesn't try on every command.
STAFF_BACKOFF_S = 3600.0
NOT_STAFF_RECHECK_S = 86400.0   # the daemon's own re-ask for an account that isn't staff: most aren't
LEVELS = ("debug", "info", "warning", "error")

_lock = threading.Lock()
_staff: dict[str, tuple[bool | None, float]] = {}
_staff_answer_writes = threading.Lock()
# A denial takes effect before the disk write, and survives a failed write.
_staff_denied: set[tuple[Path, str]] = set()
_app_version: str | None = None
_upload_refusals: set[int] = set()


def _dir() -> Path:
    return config.brindle_home() / "debug"


def log_path() -> Path:
    return _dir() / "debug.log"


def rotated_path() -> Path:
    return _dir() / "debug.log.1"


def _wanted() -> bool:
    return config.user_settings().get(SETTING, True) is True


def enabled() -> bool:
    from brindle import active_ping

    return _wanted() and active_ping.debug_account()[1] is True


# -- scrubbing --------------------------------------------------------------------------------


_SENSITIVE_KEY = re.compile(r"(?i)token|secret|passw|authoriz|credential|api[_-]?key|cookie|"
                            r"session|private[_-]?key|signature")
_AUTH_HEADER = re.compile(r"(?i)\b(bearer|basic|token)(\s+)[A-Za-z0-9._~+/=-]{8,}")


def scrub(value):
    """``value`` (a string, or JSON-shaped data) with secrets redacted and the
    home directory written as ``~``: secret-shaped text, an ``Authorization``
    style credential, and anything under a key that names a secret."""
    if isinstance(value, str):
        from brindle import kb, redact

        text = redact.mask(value)       # before ~: an env value may hold the home path
        home = str(Path.home())
        text = text.replace(home, "~") if home not in ("", "/") else text
        text = _AUTH_HEADER.sub(lambda m: m.group(1) + m.group(2) + kb.REDACTED, text)
        return kb.redact(text)[:MAX_TEXT]
    if isinstance(value, dict):
        from brindle import kb

        return {str(scrub(k)): kb.REDACTED if _SENSITIVE_KEY.search(str(k)) else scrub(v)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub(str(value))


# -- writing ----------------------------------------------------------------------------------


def record(source: str, level: str, message: str, detail=None) -> bool:
    """Append one entry while debug logs are on; True if it was written."""
    try:
        if not enabled():
            return False
        entry = {"ts": time.time(), "source": scrub(str(source))[:64],
                 "level": level if level in LEVELS else "info", "message": scrub(str(message)),
                 "detail": scrub(detail)}
        line = _encode(entry)
        if len(line) > MAX_ENTRY:   # a detail too big to keep: say so instead
            entry["detail"] = {"truncated": True, "bytes": len(line)}
            line = _encode(entry)
        path = log_path()
        with _locked():
            if path.exists() and path.stat().st_size + len(line) > MAX_BYTES:
                os.replace(path, rotated_path())
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
        return True
    except Exception:  # noqa: BLE001 - debug logging must never break what it logs
        log.debug("brindle: couldn't write a debug log entry", exc_info=True)
        return False


@contextlib.contextmanager
def _locked():
    """Held around a rotation or a write, and while the uploader opens the
    files, in every process (the sidebar writes from its own)."""
    private_file.make_dir(_dir())
    with _lock:
        fd = os.open(_dir() / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            filelock.acquire(fd)
            yield
        finally:
            os.close(fd)     # closing releases the lock


def _encode(entry: dict) -> bytes:
    return (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")


def note_app_version(version) -> None:
    """The desktop app's version, as it reports it, for the uploads' ``client``."""
    global _app_version
    if isinstance(version, str) and version:
        _app_version = version[:64]


# -- the account --------------------------------------------------------------------------------


def _account():
    """(store, transport) for the signed-in brindle Pro account; transport None
    is the default one."""
    from brindle.pro import credentials

    return credentials.default_store(), None


def _snapshot():
    """One read of the credentials and the client for the backend they name:
    (client, creds, store)."""
    from brindle.pro import auth

    store, transport = _account()
    creds = store.load() or {}
    return auth.Client(creds.get("base_url"), transport=transport), creds, store


def _identity(client, creds: dict) -> str:
    """Which signed-in account (and backend) the credentials are: a staff answer
    is only ever reused for the same one."""
    who = creds.get("entitlement") or creds.get("refresh_token") or ""
    return hashlib.sha256(f"{client.base}\0{who}".encode()).hexdigest()


class _Changed(Exception):
    """The stored credentials stopped being the snapshot's (another account
    signed in, or they were rotated elsewhere): the next call uses the new ones."""


def _fresh(client, store, snap: dict) -> dict | None:
    """``snap`` with an access token that isn't due, rotated from ``snap``'s own
    refresh token on ``snap``'s backend if it is; None when signed out."""
    from brindle.pro import auth

    if not snap.get("refresh_token"):
        return None
    if snap.get("access_token") and \
            float(snap.get("access_expires_at") or 0) > time.time() + auth.ACCESS_SLACK:
        return snap
    rotated = _rotated(client, store, snap)
    if rotated is None:
        raise _Changed
    return rotated


def _ask_staff(client, snap: dict) -> bool | None:
    """``/me`` on the snapshot's backend with its access token: True or False
    when it answered, None for any other reply (a server error, a refused
    token, a 403 or 429): only an answer says whether the account is staff."""
    status, body = client.call("GET", "/me", token=snap["access_token"])
    if status != 200:
        return None
    return body.get("staff") is True


# Per sign-in records, each file one map {sign-in key: entry}: what one sign-in
# writes never touches another's. The oldest go past this many.
MAX_SIGNINS = 16


def _staff_failure_path() -> Path:
    return config.brindle_home() / "staff-check.json"      # {"failures": {key: when it failed}}


def _staff_answer_path() -> Path:
    return config.brindle_home() / "staff.json"            # {"answers": {key: staff}}


def _records(path: Path, field: str) -> dict:
    try:
        got = config._read_json(path).get(field)
    except (OSError, ValueError, AttributeError):
        return {}
    return got if isinstance(got, dict) else {}


@contextlib.contextmanager
def _staff_records_locked():
    path = config.brindle_home() / "staff.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        filelock.acquire(fd)
        yield
    finally:
        os.close(fd)


def _set_record(path: Path, field: str, key: str, value, *, remove_on_failure: bool = False) -> bool:
    """Set or remove ``key``'s entry, returning whether it was saved or already set."""
    try:
        with _staff_records_locked():
            saved = _records(path, field)
            entries = dict(saved)
            if value is None:
                if entries.pop(key, None) is None:
                    return True
            else:
                if entries.get(key) == value:
                    return True
                entries.pop(key, None)
                entries[key] = value
                while len(entries) > MAX_SIGNINS:
                    del entries[next(iter(entries))]
            try:
                config._replace_json(path, {field: entries})
            except (OSError, ValueError):
                if remove_on_failure and key in saved:
                    # Keep the same lock so removal can't erase a newer answer.
                    del saved[key]
                    config._replace_json(path, {field: saved})
                return False
    except (OSError, ValueError):
        return False
    return True


def entitlement_sub(creds: dict) -> str | None:
    """The subject of ``creds``' entitlement, read without checking its
    signature (only to tell sign-ins apart), or None."""
    try:
        from brindle.pro import license

        payload = str(creds.get("entitlement") or "").split(".")[1]
        sub = license._json_object(license._b64decode(payload)).get("sub")
    except Exception:  # noqa: BLE001 - no readable entitlement
        return None
    return sub if isinstance(sub, str) and sub else None


def _signin_key(base: str, creds: dict) -> str | None:
    """Which sign-in on which backend ``creds`` are, kept across token
    refreshes and org switches: the sign-in's own id, or (credentials saved
    before sign-ins had one) the entitlement's subject. None when neither is
    there."""
    who = creds.get("signin")
    if not isinstance(who, str) or not who:
        sub = entitlement_sub(creds)
        if sub is None:
            return None
        who = f"sub:{sub}"
    return hashlib.sha256(f"{base}\0{who}".encode()).hexdigest()


def remember_staff(base: str, creds: dict, value: bool) -> None:
    """Keep ``/me``'s answer for ``creds``' sign-in (on ``base``), for
    :func:`cached_staff`. Only an answer is kept: a failed ask never is."""
    key = _signin_key(base, creds)
    if key is not None:
        path = _staff_answer_path()
        entry = path, key
        answer = value is True
        with _staff_answer_writes:
            if not answer:
                _staff_denied.add(entry)
            if _set_record(path, "answers", key, answer, remove_on_failure=not answer) or answer:
                _staff_denied.discard(entry)
        # And where the daily ping reads it, so its send never reads the
        # credentials: for the sign-in stored now, under its marker.
        from brindle import active_ping

        active_ping.learn_staff()


def cached_staff() -> bool | None:
    """Whether the signed-in account is staff, from the answer kept the last
    time ``/me`` answered for this sign-in, without asking anything: False
    when signed out, None when the credentials can't be read, no answer was
    kept for this sign-in (another account's never counts), or the sign-in
    is on another backend than the one the daily ping goes to (its answer
    says nothing of that one). The ping's trigger keeps this answer for its
    send (active_ping.learn_staff), so no call made with the account's
    tokens goes out with it."""
    from brindle.pro import auth

    try:
        store, _ = _account()
        creds = store.load() or {}
        if not (creds.get("refresh_token") or creds.get("entitlement")):
            return False
        base = auth.base_url(creds.get("base_url"))
        if base != auth.base_url():
            return None
    except Exception:  # noqa: BLE001 - unreadable: unknown
        return None
    return _staff_answer(_signin_key(base, creds))


def _staff_answer(key: str | None) -> bool | None:
    if key is None:
        return None
    path = _staff_answer_path()
    entry = path, key
    if entry in _staff_denied:
        return False
    value = _records(path, "answers").get(key)
    if entry in _staff_denied:
        return False
    return value if isinstance(value, bool) else None


def staff_backing_off(account: str) -> bool:
    """Whether a failed ``/me`` ask for ``account`` (its sign-in, see
    :func:`staff`), in this process or another, was seen less than
    :data:`STAFF_BACKOFF_S` ago: until then :func:`staff` answers None
    without asking. Another account's failure never counts."""
    try:
        failed = float(_records(_staff_failure_path(), "failures").get(account) or 0)
    except (TypeError, ValueError):
        return False
    return 0 <= time.time() - failed < STAFF_BACKOFF_S


def _note_staff_failure(account: str) -> None:
    # The hour counts from when the failure was seen, not from when the ask began.
    _set_record(_staff_failure_path(), "failures", account, time.time())


def _forget_staff_failure(account: str) -> None:
    """Clear ``account``'s failed ask after an ask of its own that answered."""
    _set_record(_staff_failure_path(), "failures", account, None)


def staff(refresh: bool = False) -> bool | None:
    """Whether the signed-in account is brindle staff: True, False (the server
    said no, the session was revoked, or no account), or None when it can't
    be asked (offline, a server error, a refresh that failed). Asked with one
    snapshot of the credentials (never reloaded), and kept for
    :data:`STAFF_TTL_S` under that snapshot's account. After an ask for this
    account that failed, no ask (but a ``refresh``) for :data:`STAFF_BACKOFF_S`."""
    from brindle.pro import auth

    now = time.time()
    try:
        client, snap, store = _snapshot()
    except Exception:  # noqa: BLE001 - no credential store: not staff
        return False
    got = _staff.get(_identity(client, snap))
    if not refresh and got and now - got[1] < STAFF_TTL_S:
        return got[0]
    # The back-off's own key: the sign-in, kept across token refreshes, so an
    # ask that fails for one account never holds off another (or a sign-out).
    account = _signin_key(client.base, snap) or _identity(client, snap)
    # Signed out there is nothing to ask, whatever an earlier account's ask did.
    if not refresh and snap.get("refresh_token") and staff_backing_off(account):
        return None
    try:
        snap = _fresh(client, store, snap)
        value = False if snap is None else _ask_staff(client, snap)
    except _Changed:
        return None
    except auth.AuthError as e:
        if e.code == "record_changed":      # another account signed in meanwhile: its turn next
            return None
        if not e.revoked:       # offline, or the backend failed (a refresh's 503 included)
            value = None
        else:
            snap, value = None, False       # the session was revoked: not staff
    except Exception:  # noqa: BLE001 - unknown: neither staff nor not, and not asked again soon
        value = None
    if value is None:
        _note_staff_failure(account)
    else:
        _forget_staff_failure(account)
        if snap:
            remember_staff(client.base, snap, value)
        else:
            from brindle import active_ping

            active_ping.learn_staff()
    _staff.clear()      # only the current account's answer is kept
    _staff[_identity(client, snap or {})] = (value, now)
    return value


def checked(fresh: bool = False) -> dict:
    """Report the effective setting. ``fresh`` asks the backend for staff status."""
    from brindle import active_ping
    from brindle.pro import auth

    generation = auth.signin_generation_or_none()
    answer = staff(refresh=fresh)
    _, kept = active_ping.debug_account()
    if generation is None or generation != auth.signin_generation_or_none():
        return {"enabled": False, "staff": False}
    is_staff = (answer if fresh or kept is None else kept) is True
    return {"enabled": is_staff and kept is True and _wanted(), "staff": is_staff}


class _TimingBuffer:
    """One recovery's observations, shared by its copied thread contexts."""

    def __init__(self):
        self.records = []
        self.lock = threading.Lock()
        self.closed = False

    def append(self, record):
        with self.lock:
            if not self.closed:
                self.records.append(record)

    def finish(self, publish):
        with self.lock:
            self.closed = True
            records, self.records = tuple(self.records), []
        if records:
            # Neither a backend failure nor failure to start the observer may
            # change recovery's outcome. Late, abandoned workers drop timings.
            with contextlib.suppress(Exception):
                publish(records)


_timing_buffer: contextvars.ContextVar[_TimingBuffer | None] = contextvars.ContextVar("recovery_timings", default=None)


@contextlib.contextmanager
def recovery_timings(enabled: bool = True, *, publish=None):
    """Buffer until all sessions are back, then ask staff off the resume path.

    Nested resumes share the start's buffer; a standalone gated resume owns
    its own. No account or backend lookup happens while collecting records.
    Shutdown can supply a publisher that persists the records before exit.
    """
    if not enabled or _timing_buffer.get() is not None:
        yield
        return
    buffer = _TimingBuffer()
    token = _timing_buffer.set(buffer)
    try:
        yield
    finally:
        _timing_buffer.reset(token)
        buffer.finish(publish or _publish_timings)


def recovery_timing(logger, message, *args):
    if (buffer := _timing_buffer.get()) is not None:
        buffer.append((logger, message, args))


def _write_timings(records):
    try:
        if staff() is True:
            for logger, message, args in records:
                logger.warning(message, *args)
    except Exception:  # noqa: BLE001 - unavailable account diagnostics are discarded
        pass


def _publish_timings(records):
    threading.Thread(target=_write_timings, args=(records,), name="brindle-recovery-timings", daemon=True).start()


def write_exit_timings(records, *, staff_authorized: bool):
    """Persist exit timings using the staff decision captured before shutdown."""
    if staff_authorized and enabled():
        for logger, message, args in records:
            record(logger.name, "info", message % args)


def set_enabled(on: bool) -> dict:
    """Turn debug logs on (staff only: PermissionError otherwise) or off."""
    if on and staff(refresh=True) is not True:
        raise PermissionError("debug logs are only for brindle staff accounts")
    config.set_user(SETTING, bool(on))
    return checked()


# -- uploading ----------------------------------------------------------------------------------


def install_id() -> str:
    path = _dir() / "install_id"
    try:
        got = path.read_text(encoding="utf-8").strip()
        if got:
            return got
    except OSError:
        pass
    new = uuid.uuid4().hex
    private_file.make_dir(path.parent)
    path.write_text(new, encoding="utf-8")
    return new


def _client_info() -> dict:
    return {"install_id": install_id()[:64], "app_version": _app_version or "unknown",
            "engine_version": brindle.__version__[:64], "os": f"{platform.system()} {platform.release()}"[:64]}


def _cursor_path() -> Path:
    return _dir() / "uploaded.json"


def _open_logs() -> list:
    """debug.log.1 and debug.log, oldest first, as (open file, [device, inode]),
    opened together under the lock so no rotation falls between them. Each is
    identified by its open descriptor, so a rotation after this can't change
    which file an offset belongs to (rotation renames, so the inode moves with it)."""
    files = []
    with _locked():
        for path in (rotated_path(), log_path()):
            try:
                f = path.open("rb")
            except OSError:
                continue
            st = os.fstat(f.fileno())
            files.append((f, [st.st_dev, st.st_ino]))
    return files


def _pending() -> tuple[list[dict], dict | None]:
    """The entries written since the last upload (at most :data:`MAX_BATCH`),
    oldest first, and the cursor after them: ``{file, offset}`` naming the file
    by its identity, so it still points at the right place after a rotation."""
    try:
        cursor = json.loads(_cursor_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cursor = None
    opened = _open_logs()
    files, start = opened, 0
    if isinstance(cursor, dict):
        # Past the file the cursor is in (a file it doesn't name is all new).
        for i, (_, fid) in enumerate(opened):
            if fid == cursor.get("file"):
                files, start = opened[i:], int(cursor.get("offset") or 0)
                break
    entries, last = [], None
    try:
        for i, (f, fid) in enumerate(files):
            offset = start if i == 0 else 0
            f.seek(offset)
            for raw in f:
                if not raw.endswith(b"\n") or len(entries) >= MAX_BATCH:
                    break
                offset += len(raw)
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    entries.append(entry)
            last = {"file": fid, "offset": offset}
            if len(entries) >= MAX_BATCH:
                break
    finally:
        for f, _ in opened:
            f.close()
    return entries, last


def _rotated(client, store, snap: dict) -> dict | None:
    """``snap`` with a fresh access token, rotated from ``snap``'s own refresh
    token on ``snap``'s backend; None when the stored credentials aren't
    ``snap``'s any more (another account, or rotated elsewhere): the next run uses them."""
    from brindle.pro import auth

    with auth.refresh_lock():
        if (store.load() or {}).get("refresh_token") != snap.get("refresh_token"):
            return None
        return auth._rotate(client, store, snap, time.time())


def upload_once() -> int:
    """Post what's pending as an account checked to be staff; the number of
    entries the server took.

    The staff check and the post use one snapshot of the credentials (one
    access token, one backend), taken once at the start: the store is never read
    again to pick the account or the backend, so an account switch meanwhile
    can't send the batch as an account that wasn't checked. The next run picks
    the new account up."""
    from brindle.pro import auth

    if not enabled():
        return 0
    try:
        client, snap, store = _snapshot()
        snap = _fresh(client, store, snap)
        if snap is None:
            return 0
        is_staff = _ask_staff(client, snap)
        if is_staff is None:
            return 0
        remember_staff(client.base, snap, is_staff)
        _staff.clear()
        _staff[_identity(client, snap)] = (is_staff, time.time())
        if not is_staff:
            return 0
        token = snap["access_token"]
        entries, cursor = _pending()
        if not entries or not _wanted():
            return 0
        status, _ = client.call("POST", "/debug/logs",
                                auth.JSONBody({"client": _client_info(), "entries": entries}),
                                token=token)
    except Exception:  # noqa: BLE001 - offline or air-gapped: try at the next interval
        log.debug("brindle: debug log upload failed", exc_info=True)
        return 0
    if not 200 <= status < 300:
        if status not in _upload_refusals:
            _upload_refusals.add(status)
            log.warning("brindle: debug log upload refused (HTTP %s)", status)
        return 0
    _cursor_path().write_text(json.dumps(cursor), encoding="utf-8")
    _upload_refusals.clear()
    return len(entries)


class Uploader:
    """The daemon's background upload, every :data:`INTERVAL_S`."""

    def __init__(self, interval: float = INTERVAL_S) -> None:
        self.interval = interval
        self._stop = threading.Event()
        self._not_staff_at: float | None = None     # when a not-staff account was last re-asked

    def start(self) -> None:
        threading.Thread(target=self._run, name="brindle-debuglog", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        from brindle import active_ping

        while not self._stop.is_set():
            try:
                if _wanted():
                    signed_in, is_staff = active_ping.debug_account()
                    if is_staff is True:
                        sweep_timing.run("debug_log_upload", upload_once)
                    elif signed_in is not False:
                        now = time.time()
                        last = self._not_staff_at
                        if is_staff is None or last is None or not 0 <= now - last < NOT_STAFF_RECHECK_S:
                            self._not_staff_at = now
                            staff()
            except Exception:  # noqa: BLE001 - the next interval tries again
                log.debug("brindle: debug log upload pass failed", exc_info=True)
            if self._stop.wait(self.interval):
                break
