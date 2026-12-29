"""Where brindle keeps secrets: the OS keychain, or a 0600 file.

In order of preference:

* macOS: the login keychain, through ``security``. The secret is written via
  ``security -i`` on stdin, so it never appears on a command line.
* Linux: the Secret Service, through ``secret-tool`` (secret on stdin).
* Otherwise: a file under ``$BRINDLE_HOME`` (default ``~/.brindle``), created
  0600 inside a 0700 directory. Reading refuses a file or directory that is
  group/world accessible, not owned by the user, or a symlink. On Windows the
  ACLs say that, not the modes (brindle.private_file).

``BRINDLE_PRO_CREDENTIAL_STORE=keychain|secret-service|file`` forces one.
Secrets are never logged. Values are JSON objects, stored base64 encoded.

This module is shared: brindle Pro keeps its sign-in here (service
``brindle-pro``), and ``brindle keys`` keeps model API keys (service
``brindle-keys``, one entry per variable).
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from brindle import filelock, pidctl, private_file, spawn

STORE_LIMIT = 30.0   # seconds a keychain / secret-tool lookup may take, waiting for room included
STORE_WRITE_LIMIT = 30.0   # seconds a write may take once it has started (a brindle.spawn action)

ACCOUNT = "default"
MAX_BLOB = 64 * 1024
MAX_SECURITY_LINE = 4096   # bytes `security -i` reads as one command, its newline included
ROOM = 1024 * 1024         # bytes check_room writes: more than a store's own write needs
FORCE_ENV = "BRINDLE_PRO_CREDENTIAL_STORE"
KEYCHAIN_READ_TTL = 30.0  # seconds before another process's changes become visible
# brindle's items are written by `security`, so reading them with `security`
# raises no dialog, but a locked keychain does, and each read would raise it
# anew. So a read that ended in a dialog's refusal stops all reads, across
# brindle's processes, until the person acts (forget_refused): however long
# later, polling must not ask again. `security` exits with the status's low byte:
# errSecAuthFailed (denied) and errSecUserCanceled. Other failures raised no
# dialog, and keep failing or recover on their own.
# A background or periodic call must never open a prompt: before it gets a
# fallback, check that every process the fallback runs (a credential helper and
# its keychain backend) is noninteractive, else keep it out of background calls.
KEYCHAIN_DIALOG_EXITS = frozenset({51, 128})
KEYCHAIN_REFUSED_FILE = "keychain-refused"
KEYCHAIN_UNBLOCK = "Unlock the keychain, then run `brindle keys unblock` before trying again."


def _refused_marker() -> Path:
    from brindle.config import brindle_home

    return brindle_home() / KEYCHAIN_REFUSED_FILE


def _note_refused() -> None:
    with contextlib.suppress(OSError):
        marker = _refused_marker()
        private_file.make_dir(marker.parent)      # brindle home
        marker.touch()


def forget_refused() -> None:
    """The person acted (a key saved, `brindle keys unblock`): the keychain may be asked again."""
    with contextlib.suppress(OSError):
        _refused_marker().unlink(missing_ok=True)


@dataclass
class _KeychainRead:
    # One lock per identity lets unrelated keys load in parallel while readers
    # of the same key share the in-flight lookup and serialize with mutations.
    lock: threading.RLock = field(default_factory=threading.RLock)
    expires: float = 0.0
    blob: str | None = None
    items: frozenset[tuple[str, str]] | None = None   # the listing's entry only: what it shows
    key_revision: tuple[int, int, int] | None = None

    def invalidate(self) -> None:
        self.expires = 0.0
        self.blob = None
        self.items = None


# Stores are recreated by default_store, so instances must share reads, including
# missing items. Keep immutable blobs here so callers cannot mutate cached records.
_keychain_reads: dict[tuple[str, str], _KeychainRead] = {}
_keychain_lock = threading.RLock()
# One metadata-only listing of the keychain search list (`security dump-keychain` without
# -d: each item's attributes, never a secret) tells which items exist, so within
# listed_reads() a lookup of an item it doesn't show costs no `security` call. It is
# shared like the reads, for KEYCHAIN_READ_TTL, under this entry of _keychain_reads (no
# real service is empty). A listing that fails or isn't fully understood shows nothing:
# each lookup reads its item.
_LISTING = ("", "dump-keychain")
_DUMP_ATTR = re.compile(r'\s+"(svce|acct)"<blob>=(?:"(.*)"|0x([0-9A-Fa-f]*)(?:\s.*)?|(<NULL>))\s*$')


_listed_reads: contextvars.ContextVar[bool] = contextvars.ContextVar("keystore_listed_reads", default=False)


@contextlib.contextmanager
def listed_reads() -> Iterator[None]:
    """Within this block a keychain lookup first asks the shared listing which items exist:
    for a pass over many names, most never saved (a resume), each costs no `security` call."""
    token = _listed_reads.set(True)
    try:
        yield
    finally:
        _listed_reads.reset(token)


_prompts: contextvars.ContextVar[bool] = contextvars.ContextVar("keystore_prompts", default=True)


@contextlib.contextmanager
def no_prompts() -> Iterator[None]:
    """For background and periodic reads, which must never raise a prompt: within this block
    callers answer from what's on disk (prompts_allowed) instead of reading a stored model key
    or running model version discovery, which lists a CLI's models."""
    token = _prompts.set(False)
    try:
        yield
    finally:
        _prompts.reset(token)


def prompts_allowed() -> bool:
    return _prompts.get()


def _listing() -> _KeychainRead:
    with _keychain_lock:
        return _keychain_reads.setdefault(_LISTING, _KeychainRead())


def _parse_listing(out: str) -> frozenset[tuple[str, str]] | None:
    """(service, account) of every generic password a ``dump-keychain`` listing shows, or
    None unless every record in it was understood: then nothing may be concluded from it."""
    records: list[list[str]] = []
    for line in out.splitlines():
        if line.startswith("keychain: "):
            records.append([])
        elif records:
            records[-1].append(line)
        elif line.strip():
            return None
    items = set()
    for lines in records:
        kind = next((ln[len("class: "):].strip() for ln in lines if ln.startswith("class: ")), None)
        if kind is None:
            return None
        if kind != '"genp"':
            continue
        attrs: dict[str, str | None] = {}
        for ln in lines:
            if ln.lstrip().startswith(('"svce"', '"acct"')):
                m = _DUMP_ATTR.match(ln)
                if m is None:
                    return None
                name, quoted, hexed, _null = m.groups()
                try:
                    attrs[name] = (quoted if quoted is not None else
                                   bytes.fromhex(hexed).decode("utf-8", "replace") if hexed is not None else None)
                except ValueError:
                    return None
        if "svce" not in attrs or "acct" not in attrs:
            return None
        if attrs["svce"] is not None and attrs["acct"] is not None:
            items.add((attrs["svce"], attrs["acct"]))
    return frozenset(items) if records else None


_uncached_reads: contextvars.ContextVar[bool] = contextvars.ContextVar("keystore_uncached_reads", default=False)


@dataclass
class ReadTiming(spawn.ReadTiming):
    """Aggregate observations only: no credential names, records or values."""

    backend_reads: int = 0
    cached_reads: int = 0
    lock_seconds: float = 0.0


_read_timing: contextvars.ContextVar[ReadTiming | None] = contextvars.ContextVar("keystore_read_timing", default=None)


@contextlib.contextmanager
def measure_reads(timing: ReadTiming | None) -> Iterator[None]:
    """Observe this caller's loads without changing caching or read policy."""
    token = _read_timing.set(timing)
    try:
        yield
    finally:
        _read_timing.reset(token)


@contextlib.contextmanager
def uncached_reading() -> Iterator[None]:
    """Read current credentials while holding a cross-process mutation lock.

    Enter only after acquiring that lock: a cache populated before acquisition
    cannot tell whether another process replaced or deleted the credentials.
    Both the backend TTL and get_key's request memo are bypassed in this context.
    Successful backend reads still update the process cache, so subsequent
    polling sees the newly observed record without another keychain lookup.
    Nested contexts restore the caller's read policy when they exit.
    """
    token = _uncached_reads.set(True)
    try:
        yield
    finally:
        _uncached_reads.reset(token)


def reading_uncached() -> bool:
    """Whether this caller is inside :func:`uncached_reading` (holding a mutation lock)."""
    return _uncached_reads.get()


class CredentialError(Exception):
    """The store couldn't be used safely. Never contains a secret."""


class TooLong(CredentialError):
    """The record is longer than the store takes; nothing was written."""


class KeychainReadBlocked(CredentialError):
    """An unanswered or refused keychain dialog has blocked credential reads."""


@contextlib.contextmanager
def _writing(what: str) -> Iterator[None]:
    """A write to a store: however it fails, CredentialError says so (never the secret)."""
    try:
        yield
    except subprocess.TimeoutExpired:
        raise CredentialError(f"{what} write took too long") from None
    except OSError as e:
        raise CredentialError(f"{what} write failed ({e.strerror or type(e).__name__})") from None


def check_room(directory: Path) -> None:
    """CredentialError unless a file can be written in ``directory`` now (a full disk, a
    folder made read-only), found out with ROOM zero bytes that are removed again."""
    with _writing("credentials"):
        private_file.make_dir(directory)
        fd, tmp = private_file.create_temp(directory, ".room.")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(bytes(ROOM))
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            os.unlink(tmp)


def _encode(creds: dict) -> str:
    return base64.b64encode(json.dumps(creds, separators=(",", ":")).encode()).decode("ascii")


def _decode(blob: str) -> dict | None:
    blob = blob.strip()
    if not blob:
        return None
    if len(blob) > MAX_BLOB:
        raise CredentialError("stored credentials are too large")
    try:
        creds = json.loads(base64.b64decode(blob, validate=True))
    except ValueError as e:
        raise CredentialError("stored credentials are corrupt") from e
    if not isinstance(creds, dict):
        raise CredentialError("stored credentials are corrupt")
    return creds


class KeychainStore:
    """macOS login keychain via the ``security`` CLI.

    Reads (including missing items) are shared by service and account for
    KEYCHAIN_READ_TTL seconds. Brindle's model key changes also invalidate
    reads across processes through the key revision marker. Save/delete in
    this process invalidate immediately, even on failure, and a successful
    save is kept until the revision changes.
    Cached records are decoded afresh so callers can safely modify them.
    A read refused at a dialog, or never answered, stops later reads until the
    person acts (KEYCHAIN_DIALOG_EXITS): polling never repeats a dialog.
    Within listed_reads(), a lookup first consults one shared metadata-only listing
    of the search list (_LISTING): an item it doesn't show is missing without a
    ``security`` call.
    """
    name = "keychain"

    def __init__(self, service: str, account: str = ACCOUNT, label: str = "brindle") -> None:
        self.service, self.account, self.label = service, account, label
        with _keychain_lock:
            self._read = _keychain_reads.setdefault((service, account), _KeychainRead())

    def _run(self, args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
        if args[0] in ("find-generic-password", "dump-keychain"):     # a lookup: a brindle.spawn read
            # Run to an outcome: stopped when a client goes away, a dialog it was
            # waiting on would just come back at the next poll. A read cut short
            # isn't a refusal either, so nothing could be held back for it.
            timing = _read_timing.get()
            return spawn.read(["security", *args], timeout=STORE_LIMIT, to_its_end=True,
                              **({"timing": timing} if timing is not None else {}))
        return spawn.action(["security", *args], input=stdin, timeout=STORE_WRITE_LIMIT)

    def load(self) -> dict | None:
        # Serialize a miss with writes and other readers: an in-flight read must
        # not put an old value back after save/delete invalidates it.
        timing = _read_timing.get()
        began = time.monotonic() if timing is not None else None
        with self._read.lock:
            if began is not None:
                timing.lock_seconds += time.monotonic() - began
            if self.service == KEYS_SERVICE and self._read.key_revision != (revision := _key_revision()):
                self._read.invalidate()
                self._read.key_revision = revision
            if not _uncached_reads.get() and time.monotonic() < self._read.expires:
                if timing is not None:
                    timing.cached_reads += 1
                return _decode(self._read.blob) if self._read.blob is not None else None
            self._read.invalidate()
            if _refused_marker().exists():
                raise KeychainReadBlocked(f"An earlier keychain dialog blocked credential reads. {KEYCHAIN_UNBLOCK}")
            if _listed_reads.get() and not _uncached_reads.get():
                items, until = self._listed()
                if items is not None and (self.service, self.account) not in items:
                    if timing is not None:
                        timing.cached_reads += 1    # the listing doesn't show it
                    self._read.expires = until      # no longer than the listing holds
                    return None
            try:
                if timing is not None:
                    timing.backend_reads += 1
                r = self._run(["find-generic-password", "-a", self.account, "-s", self.service, "-w"])
            except subprocess.TimeoutExpired:    # a dialog nobody answered
                _note_refused()
                raise KeychainReadBlocked(f"The keychain read timed out. {KEYCHAIN_UNBLOCK}") from None
            if r.returncode == 44:   # errSecItemNotFound
                blob, value = None, None
            elif r.returncode != 0:
                if r.returncode in KEYCHAIN_DIALOG_EXITS:
                    _note_refused()
                raise CredentialError(f"keychain read failed (security exit {r.returncode})")
            else:
                blob = r.stdout
                value = _decode(blob)  # failed reads and corrupt records are never cached
            self._read.blob = blob
            self._read.expires = time.monotonic() + KEYCHAIN_READ_TTL
            return value

    def _listed(self) -> tuple[frozenset[tuple[str, str]] | None, float]:
        """The shared listing's items (None: not to be trusted) and when it expires.
        A listing refused at a dialog, or never answered, is held back like a read."""
        listing = _listing()
        with listing.lock:
            if listing.key_revision != (revision := _key_revision()):
                listing.invalidate()
                listing.key_revision = revision
            if time.monotonic() < listing.expires:
                return listing.items, listing.expires
            listing.invalidate()
            if (timing := _read_timing.get()) is not None:
                timing.backend_reads += 1
            try:
                r = self._run(["dump-keychain"])
            except subprocess.TimeoutExpired:
                _note_refused()
                raise CredentialError("keychain listing timed out") from None
            if r.returncode in KEYCHAIN_DIALOG_EXITS:
                _note_refused()
                raise CredentialError(f"keychain listing failed (security exit {r.returncode})")
            # `security` reports an item it couldn't print on stderr and still exits 0, so any
            # complaint means the listing may be partial. Never logged: it names other apps' items.
            complete = r.returncode == 0 and not (r.stderr or "").strip()
            listing.items = _parse_listing(r.stdout or "") if complete else None
            listing.expires = time.monotonic() + KEYCHAIN_READ_TTL
            return listing.items, listing.expires

    def save(self, creds: dict, *, publish_revision: bool = False) -> None:
        # The blob is base64 (no quotes, spaces or backslashes), so quoting is safe;
        # account, service and label are brindle's own fixed strings and variable names.
        line = (f'add-generic-password -U -a "{self.account}" -s "{self.service}" '
                f'-l "{self.label}" -w "{_encode(creds)}"\n')
        if len(line) > MAX_SECURITY_LINE:
            # `security` would run the part that fits, putting half a secret over the stored one.
            raise TooLong("the credentials are too long for the keychain")
        listing = _listing()
        with self._read.lock, listing.lock:
            # Invalidate even on failure: a command may have changed the store
            # before reporting an error. Never retain a possibly obsolete secret.
            # The listing's lock is held throughout, so no listing sees the store mid-write.
            self._read.invalidate()
            listing.invalidate()
            with _writing("keychain"):
                r = self._run(["-i"], stdin=line)
            if r.returncode != 0 or "error" in (r.stderr or "").lower():
                raise CredentialError(f"keychain write failed (security exit {r.returncode})")
            forget_refused()
            if publish_revision:
                _publish_key_revision()
                self._read.key_revision = _key_revision()
            # What was just written is what a read would find: keep it, so a refresh
            # (one read under its lock, one write) needs no further read here.
            self._read.blob = _encode(creds)
            self._read.expires = time.monotonic() + KEYCHAIN_READ_TTL

    def delete(self) -> bool:
        listing = _listing()
        with self._read.lock, listing.lock:
            self._read.invalidate()
            listing.invalidate()
            result = self._run(["delete-generic-password", "-a", self.account, "-s", self.service])
            return result.returncode in (0, 44)   # errSecItemNotFound is already absent


class SecretServiceStore:
    """The freedesktop Secret Service via ``secret-tool``."""
    name = "secret-service"

    def __init__(self, service: str, account: str = ACCOUNT, label: str = "brindle") -> None:
        self.attrs = ["service", service, "account", account]
        self.label = label

    def _run(self, args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess:
        if args[0] == "lookup":                    # a brindle.spawn read
            return spawn.read(["secret-tool", *args], timeout=STORE_LIMIT)
        return spawn.action(["secret-tool", *args], input=stdin, timeout=STORE_WRITE_LIMIT)

    def load(self) -> dict | None:
        r = self._run(["lookup", *self.attrs])
        if r.returncode != 0:
            if not r.stdout and not r.stderr:
                return None   # not found
            raise CredentialError(f"secret-tool lookup failed (exit {r.returncode})")
        return _decode(r.stdout)

    def save(self, creds: dict) -> None:
        with _writing("Secret Service"):
            r = self._run(["store", f"--label={self.label}", *self.attrs], stdin=_encode(creds))
        if r.returncode != 0:
            raise CredentialError(f"secret-tool store failed (exit {r.returncode})")

    def delete(self) -> bool:
        return self._run(["clear", *self.attrs]).returncode == 0


class FileStore:
    """A 0600 file in a 0700 directory (Windows: both with an ACL for this user alone);
    refuses anything looser. The file is ``<directory>/<basename>.json``."""
    name = "file"

    def __init__(self, directory: Path, basename: str = "credentials") -> None:
        self.dir = Path(directory)
        self.basename = basename
        self.path = self.dir / f"{basename}.json"

    @staticmethod
    def _check(st: os.stat_result, what: str, mode: int, target: Path | int) -> None:
        """Refuse ``target`` (a directory's path, or an open file's descriptor; ``st`` is
        its stat) when others may use it. On Windows its modes say nothing: its ACL does,
        and a directory that only inherited a wider one is tightened (private_file)."""
        if pidctl.WINDOWS:
            try:
                (private_file.check_file if isinstance(target, int) else private_file.check_dir)(target)
            except private_file.NotPrivate as e:
                raise CredentialError(f"refusing to use {what}: {e}") from None
            return
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise CredentialError(f"{what} is not owned by the current user")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise CredentialError(
                f"refusing to use {what}: permissions {oct(stat.S_IMODE(st.st_mode))} "
                f"are looser than {oct(mode)}")

    def _check_dir(self) -> None:
        st = os.lstat(self.dir)
        if not stat.S_ISDIR(st.st_mode):
            raise CredentialError("credentials directory is not a directory")
        self._check(st, "credentials directory", 0o700, self.dir)

    def load(self) -> dict | None:
        if not self.dir.exists():
            return None
        self._check_dir()
        try:
            fd = private_file.open_no_link(self.path, os.O_RDONLY)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise CredentialError("cannot open the credentials file") from e
        with os.fdopen(fd, "r", encoding="ascii", errors="replace") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise CredentialError("credentials file is not a regular file")
            self._check(st, "credentials file", 0o600, fh.fileno())
            return _decode(fh.read(MAX_BLOB + 1))

    def save(self, creds: dict) -> None:
        with _writing("credentials file"):
            self._save(creds)

    def _save(self, creds: dict) -> None:
        private_file.make_dir(self.dir)
        self._check_dir()
        # A name of this write's own (0600, made new): one per process would have two of the
        # daemon's threads writing, unlinking and renaming each other's file.
        fd, tmp = private_file.create_temp(self.dir, f".{self.basename}.")
        try:
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(_encode(creds))
                fh.flush()
                os.fsync(fh.fileno())
            private_file.replace(tmp, self.path)   # Windows: also while a load has it open
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise

    def delete(self) -> bool:
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        return True


def backend_name() -> str:
    """Which backend to use: ``keychain``, ``secret-service`` or ``file``."""
    forced = os.environ.get(FORCE_ENV, "").strip().lower()
    if forced in ("keychain", "secret-service", "file"):
        return forced
    if forced:
        raise CredentialError(f"unknown {FORCE_ENV} {forced!r}")
    if sys.platform == "darwin" and shutil.which("security"):
        return "keychain"
    if sys.platform.startswith("linux") and shutil.which("secret-tool"):
        return "secret-service"
    return "file"


def default_store(service: str, account: str = ACCOUNT, *, label: str = "brindle",
                  directory: Path | None = None, basename: str | None = None):
    """The store for ``account`` under ``service``. The file backend keeps it
    in ``directory`` (default ``$BRINDLE_HOME/<service>``) as ``<basename>.json``
    (default ``account``)."""
    backend = backend_name()
    if backend == "keychain":
        return KeychainStore(service, account, label)
    if backend == "secret-service":
        return SecretServiceStore(service, account, label)
    if directory is None:
        from brindle.config import brindle_home

        directory = brindle_home() / service
    return FileStore(directory, basename or account)


# -- model API keys (`brindle keys`) -------------------------------------------------------------

KEYS_SERVICE = "brindle-keys"
# A Claude subscription session token: Anthropic's terms forbid third parties
# storing it, so brindle never does.
REFUSED = ("CLAUDE_CODE_OAUTH_TOKEN",)


class KeyNameError(CredentialError):
    """A key name brindle won't store."""


def _key_store(name: str):
    # Local invariant: the name becomes a file name and a quoted keychain argument.
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise KeyNameError("not a valid variable name")
    return default_store(KEYS_SERVICE, name, label="brindle key")


def _provider_names() -> set[str]:
    """Every variable a provider reads (no profile file is read)."""
    from brindle import providers, secrets
    from brindle.native.catalog import KEY_PROVIDERS

    names = {name for provider in KEY_PROVIDERS.values() for name in provider.key_envs}
    for group in (*secrets._CREDENTIALS.values(), *providers._ENV_AUTH.values()):
        names.update(group)
    return names


def _profile_key_names(repo_root: str | None) -> set[str]:
    from brindle import profiles

    try:
        return {p.api_key_env for p in profiles.list_profiles(repo_root) if p.api_key_env}
    except Exception:  # noqa: BLE001 - a broken profile file must not hide the built-in names
        return set()


def _storable(names: set[str]) -> list[str]:
    from brindle import secrets

    return sorted(n for n in names if n not in REFUSED and not secrets.is_job_secret(n))


def known_names(repo_root: str | None = None) -> list[str]:
    """Every variable a provider reads or a profile's ``api_key_env`` names,
    less what brindle never stores (REFUSED, secrets.SECRET_ENV and GH_*)."""
    return _storable(_provider_names() | _profile_key_names(repo_root))


def known_among(wanted, named=(), repo_root: str | None = None, listed=None) -> list[str]:
    """``known_names(repo_root)`` narrowed to ``wanted`` (a session's
    credentials, provider_credentials), in its order. ``named``: the
    ``api_key_env`` its own profiles name, whatever they are called (a cloud
    selector such as AWS_PROFILE included). The profile library (every
    profile file, and the org's, which known_names reads: 0.25 s a session,
    1.6 s cold) is read only when one of those is no provider's key, through
    ``listed`` when given (a recovery's one shared read). Only those named
    keys can come from the library: another profile's key that happens to be
    one of the session's cloud identity settings stays out, so its stored
    value never replaces the session's own."""
    wanted = set(wanted)
    names = wanted & _provider_names()
    own = (set(named) & wanted) - names
    if own:
        names |= own & (listed() if listed is not None else _profile_key_names(repo_root))
    return _storable(names)


def check_name(name: str, repo_root: str | None = None) -> None:
    from brindle import secrets

    if name in REFUSED:
        raise KeyNameError(f"{name} is a Claude subscription session token; brindle does not store it "
                        "(sign in with `claude` instead, or use an API key)")
    if secrets.is_job_secret(name):
        raise KeyNameError(f"{name} is one of brindle's own secrets and is never stored as a model key")
    if name not in known_names(repo_root):
        raise KeyNameError(f"{name} is not a variable any provider or profile reads")


_key_lock = threading.RLock()


def key_revision_path() -> Path:
    """The empty marker shared by credential readers and provider readiness."""
    from brindle.config import brindle_home

    return brindle_home() / "keys-revision"


def _key_revision() -> tuple[int, int, int] | None:
    try:
        revision = key_revision_path().stat()
    except OSError:
        return None
    return revision.st_ino, revision.st_mtime_ns, revision.st_ctime_ns


def _publish_key_revision() -> None:
    # The key was already changed. Failure to notify readers must not report
    # that the backend write itself failed.
    with contextlib.suppress(OSError):
        marker = key_revision_path()
        fd, tmp = tempfile.mkstemp(dir=marker.parent, prefix=".keys-revision.")
        try:
            os.close(fd)
            os.replace(tmp, marker)
        finally:
            Path(tmp).unlink(missing_ok=True)


@contextlib.contextmanager
def _locked():
    """Serializes every change to a stored key across daemon threads and, through
    a lock file, across the CLI and hook processes.
    Reads under this lock bypass caches to observe changes from other processes."""
    with _key_lock:
        from brindle.config import brindle_home

        fd = None
        home = brindle_home()
        try:
            private_file.make_dir(home)
            fd = os.open(home / "keys.lock", os.O_RDWR | os.O_CREAT, 0o600)
            filelock.acquire(fd)
        except OSError as e:
            # Without it another process could delete the key mid-update and have it recreated.
            if fd is not None:
                os.close(fd)
            raise CredentialError(f"couldn't lock the key store ({type(e).__name__})") from None
        try:
            with uncached_reading():
                yield
        finally:
            os.close(fd)     # closing drops the lock


def set_key(name: str, value: str, repo_root: str | None = None, status: str | None = None) -> None:
    """Keep ``value``; with ``status``, its check result is saved in the same write."""
    check_name(name, repo_root)
    value = value.strip()
    if not value:
        raise KeyNameError("empty key")
    now = time.time()
    rec = {"value": value, "updated_at": now}
    if status:
        rec.update(status=status, checked_at=now)
    with _locked():
        store = _key_store(name)
        if isinstance(store, KeychainStore):
            store.save(rec, publish_revision=True)
        else:
            store.save(rec)
            _publish_key_revision()
    from brindle import provider_health

    provider_health.forget_refused_credentials()     # several providers can read one key


_reads: contextvars.ContextVar[dict[str, str | None] | None] = contextvars.ContextVar("keystore_reads", default=None)


@contextlib.contextmanager
def reading():
    """Within this block each stored key is read from the store once (on
    macOS the process cache also shares reads across blocks): for a read-only
    pass that checks many candidates, each asking for the same keys."""
    token = _reads.set({})
    try:
        yield
    finally:
        _reads.reset(token)


def get_key(name: str) -> str | None:
    memo = None if _uncached_reads.get() else _reads.get()
    if memo is not None and name in memo:
        return memo[name]
    rec = _key_store(name).load()
    value = rec.get("value") if rec else None
    value = value if isinstance(value, str) and value else None
    if memo is not None:
        memo[name] = value
    return value


def get_key_info(name: str) -> tuple[str | None, float]:
    store = _key_store(name)
    if (timing := _read_timing.get()) is not None and not isinstance(store, KeychainStore):
        timing.backend_reads += 1
    rec = store.load()
    if not rec:
        return None, 0.0
    val = rec.get("value")
    ts = rec.get("updated_at", 0.0)
    return (val if isinstance(val, str) and val else None), float(ts or 0.0)



def get_record(name: str) -> dict:
    """The stored key's record: ``value`` plus ``status``/``checked_at`` once it has been checked."""
    return _key_store(name).load() or {}


def set_check(name: str, status: str, value: str) -> bool:
    """Remember how the check of ``value`` came out (verified, rejected or unchecked) and
    when. Only if ``value`` is still the stored key: a key replaced or removed while the
    check ran keeps its own result (and a removed one stays removed). True when saved."""
    store = _key_store(name)
    with _locked():
        rec = store.load()
        if not rec or rec.get("value") != value:
            return False
        store.save({**rec, "status": status, "checked_at": time.time()})
        return True


def provider_of(name: str) -> str | None:
    """The provider whose credentials include ``name``, if any."""
    from brindle import providers, secrets

    for table in (providers._ENV_AUTH, secrets._CREDENTIALS):
        for provider, names in table.items():
            if name in names:
                return provider
    return None


def provider_key_names(provider: str) -> list[str]:
    """Names of the provider's credentials that could be a stored key."""
    from brindle import providers, secrets

    names = {*providers._ENV_AUTH.get(provider, ()), *secrets._CREDENTIALS.get(provider, ())}
    return sorted(n for n in names if n not in REFUSED and not secrets.is_job_secret(n))


def unset_key(name: str) -> None:
    with _locked():
        if _key_store(name).delete():
            _publish_key_revision()


def list_keys(repo_root: str | None = None) -> dict[str, str]:
    """Stored key names with their last four characters only."""
    out: dict[str, str] = {}
    for name in known_names(repo_root):
        try:
            value = get_key(name)
        except CredentialError:
            continue
        if value:
            out[name] = value[-4:]
    return out


def pane_keys(names, present=()) -> dict[str, str]:
    """The stored keys among ``names`` (an agent's own credential names) that
    aren't in ``present``: stored keys reach new panes. Never raises: a broken
    store just means no stored keys. Most of ``names`` were never saved: one
    shared listing answers those (listed_reads), not a `security` call each,
    which held every launch up by a second or more."""
    out: dict[str, str] = {}
    with listed_reads():
        for name in sorted(names):
            if name in REFUSED or name in present or os.environ.get(name):
                continue
            try:
                value = get_key(name)
            except CredentialError:
                continue
            if value:
                out[name] = value
    return out
