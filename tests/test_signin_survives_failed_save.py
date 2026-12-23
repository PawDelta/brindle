"""A refresh token works once: the server revokes the sign-in when a spent one comes back.
So whatever goes wrong around a rotation (a full disk, a store that refuses the save, a
reply that never arrives, a request or a process that ends meanwhile), brindle must never
be left holding only the spent one."""
import errno
import os
import signal
import subprocess
import threading
import time

import pytest

from brindle import keystore, private_file, spawn
from brindle.daemon import lifecycle
from brindle.pro import auth, credentials
from brindle.pro.auth import AuthError, TransportError
from pro_fixtures import BASE, backend, claims, pro_env, sign, signing_key  # noqa: F401 - fixtures


@pytest.fixture
def store(tmp_path):
    return credentials.FileStore(tmp_path / "pro")


@pytest.fixture
def client(backend):
    return auth.Client(BASE, backend)


def seed(store, backend):
    """A stored sign-in whose access token has expired: the next refresh rotates."""
    record = {**backend.issue(), "access_expires_at": time.time() - 1, "base_url": BASE,
              "entitlement": sign(backend.key, claims())}
    store.save(record)
    return record


def spent(backend):
    return [form["refresh_token"] for key, form, _ in backend.calls if key == "POST /token/refresh"]


def refused(name, times=None):
    """``private_file.name`` failing for the credentials as a full disk does: ``times`` times, or until ``ends``."""
    real, state = getattr(private_file, name), {"left": times}

    def fail(*args, **kwargs):
        if state["left"] == 0 or not any("credentials" in str(a) for a in args):
            return real(*args, **kwargs)
        if state["left"] is not None:
            state["left"] -= 1
        raise OSError(errno.ENOSPC, "No space left on device")

    return fail, lambda: state.update(left=0)


def test_a_full_disk_never_spends_the_token(store, backend, client, monkeypatch):
    seed(store, backend)
    full = [True]
    real = private_file.create_temp

    def create_temp(folder, prefix):
        if full[0]:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(folder, prefix)

    monkeypatch.setattr(private_file, "create_temp", create_temp)
    with pytest.raises(AuthError) as e:
        auth.refresh(client, store)
    assert not e.value.revoked and spent(backend) == []
    full[0] = False
    assert auth.refresh(client, store).plan == "pro"
    assert spent(backend) == ["cpr_1"] and store.load()["refresh_token"] == "cpr_2"


@pytest.mark.variant("the store refuses once and then works: the refresh itself must succeed, where a store that "
                     "keeps refusing only has its pair kept for later")
def test_one_failed_save_is_made_good_at_once(store, backend, client, monkeypatch):
    seed(store, backend)
    monkeypatch.setattr(private_file, "replace", refused("replace", times=1)[0])
    assert auth.refresh(client, store).plan == "pro"
    assert store.load()["refresh_token"] == "cpr_2"


def test_a_pair_that_could_not_be_saved_is_kept_and_saved_later(store, backend, client, monkeypatch):
    """The save keeps failing after the token was spent: no error signs the person out,
    and the next refresh stores the pair in hand instead of presenting the spent token."""
    seed(store, backend)
    replace, ends = refused("replace")
    monkeypatch.setattr(private_file, "replace", replace)
    for _ in range(2):
        with pytest.raises(AuthError) as e:
            auth.refresh(client, store)
        assert e.value.code == auth.NOT_SAVED and not e.value.revoked
        assert "cpr_" not in str(e.value)
    ends()
    assert auth.refresh(client, store).plan == "pro"
    assert spent(backend) == ["cpr_1"] and not backend.revoked
    assert store.load()["refresh_token"] == "cpr_2"


@pytest.mark.variant("logout with a pair held in memory: revoking the stored, spent token instead runs the same "
                     "lines and leaves the live one valid")
def test_logout_revokes_the_pair_that_could_not_be_saved(store, backend, client, monkeypatch):
    seed(store, backend)
    replace, ends = refused("replace")
    monkeypatch.setattr(private_file, "replace", replace)
    with pytest.raises(AuthError):
        auth.refresh(client, store)
    ends()
    auth.logout(client, store)
    assert [form["token"] for key, form, _ in backend.calls if key == "POST /token/revoke"] == ["cpr_2"]
    assert store.load() is None


def losing_replies(backend, lost):
    """The server rotates, and its first ``lost`` replies never arrive. Asked again with the
    spent token soon after, it answers with the pair it made (its reuse grace)."""
    rotate, made, left = backend.routes["POST /token/refresh"], {}, [lost]

    def refresh(form, headers):
        old = form["refresh_token"]
        if old not in made:
            made[old] = rotate(form, headers)
        if left[0]:
            left[0] -= 1
            raise TransportError("connection dropped", network=auth.NETWORK_SLOW)
        return made[old]

    backend.routes["POST /token/refresh"] = refresh


@pytest.mark.variant("one lost reply is recovered within the same refresh; the test below reaches these lines "
                     "with every reply lost, and recovers in the next refresh")
def test_a_lost_reply_is_asked_for_again_at_once(store, backend, client):
    seed(store, backend)
    losing_replies(backend, lost=1)
    assert auth.refresh(client, store).plan == "pro"
    assert spent(backend) == ["cpr_1", "cpr_1"] and store.load()["refresh_token"] == "cpr_2"


def test_no_wait_holds_back_a_refresh_whose_reply_was_just_lost(store, backend, client):
    """Every send of one refresh lost its reply: the wait that follows a failure would
    outlast the server's grace, so the next caller asks at once."""
    seed(store, backend)
    losing_replies(backend, lost=3)
    with pytest.raises(TransportError):
        auth.refresh(client, store)
    assert auth.refresh(client, store).plan == "pro"
    assert store.load()["refresh_token"] == "cpr_2"


@pytest.fixture
def keychain(monkeypatch):
    """The login keychain, faked behind ``security``: what each command wrote."""
    items, commands = [""], []

    def security(argv, input=None, **kw):
        commands.append(argv[1])
        if argv[1] == "-i":
            items[0] = input.split('"')[-2]
        return subprocess.CompletedProcess(argv, 0 if items[0] else 44, items[0], "")

    monkeypatch.setattr(keystore, "_keychain_reads", {})
    monkeypatch.setattr(subprocess, "run", security)
    monkeypatch.setattr(spawn, "read", security)
    return commands


@pytest.mark.variant("the request's deadline ends between the reply and a keychain save: the same lines run "
                     "without a deadline elsewhere, where nothing refuses to start `security`")
def test_a_request_whose_time_ran_out_still_saves_what_it_spent(keychain, backend, client):
    """The daemon's deadline for the request passes while the server answers: `security`
    must still be started, or the new pair is lost."""
    store = credentials.KeychainStore()
    seed(store, backend)
    rotate = backend.routes["POST /token/refresh"]
    with spawn.deadline(60) as request:
        def refresh(form, headers):
            request.stop()
            return rotate(form, headers)

        backend.routes["POST /token/refresh"] = refresh
        try:
            auth.refresh(client, store)
        except (AuthError, spawn.Busy):
            pass        # the request itself may well fail: the sign-in may not
    assert store.load()["refresh_token"] == "cpr_2"


def test_a_record_too_long_for_security_never_replaces_the_stored_one(keychain):
    """`security -i` cuts its input lines at 4096 bytes and runs the first part: the
    sign-in stored before would be replaced by half of the new one."""
    store = credentials.KeychainStore()
    store.save({"refresh_token": "cpr_1"})
    with pytest.raises(keystore.CredentialError):
        store.save({"refresh_token": "cpr_2", "entitlement": "e" * 4096})
    assert keychain == ["-i"] and store.load() == {"refresh_token": "cpr_1"}


@pytest.mark.variant("a signal lands during the save: every rotation runs these lines, none other is interrupted")
@pytest.mark.skipif(not hasattr(signal, "pthread_sigmask"), reason="no signal masks on Windows")
def test_ctrl_c_between_the_reply_and_the_save_waits_for_the_save(store, backend, client, monkeypatch):
    seed(store, backend)
    real = store.save

    def save(record):
        signal.raise_signal(signal.SIGINT)
        real(record)

    monkeypatch.setattr(store, "save", save)
    with pytest.raises(KeyboardInterrupt):
        auth.refresh(client, store)
    assert store.load()["refresh_token"] == "cpr_2"


def test_the_daemon_exits_only_once_a_rotation_is_saved(store, backend, client, monkeypatch):
    """The app restarts its engine while the sign-in is being renewed on another thread."""
    seed(store, backend)
    rotate, sent, exited, left_with = backend.routes["POST /token/refresh"], threading.Event(), threading.Event(), []

    def refresh(form, headers):
        reply = rotate(form, headers)
        sent.set()
        exited.wait(0.5)        # an exit that doesn't wait for this comes first
        return reply

    def ends(code):
        left_with.append(store.load()["refresh_token"])
        exited.set()

    backend.routes["POST /token/refresh"] = refresh
    monkeypatch.setattr(lifecycle.atexit, "_run_exitfuncs", lambda: None)
    monkeypatch.setattr(os, "_exit", ends)
    monkeypatch.setattr(auth, "_rotating", threading.RLock(), raising=False)     # leave() never gives it back
    renewal = threading.Thread(target=auth.refresh, args=(client, store), daemon=True)
    renewal.start()
    assert sent.wait(5)
    lifecycle.leave()
    renewal.join(5)
    assert left_with == ["cpr_2"]
