"""A sign-in that works must work the first time, and say so: what it tells the person
reaches a pipe while it waits, a browser's idle connection doesn't hide the callback,
nothing after the tokens are stored reports it as failed, and Try again never replaces
one whose tokens already arrived."""
import io
import os
import socket
import threading
import urllib.parse
import webbrowser
from contextlib import contextmanager

import pytest

from brindle import bus, company_login, keystore
from brindle.pro import account, auth, credentials, license, loopback
from pro_fixtures import BASE, backend, claims, pro_env, sign, signing_key  # noqa: F401 - fixtures
from test_pro_auth import _signing_in, device_backend
from test_pro_login_browser import GOOD_CODE, TTY, cli_token, fake_browser, local_terminal, run  # noqa: F401


@pytest.fixture
def store(tmp_path):
    return credentials.FileStore(tmp_path / "pro")


@pytest.mark.variant("the output is a real, buffered pipe: every other login writes to a StringIO, which shows "
                     "an unflushed line at once")
def test_the_code_reaches_a_pipe_while_the_login_waits(store, backend, local_terminal):
    """Run from another tool, stdout is a pipe: the address and code must be readable
    while the login polls, not once it ends."""
    read_end, write_end = os.pipe()
    seen, arrived, shown_in_time = [], threading.Event(), []

    def reader():
        seen.append(os.read(read_end, 4096).decode())
        arrived.set()

    def approve(form, headers):      # the person can only approve a code they were shown
        shown_in_time.append(arrived.wait(5))
        return 200, backend.issue()

    device_backend(backend, [])
    backend.routes["POST /device/token"] = approve
    reading = threading.Thread(target=reader, daemon=True)
    reading.start()
    with os.fdopen(write_end, "w") as out:
        code = account.ProAccount("/repo", out=out, err=io.StringIO(), store=store, transport=backend).run(["login"])
    reading.join(5)
    os.close(read_end)
    assert code == 0 and shown_in_time == [True] and "BCDF-GHJK" in seen[0]


@pytest.mark.variant("a silent connection comes first: a listener that serves one at a time runs the same lines and "
                     "never gets to the real callback")
def test_an_idle_browser_connection_does_not_block_the_callback(store, backend, monkeypatch, local_terminal):
    """Browsers open a spare connection to the address they are sent to and may leave it
    silent: the real callback, on another connection, must still be served, and the
    listener must still close."""
    cli_token(backend)
    redirect, idle = fake_browser(backend), []

    def open_url(url):
        back = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["redirect_uri"][0]
        idle.append(socket.create_connection((loopback.HOST, urllib.parse.urlsplit(back).port), 5))
        try:
            return redirect(url)
        except OSError:
            idle.pop().close()      # let a listener that waits on it end
            raise

    monkeypatch.setattr(webbrowser, "open", open_url)
    code, out, err = run(["login"], out=TTY(), store=store, transport=backend)
    for conn in idle:
        conn.close()
    assert code == 0, err
    assert backend.statuses == [200] and "POST /device/authorize" not in backend.paths()


def _fails(error):
    def fail(*args, **kwargs):
        raise error
    return fail


@pytest.mark.parametrize("module, step, error", [
    pytest.param(auth, "me", keystore.CredentialError("keychain read failed"), marks=pytest.mark.variant(
        "the greeting's own read fails, after the sign-in is stored: the other rows fail in later steps")),
    (company_login, "apply_current", OSError("disk full")),
    pytest.param(auth, "_note_signin", RuntimeError("a hook failed"), marks=pytest.mark.variant(
        "the sign-in is stored whole and telling of it fails: a refused save is forgiven by the same lines")),
])
def test_a_failure_after_the_tokens_are_stored_is_not_a_failed_login(
        store, backend, monkeypatch, local_terminal, module, step, error):
    device_backend(backend, ["ISSUE"])
    monkeypatch.setattr(module, step, _fails(error))
    code, out, err = run(["login"], store=store, transport=backend)
    assert code == 0, err
    assert store.load()["refresh_token"] == "cpr_1"
    assert "POST /token/revoke" not in backend.paths()


def test_a_login_whose_tokens_cannot_be_stored_ends_cleanly(store, backend, monkeypatch, local_terminal):
    """The sign-in the server made is revoked, and the reason is said."""
    device_backend(backend, ["ISSUE"])
    monkeypatch.setattr(store, "save", _fails(keystore.CredentialError("the store refused it")))
    code, out, err = run(["login"], store=store, transport=backend)
    assert code == 1 and "the store refused it" in err
    assert "POST /token/revoke" in backend.paths() and store.load() is None


@pytest.mark.parametrize("error", [
    pytest.param(keystore.CredentialError("the store refused it"), marks=pytest.mark.variant(
        "the refusal a store really gives, on the second save: taken for the first one's, it would revoke the pair")),
    pytest.param(RuntimeError("the store broke"), marks=pytest.mark.variant(
        "an error no store is meant to raise: the login must not take it for its own and revoke the stored pair")),
    pytest.param(keystore.TooLong("too long"), marks=pytest.mark.variant(
        "the save itself works, without the entitlement: the app must still be told of it until the next refresh")),
])
def test_an_entitlement_that_cannot_be_stored_does_not_undo_the_login(
        backend, monkeypatch, local_terminal, error):
    """The tokens are stored and the store then refuses the entitlement: the person is
    signed in, the app is told so meanwhile, and the next refresh stores the entitlement."""
    store = credentials.default_store()
    device_backend(backend, ["ISSUE"])
    real = store.save

    def save(record):
        if record.get("entitlement"):
            raise error
        real(record)

    monkeypatch.setattr(store, "save", save)
    code, out, err = run(["login"], store=store, transport=backend)
    assert code == 0, err
    assert "POST /token/revoke" not in backend.paths() and store.load()["refresh_token"] == "cpr_1"
    assert license.current(refresh=False).plan == "pro"
    monkeypatch.setattr(store, "save", real)
    assert license.current(store=store, client=auth.Client(BASE, backend)).plan == "pro"
    assert store.load()["entitlement"] and store.load()["refresh_token"] == "cpr_1"


@pytest.mark.parametrize("unreadable", [
    pytest.param(False, marks=pytest.mark.variant(
        "the default store answers, with another account: only comparing the two sign-ins keeps this one out")),
    True,
])
def test_an_entitlement_of_another_store_is_never_served(store, backend, monkeypatch, unreadable):
    """A login and a refresh with a store of their own, which has no room for the entitlement:
    brindle, which reads the default store, must go on with the account in that one."""
    credentials.default_store().save({**backend.issue(), "base_url": BASE, "entitlement": sign(
        backend.key, claims(sub="user_2", org_id="org_2", plan="team"))})
    device_backend(backend, ["ISSUE"])
    real = store.save

    def save(record):
        if record.get("entitlement"):
            raise keystore.TooLong("too long")
        real(record)

    monkeypatch.setattr(store, "save", save)
    client = auth.Client(BASE, backend)
    for sign_in in (lambda: auth.login(client, store, show=lambda text: None),
                    lambda: auth.refresh(client, store, force=True)):
        with monkeypatch.context() as m:
            if unreadable:
                m.setattr(credentials, "default_store", _fails(keystore.CredentialError("keychain read failed")))
            assert sign_in().org_id == "org_1"
        served = license.current(refresh=False)
        assert (served.org_id, served.plan) == ("org_2", "team")


@pytest.mark.variant("a logout lands as the login lets go of the refresh lock: the same lines as above, in the one "
                     "order where the entitlement could outlive the sign-in")
def test_a_logout_right_after_the_login_is_not_undone_by_its_entitlement(backend, monkeypatch, local_terminal):
    store = credentials.default_store()
    device_backend(backend, ["ISSUE"])
    real_save, real_lock, logged_out = store.save, auth.refresh_lock, []

    def save(record):
        if record.get("entitlement"):
            raise keystore.CredentialError("the store refused it")
        real_save(record)

    @contextmanager
    def refresh_lock(*args, **kwargs):
        with real_lock(*args, **kwargs) as held:
            yield held
        if not logged_out:
            logged_out.append(True)
            auth.logout(None, store)

    monkeypatch.setattr(store, "save", save)
    monkeypatch.setattr(auth, "refresh_lock", refresh_lock)
    auth.login(auth.Client(BASE, backend), store, show=lambda text: None)
    assert logged_out and store.load() is None
    with pytest.raises(license.LicenseError):
        license.current(refresh=False)


@pytest.mark.variant("restart arrives once the tokens are here: other tests join or replace a sign-in that still "
                     "waits for the person, through the same lines")
def test_try_again_joins_a_sign_in_whose_tokens_already_arrived(db, store, backend, monkeypatch):
    """The browser is done and the daemon is still finishing (a slow server, the refresh
    lock): Try again then must not start a second sign-in, nor open the browser again."""
    login, held = _signing_in(db, store, backend, monkeypatch, answer=loopback.CallbackResult(code=GOOD_CODE))
    monkeypatch.setattr(company_login, "apply_current", lambda *a, **k: None)
    backend.routes["POST /cli/token"] = lambda form, headers: (200, backend.issue())
    entitlement, again, told = backend.routes["GET /entitlement"], [], []

    def slow_entitlement(form, headers):
        if not again:
            since = bus.tail(db)[-1]["id"]
            again.append(login(restart=True))
            told.extend(e["payload"] for e in bus.tail(db, since) if "url" in e["payload"])
        return entitlement(form, headers)

    backend.routes["GET /entitlement"] = slow_entitlement
    first = login()
    held[0]()
    assert again == [first] and len(held) == 1 and told == []
    ended = [(e["kind"], e["payload"]["job"]) for e in bus.tail(db, kinds=("job.done", "job.failed"))]
    assert ended == [("job.done", first.id)] and store.load()["refresh_token"] == "cpr_1"
