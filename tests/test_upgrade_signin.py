"""brindle Pro sign-in after the move to getbrindle.io (#599).

The engine's API default became ``https://getbrindle.io/api/v1``, but the
backend kept signing entitlements with its old issuer, ``https://pawdelta.com
/api/brindle/v1`` (pawdelta-web ``backend/pro_api/config.py`` ``issuer()``),
whichever address was asked. A 0.6.12+ engine compared that issuer with the
address it called, so every sign-in failed ("entitlement is from a different
issuer") and a 0.6.11 sign-in stopped working once a refresh went through the
new default address."""
import time

import pytest

from brindle.pro import auth, credentials, license, loopback
from pro_fixtures import (  # noqa: F401 - fixtures
    FakeBackend, claims, pro_env, sign, signing_key,
)

OLD_BASE = "https://pawdelta.com/api/brindle/v1"     # 0.6.11's DEFAULT_BASE_URL, the live issuer


@pytest.fixture
def live(signing_key, monkeypatch):
    """The production backend as the default address reaches it: getbrindle.io,
    entitlements signed with the pawdelta.com issuer."""
    monkeypatch.delenv("BRINDLE_PRO_BASE_URL", raising=False)
    backend = FakeBackend(signing_key)
    backend.base = auth.DEFAULT_BASE_URL

    def entitlement(form, headers):
        if not backend._bearer(headers):
            return 401, {"error": "invalid_token"}
        return 200, {"entitlement": sign(signing_key, claims(iss=OLD_BASE))}

    backend.routes["GET /entitlement"] = entitlement
    return backend


@pytest.fixture
def store(tmp_path):
    return credentials.FileStore(tmp_path / "pro")


class Redirected:
    """``loopback.CallbackServer`` without a socket: the browser has already come back."""

    redirect_uri = "http://127.0.0.1:49152/callback"

    def __init__(self, state):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def wait(self, limit):
        return loopback.CallbackResult(code="code-1")


@pytest.mark.variant("regression for 0.6.14: a fresh sign-in at getbrindle.io gets a pawdelta.com-issued entitlement")
def test_signing_in_at_the_default_address_works(live, store, monkeypatch):
    """The app's sign-in (daemon /account/login -> cmd_login(None)): the browser flow
    with the default client."""
    monkeypatch.setattr(loopback, "CallbackServer", Redirected)
    live.routes["POST /cli/token"] = lambda form, headers: (200, live.issue())

    ent = auth.login(auth.Client(None, live), store, show=lambda s: None, browser=True,
                     open_url=lambda url: True)

    assert ent.plan == "pro"
    assert store.load()["base_url"] == auth.DEFAULT_BASE_URL


@pytest.mark.variant("regression for 0.6.14: a 0.6.11 sign-in renewed at getbrindle.io keeps its pawdelta.com issuer")
def test_a_0_6_11_sign_in_survives_a_refresh_at_the_default_address(live, store, signing_key):
    """0.6.11 stored base_url = the pawdelta.com API; a daemon path that builds the
    default client (company_login._other_orgs) refreshes it at getbrindle.io."""
    issued = live.issue()
    seen = {"access_token": issued["access_token"], "refresh_token": issued["refresh_token"],
            "access_expires_at": time.time() - 1, "base_url": OLD_BASE,
            "entitlement": sign(signing_key, claims(iss=OLD_BASE, iat=int(time.time()) - 7200,
                                                    exp=int(time.time()) - 3600))}
    store.save(seen)

    assert auth.refresh(auth.Client(None, live), store, seen).plan == "pro"
    assert license.current(refresh=False, store=store).plan == "pro"
