"""Where brindle Pro keeps its credentials (entitlement + refresh token).

The backends (macOS keychain, Linux Secret Service, a 0600 file) live in
:mod:`brindle.keystore`; this keeps Pro's service name (``brindle-pro``) and
its file location, ``$BRINDLE_HOME/pro/credentials.json``.
``BRINDLE_PRO_CREDENTIAL_STORE=keychain|secret-service|file`` forces one.
A sign-in too long for the keychain has its entitlement in a file beside it
(:class:`KeychainStore`).
Secrets are never logged.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import subprocess  # noqa: F401 - tests patch credentials.subprocess.run (the same module keystore uses)
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Lock

from brindle import keystore, pidctl
from brindle.keystore import ACCOUNT, MAX_BLOB, CredentialError, TooLong, _decode, _encode  # noqa: F401

log = logging.getLogger(__name__)

SERVICE = "brindle-pro"
LABEL = "brindle Pro"


ENTITLEMENT_FILE = "entitlement_file"   # in a keychain record: the SHA-256 of the entitlement kept in a file
_read_again = 0.0       # when the cached record expires that was read again for its lost file (KeychainStore.load)


class KeychainStore(keystore.KeychainStore):
    """The login keychain, which takes about 3000 bytes of record: an organization's long
    policy makes the entitlement alone longer. The entitlement of such a sign-in is kept in
    a private file, ``entitlement-<its SHA-256>.jwt``, which the record names. As the keychain
    has one sign-in per OS user, whatever ``$BRINDLE_HOME`` a process runs with, the file is in
    the user's own ``~/.brindle/pro``, beside the refresh lock. It is no secret of its own: it
    is signed, authorizes no request, and license._disk_cache_write keeps a copy on disk too.
    Callers only see whole records; one whose file is gone or altered has no entitlement, which
    a refresh fetches again. When the file can't be written, a save is refused (TooLong), as
    auth._save handles."""

    def __init__(self, service: str = SERVICE, account: str = ACCOUNT) -> None:
        super().__init__(service, account, LABEL)

    def load(self) -> dict | None:
        global _read_again
        creds = super().load()
        named, creds = _names_file(creds), _whole(creds)
        if named and "entitlement" not in creds and not keystore.reading_uncached() \
                and _read_again != self._read.expires:
            # Another process may have saved since this record was read or cached, and removed its file.
            # If it is simply lost, once is enough for as long as the record is cached.
            with contextlib.suppress(CredentialError), keystore.uncached_reading():
                creds = _whole(super().load())
            if "entitlement" not in (creds or {}):
                _read_again = self._read.expires
        return creds

    def save(self, creds: dict, *, publish_revision: bool = False) -> None:
        if self.account != ACCOUNT:         # the other accounts hold no sign-in
            return super().save(creds, publish_revision=publish_revision)
        record, digest = {k: v for k, v in creds.items() if k != ENTITLEMENT_FILE}, None
        try:
            super().save(record, publish_revision=publish_revision)
        except TooLong:
            # The file first: until the keychain has the new record, the old one and its file stay.
            token = record.pop("entitlement", None)
            if token is None or (digest := _write_entitlement(token)) is None:
                raise
            super().save({**record, ENTITLEMENT_FILE: digest}, publish_revision=publish_revision)
        _remove_entitlements(but=digest)

    def delete(self) -> bool:
        gone = super().delete()
        if gone and self.account == ACCOUNT:    # a record that is still there keeps its file
            _remove_entitlements()
        return gone


def _names_file(creds: dict | None) -> bool:
    return creds is not None and ENTITLEMENT_FILE in creds and "entitlement" not in creds


def _whole(creds: dict | None) -> dict | None:
    """The record with the entitlement of the file it names, if that is intact, and without
    the name. One with an entitlement of its own keeps that."""
    if creds is None:
        return None
    named, digest = _names_file(creds), creds.pop(ENTITLEMENT_FILE, None)
    if named:
        from brindle.pro._files import read_private

        try:
            data = read_private(_entitlement_path(digest), MAX_BLOB)
        except (CredentialError, OSError, ValueError):
            data = None
        if data is not None and hashlib.sha256(data).hexdigest() == digest:
            creds["entitlement"] = data.decode("ascii")
    return creds


def _entitlement_path(digest: str) -> Path:
    from brindle.pro import auth

    return auth._user_home() / ".brindle" / "pro" / f"entitlement-{digest}.jwt"


def _write_entitlement(token: str) -> str | None:
    """Keep ``token`` in its file: its digest, or None when that can't be written."""
    from brindle import private_file
    from brindle.pro._files import write_private

    data = token.encode("ascii")
    digest = hashlib.sha256(data).hexdigest()
    try:
        path = _entitlement_path(digest)
        private_file.make_dir(path.parent)
        write_private(path, data)
    except (CredentialError, OSError) as e:
        log.warning("couldn't write the brindle Pro entitlement file (%s)", e)
        return None
    return digest


def _remove_entitlements(but: str | None = None) -> None:
    """Remove every entitlement file, or every one ``but`` that digest's, and what a process
    that ended while it wrote one left (_files.write_private's ``.<name>.<pid>.tmp``)."""
    try:
        keep = _entitlement_path(but or "")
        for path in keep.parent.glob("entitlement-*.jwt"):
            if path != keep:
                path.unlink(missing_ok=True)
        for path in keep.parent.glob(".entitlement-*.jwt.*.tmp"):
            pid = path.name.split(".")[-2]
            if pid.isdecimal() and not pidctl.exists(int(pid)):
                path.unlink(missing_ok=True)
    except (OSError, OverflowError) as e:       # OverflowError: no pid is that long; the next save tries again
        log.warning("couldn't remove an old brindle Pro entitlement file (%s)", e)


class SecretServiceStore(keystore.SecretServiceStore):
    def __init__(self, service: str = SERVICE, account: str = ACCOUNT) -> None:
        super().__init__(service, account, LABEL)


def file_store_dir() -> Path:
    """The directory the file backend keeps Pro's credentials in: ``$BRINDLE_HOME/pro``."""
    from brindle.config import brindle_home

    return brindle_home() / "pro"


class FileStore(keystore.FileStore):
    def __init__(self, directory: Path | None = None, account: str = ACCOUNT) -> None:
        super().__init__(directory if directory is not None else file_store_dir(),
                         "credentials" if account == ACCOUNT else account)


LEARNING_SECRET = "learning-secret"


def default_store(account: str = ACCOUNT):
    """The credential store for ``account`` (``default``: login credentials;
    ``learning-secret``: the per-install HMAC key for hosted learning, kept
    apart so logging out doesn't reset it)."""
    backend = keystore.backend_name()
    if backend == "keychain":
        return KeychainStore(account=account)
    if backend == "secret-service":
        return SecretServiceStore(account=account)
    return FileStore(account=account)


class _RequestCredentials:
    def __init__(self):
        self.lock = Lock()
        self.default = None
        self.pinned = None
        self.signin = None
        self.records = {}


_request: ContextVar[_RequestCredentials | None] = ContextVar("request_credentials", default=None)


@contextmanager
def reading():
    """Share the Library sign-in across layers and worker threads of one request."""
    token = _request.set(_RequestCredentials())
    try:
        yield
    finally:
        _request.reset(token)


def request_store(*, pin: bool = False):
    """Return the request's store, optionally bound to the daemon's held sign-in."""
    request = _request.get()
    if request is None:
        return None
    with request.lock:
        if request.default is None:
            request.default = default_store()
        if not pin:
            return request.default
        if request.pinned is None:
            from brindle.pro import auth

            signin = auth.signin_generation_or_none()
            pinned = auth.warm_pin(request.default)
            if pinned is not None and signin != auth.signin_generation_or_none():
                raise auth.AuthError("the brindle Pro sign-in changed during this request; try again",
                                     code="record_changed")
            request.signin = signin
            request.pinned = pinned[0] if pinned is not None else request.default
        return request.pinned


def request_signin_generation() -> str | None:
    """The generation pinned for this request, or the live one outside a request."""
    from brindle.pro import auth

    request = _request.get()
    if request is not None and request.pinned is not None:
        return request.signin
    return auth.signin_generation_or_none()


def check_request_signin(store) -> None:
    """A live read or refresh of a cold pinned store must still be for the same sign-in."""
    request = _request.get()
    if request is not None and store is not None and request.pinned is store and request.default is store:
        from brindle.pro import auth

        signin = auth.signin_generation_or_none()
        if request.signin is None or signin is None:
            raise auth.AuthError("couldn't read the brindle Pro sign-in marker", code="record_changed")
        if request.signin != signin:
            raise auth.AuthError("the brindle Pro sign-in changed during this request; try again",
                                 code="record_changed")


def _load_request_record(store):
    check_request_signin(store)
    record = store.load()
    check_request_signin(store)
    return record


def request_load(store):
    """Read the request's record. Refresh and mutations use the live store directly."""
    request = _request.get()
    if request is None:
        return store.load()
    if keystore.reading_uncached():
        return _load_request_record(store)
    with request.lock:
        # Preserve identity even for a store with custom equality or no hash.
        key = id(store)
        if key not in request.records:
            request.records[key] = store, _load_request_record(store)
        return request.records[key][1]


def forget_request_records() -> None:
    request = _request.get()
    if request is not None:
        with request.lock:
            request.records.clear()
