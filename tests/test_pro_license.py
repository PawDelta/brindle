"""Offline entitlement verification, the pinned keys, the credential stores,
and the current entitlement (refresh, offline grace, failing closed)."""
import base64
import gc
import hashlib
import json
import os
import sys
import time
import weakref

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from brindle import keystore, private_file, spawn
from brindle.pro import auth, credentials, keys, license
from brindle.pro.license import LicenseError
from pro_fixtures import (  # noqa: F401 - fixtures
    BASE, ISS, TEST_KID, b64, backend, claims, pro_env, sign, signing_key, token,
)

DAY = 86400


def verify(token, **kw):
    kw.setdefault("issuer", ISS)
    return license.verify(token, **kw)


# -- verification ------------------------------------------------------------------------


@pytest.mark.variant("bypass: a signed access token cannot be used as a license")
def test_token_use_must_be_entitlement(token):
    with pytest.raises(LicenseError, match="not an entitlement"):
        verify(token(token_use="access"))


@pytest.mark.parametrize("mangle", [
    pytest.param(lambda t: t[:-4] + ("AAAA" if not t.endswith("AAAA") else "BBBB"),
                 marks=pytest.mark.variant("tampering: reject a modified signature")),
    pytest.param(lambda t: ".".join([t.split(".")[0], b64(json.dumps(claims(plan="enterprise")).encode()),
                                   t.split(".")[2]]),
                 marks=pytest.mark.variant("tampering: reject a plan escalation in the signed payload")),
    pytest.param(lambda t: t.rsplit(".", 1)[0],
                 marks=pytest.mark.variant("security: reject a token with its signature segment removed")),
    lambda t: "a" * (license.MAX_TOKEN_BYTES + 1),
])
def test_tampered_or_malformed_tokens_are_rejected(token, mangle):
    with pytest.raises(LicenseError):
        verify(mangle(token()))


@pytest.mark.parametrize("alg", [
    "none",
    pytest.param("", marks=pytest.mark.variant("bypass: an empty algorithm must not bypass signature verification")),
])
def test_wrong_alg_is_rejected(signing_key, alg):
    with pytest.raises(LicenseError, match="algorithm"):
        verify(sign(signing_key, claims(), {"alg": alg}))


@pytest.mark.parametrize("kid, error", [
    pytest.param("rogue", "unknown key",
                 marks=pytest.mark.variant("security: a token cannot introduce its own unpinned signing key")),
    pytest.param(TEST_KID, "signature",
                 marks=pytest.mark.variant("security: a trusted key ID cannot authorize a signature from another key")),
])
def test_unknown_kid_is_rejected(signing_key, kid, error):
    other = Ed25519PrivateKey.generate()
    with pytest.raises(LicenseError, match=error):
        verify(sign(other, claims(kid=kid), {"kid": kid}))


def test_kid_header_and_claim_must_match(signing_key):
    with pytest.raises(LicenseError, match="kid"):
        verify(sign(signing_key, claims(kid="something-else"), {"kid": TEST_KID}))


def test_crit_header_is_rejected(signing_key):
    with pytest.raises(LicenseError, match="critical"):
        verify(sign(signing_key, claims(), {"crit": ["exp"]}))


@pytest.mark.parametrize("claim", ["jti", "token_use"])
def test_missing_claims_are_rejected(token, claim):
    with pytest.raises(LicenseError, match="missing"):
        verify(token(**{claim: ...}))


@pytest.mark.parametrize("over", [{"status": 3}, {"policy_role": ""}])
def test_malformed_claims_are_rejected(token, over):
    with pytest.raises(LicenseError):
        verify(token(**over))


def test_future_iat_is_rejected(token):
    now = time.time()
    with pytest.raises(LicenseError, match="not valid yet"):
        verify(token(iat=int(now + 3600), exp=int(now + 7200)))


# -- the test-only key hook ------------------------------------------------------------------


def test_test_hook_cannot_shadow_a_pinned_kid(monkeypatch):
    monkeypatch.setitem(keys.PINNED_KEYS, "prod", "00" * 32)
    with pytest.raises(RuntimeError):
        with license._test_signing_key("prod", Ed25519PrivateKey.generate().public_key()):
            pass


def test_pinned_keys_are_trusted(monkeypatch):
    from cryptography.hazmat.primitives import serialization

    key = Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setitem(license.PINNED_KEYS, "pinned-1", raw.hex())
    assert verify(sign(key, claims(kid="pinned-1"))).kid == "pinned-1"


def _thumbprint(raw_hex: str) -> str:
    x = base64.urlsafe_b64encode(bytes.fromhex(raw_hex)).rstrip(b"=").decode()
    jwk = json.dumps({"crv": "Ed25519", "kty": "OKP", "x": x}, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(hashlib.sha256(jwk.encode()).digest()).rstrip(b"=").decode()


@pytest.mark.variant("integrity: a mispinned kid rejects every real token")
def test_every_pinned_kid_is_its_keys_thumbprint():
    """As the backend derives it (RFC 7638), or every token it signs is rejected."""
    assert keys.PINNED_KEYS, "no production key pinned"
    for kid, raw in keys.PINNED_KEYS.items():
        assert len(bytes.fromhex(raw)) == 32
        assert _thumbprint(raw) == kid


# -- the credential stores ---------------------------------------------------------------------


def test_pro_stores_use_their_own_service(monkeypatch):
    assert credentials.KeychainStore().service == "brindle-pro"
    assert credentials.SecretServiceStore().attrs[:2] == ["service", "brindle-pro"]
    assert issubclass(credentials.FileStore, keystore.FileStore)
    monkeypatch.setenv("BRINDLE_PRO_CREDENTIAL_STORE", "keychain")
    assert isinstance(credentials.default_store(), credentials.KeychainStore)
    monkeypatch.setenv("BRINDLE_PRO_CREDENTIAL_STORE", "bogus")
    with pytest.raises(credentials.CredentialError):
        credentials.default_store()


def test_file_store_refuses_a_symlink(tmp_path):
    store = credentials.FileStore(tmp_path / "pro")
    store.save({"access_token": "a"})
    target = tmp_path / "elsewhere"
    os.replace(store.path, target)
    os.symlink(target, store.path)
    with pytest.raises(credentials.CredentialError):
        store.load()


def test_file_store_rejects_corrupt_contents(tmp_path):
    store = credentials.FileStore(tmp_path / "pro")
    store.save({})
    fd = os.open(store.path, os.O_WRONLY | os.O_TRUNC)
    os.write(fd, b"not base64 !!")
    os.close(fd)
    with pytest.raises(credentials.CredentialError, match="corrupt"):
        store.load()


# -- features() / require() and the current entitlement ---------------------------------------------


def logged_in(backend, entitlement, *, access_valid=True):
    """Stored credentials as if logged in through ``backend``."""
    t = backend.issue()
    store = credentials.default_store()
    store.save({"access_token": t["access_token"], "refresh_token": t["refresh_token"],
                "access_expires_at": time.time() + (900 if access_valid else -1),
                "entitlement": entitlement, "base_url": BASE})
    return store


ICACLS_LIMIT = 30.0


def assert_private(path):
    """0600; on Windows, where modes say nothing, an ACL that names this user alone."""
    if sys.platform == "win32":
        fd = os.open(path, os.O_RDONLY)
        try:
            private_file.check_file(fd)
        finally:
            os.close(fd)
    else:
        assert oct(path.stat().st_mode & 0o777) == "0o600"


def make_readable_by_others(path):
    """0644; on Windows, Everyone may read it."""
    if sys.platform == "win32":
        done = spawn.action(["icacls", str(path), "/grant", "*S-1-1-0:R"], timeout=ICACLS_LIMIT)
        assert done.returncode == 0, done.stdout + done.stderr
    else:
        os.chmod(path, 0o644)


def client(transport):
    return auth.Client(BASE, transport)


def test_features_fail_closed_without_credentials():
    assert license.features() == frozenset()
    assert not license.has("learning")
    with pytest.raises(LicenseError, match="not logged in"):
        license.require("learning")


@pytest.mark.variant("regression: the memo kept the raised error itself, on the same lines a copy runs, so "
                     "coverage can't tell; only a caller's local outliving the call with the collector off can")
def test_a_requests_cached_license_error_holds_no_callers_frame():
    """license.reading() reuses a failed entitlement read for the rest of the request. What it
    keeps must not hold the frames the error went through: they hold each caller's locals (in the
    daemon, the routing read's ThreadPoolExecutor and its locks, a kernel Semaphore each on
    Windows) until the cyclic collector next runs."""
    class Local:
        pass

    def caller():
        held = Local()
        assert not license.has("learning")
        return weakref.ref(held)

    gc.disable()
    try:
        with license.reading():
            refs = [caller(), caller()]     # the read that fails, then the one that reuses it
        assert [ref() for ref in refs] == [None, None]
    finally:
        gc.enable()


def test_license_cached(backend, token, monkeypatch):
    """A second process reuses the entitlement without a keystore read, until
    brindle's own commands clear it. A read in flight across a logout can't
    put the old login back."""
    assert license.features() == frozenset()
    assert not os.path.exists(os.environ["BRINDLE_HOME"])   # a lookup doesn't create the home
    os.mkdir(os.environ["BRINDLE_HOME"])
    assert license.features() == frozenset()
    assert os.path.exists(license._disk_cache_path())   # an existing home caches, creating pro/
    license.clear_cache()   # as login does
    store = logged_in(backend, token())
    first = license.current()
    license._cache = None   # as in a new process
    monkeypatch.setattr(credentials, "default_store", lambda: pytest.fail("keystore read"))
    assert license.current() == first
    assert_private(license._disk_cache_path())
    license.clear_cache()
    with pytest.raises(pytest.fail.Exception):
        license.current()

    class LogoutDuringRead:   # reads the old login, then the user logs out before it's cached
        def load(self):
            old = store.load()
            auth.logout(None, store)
            return old

    monkeypatch.setattr(credentials, "default_store", LogoutDuringRead)
    with pytest.raises(LicenseError, match="not logged in"):
        license.current()
    monkeypatch.setattr(credentials, "default_store", lambda: store)
    with pytest.raises(LicenseError, match="not logged in"):
        license.current()

    # The same across a read of the disk cache.
    store = logged_in(backend, token())
    license.clear_cache()   # as login does
    license.current()
    license._cache = None
    read = license._disk_cache_read

    def read_then_logout(*a):
        hit = read(*a)
        auth.logout(None, store)
        return hit

    monkeypatch.setattr(license, "_disk_cache_read", read_then_logout)
    for _ in range(2):
        with pytest.raises(LicenseError, match="not logged in"):
            license.current()


def test_license_cache_a_process_could_not_remove_is_not_read_past_its_generation(backend, token, monkeypatch):
    """Windows refuses to remove a file someone else has open: a login's invalidation then
    bumps the generation but leaves the old cache file, which no other process may answer from."""
    os.mkdir(os.environ["BRINDLE_HOME"])
    logged_in(backend, token(sub="user_1"))
    license.clear_cache()
    license.current()                                   # cached on disk for user_1
    unlink = os.unlink

    def held_open(path, **kw):
        if os.path.basename(path) == license.DISK_CACHE_FILE:
            raise PermissionError(13, "The process cannot access the file", os.fspath(path))
        unlink(path, **kw)

    monkeypatch.setattr(os, "unlink", held_open)
    logged_in(backend, token(sub="user_2"))
    license.clear_cache()                               # another process's login: the file stays
    assert os.path.exists(license._disk_cache_path())
    monkeypatch.setattr(license, "_cache", None)        # this process: nothing of its own cached,
    monkeypatch.setattr(license, "_disk_cache_distrusted", None, raising=False)   # nor a failed clear
    assert license.current().sub == "user_2"


@pytest.mark.parametrize("unreadable_too", [
    pytest.param(False, marks=pytest.mark.variant(
        "the generation can't be bumped: the cache file must still go, for every process; "
        "the same lines as a clear that works, in an order only a failed write shows")),
    pytest.param(True, marks=pytest.mark.variant(
        "nothing of the cache can be touched or read at that moment: this process may not answer "
        "from it once it is released, since it never moved past it")),
])
def test_license_cache_whose_generation_cannot_be_bumped_is_not_answered_from(backend, token, monkeypatch,
                                                                              unreadable_too):
    from brindle.pro import _files

    os.mkdir(os.environ["BRINDLE_HOME"])
    logged_in(backend, token(sub="user_1"))
    license.clear_cache()
    license.current()                                   # cached on disk for user_1
    write, unlink, generation = _files.write_private, os.unlink, license._disk_cache_generation

    def held_open(path, *a, **kw):
        raise PermissionError(13, "The process cannot access the file", os.fspath(path))

    monkeypatch.setattr(_files, "write_private", held_open)
    if unreadable_too:
        monkeypatch.setattr(os, "unlink", held_open)
        monkeypatch.setattr(license, "_disk_cache_generation", lambda d=None: None)
    logged_in(backend, token(sub="user_2"))
    license.clear_cache()
    monkeypatch.setattr(_files, "write_private", write)     # the holder lets go
    monkeypatch.setattr(os, "unlink", unlink)
    monkeypatch.setattr(license, "_disk_cache_generation", generation)
    monkeypatch.setattr(license, "_cache", None)
    if not unreadable_too:
        monkeypatch.setattr(license, "_disk_cache_distrusted", None)    # another process: no failed clear of its own
    assert license.current().sub == "user_2"


def test_features_fail_closed_on_a_loose_credentials_file(backend, token):
    store = logged_in(backend, token())
    make_readable_by_others(store.path)
    assert license.features() == frozenset()


@pytest.mark.variant("security: a forged cached entitlement cannot grant features when the backend is unavailable")
def test_features_fail_closed_on_a_forged_token(backend, token, monkeypatch):
    logged_in(backend, token()[:-6] + "AAAAAA")
    monkeypatch.setattr(auth, "UrllibTransport", lambda: backend)
    backend.routes["GET /entitlement"] = [(503, {"error": "unavailable"})]
    assert license.features() == frozenset()
    with pytest.raises(LicenseError):
        license.current(refresh=False)


def test_features_fail_closed_on_a_stolen_entitlement_from_another_issuer(backend, signing_key, monkeypatch):
    monkeypatch.setattr(auth, "UrllibTransport", lambda: backend)
    logged_in(backend, sign(signing_key, claims(iss="https://evil.test")))
    backend.routes["GET /entitlement"] = [auth.TransportError("down")]
    assert license.features() == frozenset()


def test_revoked_session_fails_closed_and_forgets_credentials(backend, token):
    now = time.time()
    store = logged_in(backend, token(iat=int(now - 2 * DAY), exp=int(now - DAY)), access_valid=False)
    backend.revoked = True
    with pytest.raises(LicenseError, match="brindle account login"):
        license.current(store=store, client=client(backend))
    assert store.load() is None


@pytest.mark.variant("paid vs free is one conditional expression; coverage cannot tell its sides apart")
@pytest.mark.parametrize("plan,says", [("pro", "brindle account login"),
                                       ("free", "no active brindle Pro subscription")])
def test_expired_past_grace_offline_asks_only_subscribers_to_log_in(backend, token, plan, says):
    now = time.time()
    store = logged_in(backend, token(plan=plan, iat=int(now - 30 * DAY), exp=int(now - 29 * DAY)),
                      access_valid=False)
    backend.routes["POST /token/refresh"] = [auth.TransportError("down")]
    with pytest.raises(LicenseError, match=says):
        license.current(store=store, client=client(backend))


def test_a_cancelled_subscription_is_announced_once(backend, token):
    now = time.time()
    store = logged_in(backend, token(iat=int(now - 2 * DAY), exp=int(now - DAY)), access_valid=False)
    backend.plan = "free"
    assert license.current(store=store, client=client(backend)).plan == "free"
    assert license.ended_notice(store) == license.ENDED_NOTICE
    license.ended_notice_told(store)
    assert license.ended_notice(store) is None


# -- development keys (JWKS from a localhost backend) ------------------------------------------


@pytest.mark.variant("bypass: dev mode and a localhost issuer cannot add trusted signing keys")
def test_no_environment_makes_an_unpinned_key_trusted(monkeypatch):
    # Dev mode and a localhost issuer once let the client trust keys a local
    # server served; nothing outside keys.py may add a trusted key.
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("BRINDLE_PRO_DEV", "1")
    local = "http://localhost:8000/api/brindle/v1"
    with pytest.raises(LicenseError, match="unknown key"):
        license.verify(sign(key, claims(kid="unpinned", iss=local)), issuer=local)


def test_errors_never_contain_the_token(token, caplog):
    t = token(aud="wrong")
    with pytest.raises(LicenseError) as e:
        verify(t)
    assert t not in str(e.value) and t.split(".")[1] not in str(e.value)
    assert t not in caplog.text
