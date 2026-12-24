"""A refresh token works once: the server revokes the sign-in when a spent one comes back.
So whatever goes wrong around a rotation (a full disk, a store that refuses the save, a
reply that never arrives, a request or a process that ends meanwhile), brindle must never
be left holding only the spent one."""
import errno
import http.client
import io
import json
import os
import signal
import socket
import subprocess
import threading
import time
import types
import urllib.parse
from pathlib import Path

import pytest

from brindle import filelock, keystore, pidctl, private_file, spawn
from brindle.daemon import lifecycle
from brindle.pro import _files, auth, credentials, license, warm_token
from brindle.pro.auth import AuthError, TransportError
from pro_fixtures import BASE, backend, claims, pro_env, sign, signing_key  # noqa: F401 - fixtures
from test_pro_auth import device_backend


@pytest.fixture(autouse=True)
def new_process(monkeypatch):
    """Each test is a process of its own: what another left unanswered or unsaved isn't its."""
    for name in ("_unsaved", "_claims", "_unanswered"):
        monkeypatch.setattr(auth, name, {}, raising=False)
    monkeypatch.setattr(auth, "_leaving", threading.Event(), raising=False)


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


@pytest.mark.variant("the refresh works again once there is room: a refusal that left its claim or a wait behind would "
                     "run the same lines and keep the sign-in stuck")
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


@pytest.mark.parametrize("in_the_way", [
    pytest.param("marker", marks=pytest.mark.variant(
        "the daemon can't say it renews the sign-in: that refuses a first send, and must not refuse this one")),
    pytest.param("entitlement", marks=pytest.mark.variant(
        "the wait after a failed entitlement fetch is checked before the rotation's own")),
    pytest.param("disk", marks=pytest.mark.skipif(private_file.WINDOWS, reason="Windows locks no folder"))])
def test_nothing_local_holds_back_the_recovery_of_a_lost_reply(store, backend, client, monkeypatch, in_the_way):
    """The server rotated and every reply was lost, which starts the wait after a failed
    rotation. Something else that keeps a token from being spent (a stop that couldn't be
    told, a full disk, another wait) comes up as well: held back by any of them, the next
    refresh would come after the server's grace, with a token that ends the session."""
    seed(store, backend)
    losing_replies(backend, lost=3)
    with pytest.raises(TransportError):
        auth.refresh(client, store)
    full, real = [True], (private_file.create_temp, private_file.open_no_link)

    def create_temp(folder, prefix):
        if full[0]:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real[0](folder, prefix)

    def open_no_link(path, flags, mode=0o600):
        if full[0] and flags & os.O_CREAT and "spent-" in str(path):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real[1](path, flags, mode)

    def unsaid(under_way):
        if full[0] and under_way:
            raise OSError(errno.ENOSPC, "No space left on device")

    if in_the_way == "marker":
        monkeypatch.setattr(auth, "on_rotation", unsaid)
    elif in_the_way == "entitlement":
        auth._entitlement_failed(BASE, time.time(), AuthError("the server failed"))
    else:
        monkeypatch.setattr(private_file, "create_temp", create_temp)
        monkeypatch.setattr(private_file, "open_no_link", open_no_link)
    try:
        auth.refresh(client, store)
    except AuthError as e:
        assert not e.revoked
    assert spent(backend) == ["cpr_1"] * 4
    full[0] = False
    assert auth.refresh(client, store, explicit=True).plan == "pro"
    assert spent(backend) == ["cpr_1"] * 4 and store.load()["refresh_token"] == "cpr_2"


@pytest.mark.variant("a connection that was never made: taken for a lost reply, the next refresh would skip the check for "
                     "room and spend the token on a full disk")
def test_a_token_that_never_left_is_not_spent_on_a_full_disk(store, backend, client, monkeypatch):
    """No connection was made, so the token is unspent: nothing needs recovering, and what
    protects a first send still does."""
    seed(store, backend)

    def connect(*args, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(socket, "create_connection", connect)
    with pytest.raises(TransportError):
        auth.refresh(auth.Client(BASE, auth.UrllibTransport()), store)

    def create_temp(folder, prefix):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(private_file, "create_temp", create_temp)
    with pytest.raises(AuthError) as e:
        auth.refresh(client, store, explicit=True)
    assert e.value.code == auth.NOT_SAVED and spent(backend) == []


def test_a_recovery_held_up_past_the_servers_grace_sends_nothing(store, backend, client, monkeypatch):
    """It skipped the checks before a first send, to be in time: too late for that, it must
    not send the token without them."""
    seed(store, backend)
    losing_replies(backend, lost=3)
    late, real = [0.0], time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + late[0])
    with pytest.raises(TransportError):
        auth.refresh(client, store)

    def held_up(under_way):
        late[0] = 60.0

    monkeypatch.setattr(auth, "on_rotation", held_up)
    with pytest.raises(AuthError) as e:
        auth.refresh(client, store)
    assert not e.value.revoked and spent(backend) == ["cpr_1"] * 3


@pytest.mark.parametrize("again_takes, recovered", [
    pytest.param(3.0, True, marks=pytest.mark.variant(
        "asked again 31 s after the refresh began, 17 s after the token was sent: counted from before the "
        "connection, the time would be up and the pair lost")),
    pytest.param(7.0, False, marks=pytest.mark.variant(
        "connected 21 s after the first send: the window starts later now, and must still end")),
])
def test_a_slow_first_connection_takes_nothing_from_the_time_to_ask_again(
        store, backend, monkeypatch, again_takes, recovered):
    """The server's grace starts when it gets the token, so not while brindle still connects:
    14 s to connect and 14 s until the reply is given up leave time to ask again."""
    seed(store, backend)
    losing_replies(backend, lost=1)
    late, connects, real = [0.0], [14.0, again_takes], time.monotonic

    class Connection:
        sock = None

        def __init__(self, host, **kwargs):
            self.host = host

        def connect(self):
            late[0] += connects.pop(0) if connects else 0.0

        def request(self, method, path, body, headers, **kwargs):
            form = dict(urllib.parse.parse_qsl((body or b"").decode()))
            self.asked = method, f"https://{self.host}{path}", form, headers

        def getresponse(self):
            try:
                status, body = backend.request(*self.asked)
            except TransportError:
                late[0] += 14.0
                raise TimeoutError("timed out") from None
            read = io.BytesIO(json.dumps(body).encode()).read
            return types.SimpleNamespace(status=status, reason="", msg=http.client.HTTPMessage(), read=read,
                                         isclosed=lambda: True, will_close=True, length=0)

        def close(self):
            pass

    client = auth.Client(BASE, auth.UrllibTransport())
    monkeypatch.setattr(time, "monotonic", lambda: real() + late[0])
    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    if recovered:
        assert auth.refresh(client, store).plan == "pro"
        assert spent(backend) == ["cpr_1", "cpr_1"] and store.load()["refresh_token"] == "cpr_2"
    else:
        with pytest.raises(TransportError):
            auth.refresh(client, store)
        assert spent(backend) == ["cpr_1"] and store.load()["refresh_token"] == "cpr_1"


@pytest.mark.variant("the status arrives and the tokens don't: that must count as a lost reply, not as an answer")
def test_a_reply_cut_off_after_its_headers_is_asked_for_again(store, backend, monkeypatch):
    seed(store, backend)
    cut = [b""]

    losing_replies(backend, lost=0)
    class Connection:
        sock, debuglevel = None, 0

        def __init__(self, host, **kwargs):
            self.host = host

        def connect(self):
            pass

        def request(self, method, path, body, headers, **kwargs):
            form = dict(urllib.parse.parse_qsl((body or b"").decode()))
            self.asked = method, f"https://{self.host}{path}", form, headers

        def getresponse(self):
            status, body = backend.request(*self.asked)
            body = json.dumps(body).encode()
            raw = b"HTTP/1.1 %d OK\r\nContent-Length: %d\r\n\r\n" % (status, len(body)) + (cut.pop() if cut else body)
            reply = http.client.HTTPResponse(types.SimpleNamespace(makefile=lambda mode: io.BytesIO(raw)))
            reply.begin()
            return reply

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    assert auth.refresh(auth.Client(BASE, auth.UrllibTransport()), store).plan == "pro"
    assert spent(backend) == ["cpr_1", "cpr_1"] and store.load()["refresh_token"] == "cpr_2"


@pytest.mark.variant("the time runs out while it connects: checked only before that, the token would go out past the "
                     "server's grace")
def test_a_recovery_whose_connection_takes_too_long_sends_nothing(store, backend, monkeypatch):
    """It began in time, but the server's grace is over once it is connected."""
    seed(store, backend)
    late, takes, sent, real = [0.0], [0.0], [], time.monotonic

    class Connection:
        """A server that takes the request and never answers."""
        sock = None

        def __init__(self, host, **kwargs):
            pass

        def connect(self):
            late[0] += takes[0]

        def request(self, *args, **kwargs):
            sent.append(args[1])

        def getresponse(self):
            raise ConnectionResetError("connection reset")

        def close(self):
            pass

    client = auth.Client(BASE, auth.UrllibTransport())
    monkeypatch.setattr(time, "monotonic", lambda: real() + late[0])
    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    with pytest.raises(TransportError):
        auth.refresh(client, store)
    assert len(sent) == 3
    takes[0] = 25.0
    with pytest.raises(TransportError):
        auth.refresh(client, store)
    assert len(sent) == 3 and store.load()["refresh_token"] == "cpr_1"


@pytest.fixture
def keychain(monkeypatch):
    """The login keychain, faked behind ``security``: the commands it was given."""
    items, commands = {}, []

    def security(argv, input=None, **kw):
        commands.append(argv[1])
        account = input.split('"')[1] if argv[1] == "-i" else argv[argv.index("-a") + 1]
        if argv[1] == "-i":
            items[account] = input.split('"')[-2]
        elif argv[1] == "delete-generic-password":
            return subprocess.CompletedProcess(argv, 0 if items.pop(account, None) else 44, "", "")
        return subprocess.CompletedProcess(argv, 0 if account in items else 44, items.get(account, ""), "")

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


@pytest.mark.variant("nothing at all may reach `security`: the test below would pass with a record it cuts in half")
def test_a_record_too_long_for_security_never_replaces_the_stored_one(keychain):
    """`security -i` cuts its input lines at 4096 bytes and runs the first part: the
    sign-in stored before would be replaced by half of the new one."""
    store = credentials.KeychainStore()
    store.save({"refresh_token": "cpr_1"})
    with pytest.raises(keystore.CredentialError):
        store.save({"refresh_token": "cpr_2" * 1024, "entitlement": "e"})
    assert keychain == ["-i"] and store.load() == {"refresh_token": "cpr_1"}


@pytest.mark.variant("a rotation outgrows the store, and the next read must not take its own fetch for a changed "
                     "login: the login's too long record runs the same lines before anyone reads it back")
@pytest.mark.parametrize("no_room_for", [
    "the file",
    pytest.param("its name", marks=pytest.mark.variant(
        "the pair fits the keychain and the file's name no longer does: refused once the file is written")),
])
def test_a_longer_pair_is_stored_without_the_entitlement_that_no_longer_fits(
        keychain, backend, client, monkeypatch, no_room_for):
    """The new tokens are longer, and the record passes what the keychain takes: the pair
    alone still fits. The entitlement, which can't be kept, is fetched whenever it is needed."""
    store = credentials.KeychainStore()
    record = seed(store, backend)
    rotate, create = backend.routes["POST /token/refresh"], private_file.create
    alone = len(keystore._encode({k: v for k, v in record.items() if k != "entitlement"}))
    pad = 2500 if no_room_for == "the file" else (keystore.MAX_SECURITY_LINE - 150 - alone) * 3 // 4

    def full(path):
        if no_room_for == "the file" and ".jwt" in str(path):
            raise OSError(errno.ENOSPC, "No space left on device")
        return create(path)

    def longer(form, headers):
        status, body = rotate(form, headers)
        access = body["access_token"] + "x" * pad
        backend.access_tokens.add(access)
        return status, {**body, "access_token": access}

    monkeypatch.setattr(private_file, "create", full)
    backend.routes["POST /token/refresh"] = longer
    assert auth.refresh(client, store).plan == "pro"
    assert store.load()["refresh_token"] == "cpr_2" and "entitlement" not in store.load()
    monkeypatch.setattr(credentials, "default_store", lambda *a: store)
    monkeypatch.setattr(auth, "UrllibTransport", lambda *a, **k: backend)
    license.clear_cache()       # another brindle, which has only the store
    assert license.current().plan == "pro"
    assert spent(backend) == ["cpr_1"]


@pytest.fixture
def long_policy(keychain, backend, monkeypatch):
    """An organization whose entitlement alone is longer than the keychain takes, signed in."""
    def entitlement(**over):
        return lambda form, headers: (200, {"entitlement": sign(backend.key, claims(policy="p" * 3500, **over))})

    monkeypatch.setattr(credentials, "default_store", lambda account="default": credentials.KeychainStore(account=account))
    monkeypatch.setattr(auth, "_signed_in_providers", lambda: [])
    monkeypatch.setattr("brindle.model_availability.reportable_models", lambda names: None)
    monkeypatch.setattr(auth, "UrllibTransport", lambda *a, **k: backend)
    backend.routes["GET /entitlement"] = entitlement()
    for org in ("org_1", "org_2"):
        backend.routes[f"GET /entitlement?org_id={org}"] = entitlement(org_id=org)
    device_backend(backend, ["ISSUE"])
    auth.login(auth.Client(BASE, backend), credentials.default_store(), show=lambda text: None)


def restart(monkeypatch):
    """What the next brindle process knows: the keychain and brindle's home, no cache."""
    monkeypatch.setattr(keystore, "_keychain_reads", {})
    license.clear_cache()


def signed_in_org(monkeypatch):
    """The org the app's account route reads after a restart, without a refresh."""
    restart(monkeypatch)
    return license.current(refresh=False).org_id


def entitlement_files():
    return list((auth._user_home() / ".brindle" / "pro").glob("*.jwt"))


@pytest.mark.parametrize("change, org", [
    pytest.param(None, "org_1", marks=pytest.mark.variant(
        "the login's own save must last: the other rows save again after it")),
    pytest.param(lambda client, store: auth.refresh(client, store, force=True), "org_1", marks=pytest.mark.variant(
        "two saves in one refresh, the first with the entitlement of before: the last one's file must be the one left")),
    pytest.param(lambda client, store: auth.switch_org(client, store, "org_2"), "org_2", marks=pytest.mark.variant(
        "the old org's file must not be the one read back")),
], ids=["login", "refresh", "switch"])
def test_a_sign_in_too_long_for_the_keychain_is_still_there_after_a_restart(
        long_policy, client, monkeypatch, change, org):
    if change:
        change(client, credentials.default_store())
    assert signed_in_org(monkeypatch) == org
    record = credentials.default_store().load()
    assert credentials.ENTITLEMENT_FILE not in record and len(entitlement_files()) == 1


def test_a_failed_keychain_write_leaves_the_old_long_sign_in_whole(long_policy, client, monkeypatch):
    before, security = credentials.default_store().load(), subprocess.run

    def refuses(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "") if argv[1] == "-i" else security(argv, **kw)

    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", refuses)
        with pytest.raises(AuthError):
            auth.switch_org(client, credentials.default_store(), "org_2")
    assert signed_in_org(monkeypatch) == "org_1" and credentials.default_store().load() == before


@pytest.mark.variant("the file is gone because a newer record names another: the record must be read again, where a "
                     "file that is simply lost gives the same record twice")
def test_another_process_saving_a_long_sign_in_does_not_sign_this_one_out(
        long_policy, client, monkeypatch, tmp_path):
    """The record this process has cached names a file the other one's save removed. The other
    has its own brindle home, but the same keychain."""
    ours = credentials.default_store()
    assert ours.load()["entitlement"]
    cached = {}
    for org in ("org_2", "org_1", "org_2"):     # within the time a record is cached
        with monkeypatch.context() as m:
            m.setattr(keystore, "_keychain_reads", cached)
            m.setenv("BRINDLE_HOME", str(tmp_path / "other-home"))
            auth.switch_org(client, credentials.default_store(), org)
        assert license.verify(ours.load()["entitlement"], issuer=BASE).org_id == org


@pytest.mark.parametrize("damage", [
    pytest.param(lambda path: path.unlink(), marks=pytest.mark.variant(
        "no file at all, and no newer record either: that must cost a refresh, not raise")),
    pytest.param(lambda path: path.write_bytes(path.read_bytes()[:-1] + b"!"), marks=pytest.mark.variant(
        "the file opens and reads: only its hash tells")),
], ids=["missing", "altered"])
def test_a_lost_entitlement_file_costs_a_refresh_and_no_error(long_policy, backend, monkeypatch, damage):
    damage(entitlement_files()[0])
    restart(monkeypatch)
    record = credentials.default_store().load()
    assert record["refresh_token"] == "cpr_1" and "entitlement" not in record
    assert license.current().org_id == "org_1" and spent(backend) == []
    assert signed_in_org(monkeypatch) == "org_1"


def test_a_long_entitlement_leaves_no_file_behind(long_policy, client, backend):
    """Neither a logout nor a sign-in that fits again does; another account's record is none of theirs."""
    store = credentials.default_store()
    long = store.load()
    credentials.default_store(credentials.LEARNING_SECRET).save({"secret": "s"})
    assert store.load() == long and len(entitlement_files()) == 1
    # Written back by a brindle that doesn't know the name: the record's own entitlement counts.
    keystore.KeychainStore.save(store, {"entitlement": "own", credentials.ENTITLEMENT_FILE: "0" * 64})
    assert store.load() == {"entitlement": "own"}
    store.save({"refresh_token": "cpr_1", "entitlement": "short"})
    assert entitlement_files() == [] and store.load() == {"refresh_token": "cpr_1", "entitlement": "short"}
    store.save(long)
    assert len(entitlement_files()) == 1
    auth.logout(client, store)
    assert entitlement_files() == [] and store.load() is None


def test_a_failed_logout_delete_leaves_the_long_sign_in_whole(long_policy, monkeypatch):
    before, security = credentials.default_store().load(), subprocess.run
    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "")
                  if argv[1].startswith("delete") else security(argv, **kw))
        assert not credentials.default_store().delete()
    restart(monkeypatch)
    assert credentials.default_store().load() == before


def test_a_half_written_entitlement_file_goes_once_its_writer_is_dead(long_policy, monkeypatch):
    folder = entitlement_files()[0].parent
    left = []
    for pid in (111, 222):
        with monkeypatch.context() as m:        # a writer that ends before it puts its file in place
            m.setattr(os, "getpid", lambda: pid)
            m.setattr(private_file, "replace", lambda tmp, path: left.append(Path(tmp)))
            _files.write_private(folder / f"entitlement-{'0' * 64}.jwt", b"half")
    dead, alive = left
    monkeypatch.setattr(pidctl, "exists", lambda pid: pid == 222)
    credentials.default_store().delete()
    assert not dead.exists() and alive.exists()


@pytest.mark.variant("many loads of one cached record: reading the keychain again at each runs the same lines")
def test_a_lost_entitlement_file_is_looked_for_once_while_its_record_is_cached(long_policy, keychain, monkeypatch):
    entitlement_files()[0].unlink()
    restart(monkeypatch)
    keychain.clear()
    for _ in range(4):
        assert "entitlement" not in credentials.default_store().load()
    assert keychain == ["find-generic-password"] * 2      # the read, and the one again


def renewed_warm(client, store):
    entitlement_files()[0].unlink()     # the daemon starts with nothing entitled, so it renews
    holder = warm_token.WarmToken(store, client.transport, jitter=lambda: 0.0)
    for _ in range(2):      # takes up the stored sign-in, then the entitlement
        holder.renew()
        with holder._cond:
            assert holder._cond.wait_for(lambda: holder._flight is None, 30)


@pytest.mark.parametrize("change, org", [
    pytest.param(lambda client, store: auth.switch_org(client, store, "org_2"), "org_2", marks=pytest.mark.variant(
        "the person's own choice of org: a switch that only saves leaves them signed out")),
    pytest.param(renewed_warm, "org_1", marks=pytest.mark.variant(
        "the daemon's own renewal: one that only saves clears the entitlement an earlier refresh held")),
    pytest.param(lambda client, store: auth.refresh_captured(store, store.load(), client.transport), "org_1",
                 marks=pytest.mark.variant("a caller of its own of the save: one that only saves holds nothing")),
], ids=["switch", "warm", "captured"])
def test_an_entitlement_without_a_file_is_still_answered_with(long_policy, client, monkeypatch, change, org):
    """The entitlement fits neither the keychain nor, as the folder can't be written, a file."""
    create = private_file.create

    def denied(path):
        if ".jwt" in str(path):
            raise OSError(errno.EACCES, "Permission denied")
        return create(path)

    monkeypatch.setattr(private_file, "create", denied)
    restart(monkeypatch)
    change(client, credentials.default_store())
    assert "entitlement" not in credentials.default_store().load()
    assert license.current(refresh=False).org_id == org


@pytest.mark.variant("the marker names another daemon: the other tests clear their own, or find none")
def test_a_daemon_that_ends_leaves_what_its_replacement_says(brindle_home):
    other = os.getppid()
    brindle_home.mkdir(exist_ok=True)
    lifecycle._write_private(lifecycle._saving_path(), f"{other}\n")
    lifecycle.say_saving(False)
    assert lifecycle._says_saving(other)


@pytest.mark.variant("a signal lands as the reply arrives: every rotation runs these lines, none other is interrupted")
@pytest.mark.skipif(not hasattr(signal, "pthread_sigmask"), reason="no signal masks on Windows")
def test_ctrl_c_as_the_reply_arrives_waits_for_the_save(store, backend, client):
    """The server has rotated: from here to the save, only this process can have the pair."""
    seed(store, backend)
    rotate = backend.routes["POST /token/refresh"]

    def refresh(form, headers):
        answer = rotate(form, headers)
        signal.raise_signal(signal.SIGINT)
        return answer

    backend.routes["POST /token/refresh"] = refresh
    before = signal.signal(signal.SIGINT, signal.default_int_handler)      # pytest-xdist's workers ignore it
    try:
        with pytest.raises(KeyboardInterrupt):
            auth.refresh(client, store)
    finally:
        signal.signal(signal.SIGINT, before)
    assert store.load()["refresh_token"] == "cpr_2"


def test_the_daemon_exits_only_once_a_rotation_is_saved(store, backend, client, monkeypatch):
    """The app restarts its engine while the renewed sign-in is being saved on another thread,
    and the save takes as long as a store may take. The save ends only once the exit waits for
    it (having asked its stopper for time) or has gone ahead without it: no clock decides."""
    seed(store, backend)
    real, lock = store.save, threading.RLock()
    saving, go_on, left_with, asked_for_time = threading.Event(), threading.Event(), [], []

    class Rotating:
        """auth's lock, where a wait shorter than the save may take has given up."""

        def acquire(self, **limit):
            if lock.acquire(blocking=False):
                return True
            if limit.get("timeout", keystore.STORE_WRITE_LIMIT) < keystore.STORE_WRITE_LIMIT:
                return False
            asked_for_time.append(lifecycle._says_saving(os.getpid()))
            go_on.set()
            return lock.acquire()

        def __enter__(self):
            return lock.acquire()

        def __exit__(self, *exc):
            lock.release()

    def save(record):
        saving.set()
        assert go_on.wait(30)       # only a deadlock takes that long
        real(record)

    def ends(code):
        left_with.append(store.load()["refresh_token"])
        go_on.set()

    monkeypatch.setattr(store, "save", save)
    monkeypatch.setattr(lifecycle.atexit, "_run_exitfuncs", lambda: None)
    monkeypatch.setattr(os, "_exit", ends)
    monkeypatch.setattr(auth, "_rotating", Rotating(), raising=False)
    monkeypatch.setattr(auth, "on_rotation", lifecycle.say_saving)      # as serve() sets it
    renewal = threading.Thread(target=auth.refresh, args=(client, store), daemon=True)
    renewal.start()
    assert saving.wait(30)
    lifecycle.leave()
    renewal.join(30)
    assert left_with == ["cpr_2"] and asked_for_time == [True]
    assert not lifecycle._says_saving(os.getpid())


def test_a_pair_kept_in_memory_is_saved_as_the_daemon_exits(store, backend, client, monkeypatch):
    """The store refused the pair and works again by the time the daemon stops, while another
    refresh, which has the refresh lock, waits for its turn: the pair must not end with the
    process, and whoever stops the daemon must be told to wait. The rotation under way took
    80 of the exit's 100 seconds, and the lock is taken for a moment more: there is time."""
    seed(store, backend)
    replace, ends = refused("replace")
    monkeypatch.setattr(private_file, "replace", replace)
    with pytest.raises(AuthError):
        auth.refresh(client, store)
    ends()
    lock, real = threading.RLock(), store.save
    waits, asked_for_time, left_with, failed = threading.Event(), [], [], []
    late, clock = [0.0], time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: clock() + late[0])
    exiting, take, taken = threading.current_thread(), filelock.acquire, [True]

    def acquire(fd, **how):
        if threading.current_thread() is exiting and taken:
            taken.clear()
            raise BlockingIOError
        return take(fd, **how)

    monkeypatch.setattr(filelock, "acquire", acquire)
    let_go, said_then = filelock.release, []

    def release(fd):        # another daemon may say it is saving from here on
        if threading.current_thread() is exiting:
            said_then.append(lifecycle._says_saving(os.getpid()))
        let_go(fd)

    monkeypatch.setattr(filelock, "release", release)

    class Rotating:
        """auth's lock, which says when the other refresh waits for it."""

        def acquire(self, **limit):
            lock.acquire()
            other.start()
            assert waits.wait(30)
            late[0] = 80.0
            return True

        def release(self):
            lock.release()

        def __enter__(self):
            waits.set()
            return lock.acquire()

        def __exit__(self, *exc):
            lock.release()

    def refresh():
        try:
            auth.refresh(client, store)
        except AuthError as e:
            failed.append(e.revoked)

    def save(record):
        asked_for_time.append(lifecycle._says_saving(os.getpid()))
        real(record)

    other = threading.Thread(target=refresh, daemon=True)
    monkeypatch.setattr(store, "save", save)
    monkeypatch.setattr(credentials, "default_store", lambda *a: store)
    monkeypatch.setattr(lifecycle.atexit, "_run_exitfuncs", lambda: None)
    monkeypatch.setattr(os, "_exit", lambda code: left_with.append(store.load()["refresh_token"]))
    monkeypatch.setattr(auth, "_rotating", Rotating())
    monkeypatch.setattr(auth, "on_rotation", lifecycle.say_saving)      # as serve() sets it
    lifecycle.leave()
    assert left_with == ["cpr_2"] and asked_for_time == [True] and said_then == [False]
    other.join(30)
    assert failed == [False] and spent(backend) == ["cpr_1"]
    assert not lifecycle._says_saving(os.getpid())


def test_no_token_is_spent_unless_a_stop_would_wait_for_its_save(store, backend, client, monkeypatch):
    """The daemon's home can't be written, though the store and the refresh lock, kept
    elsewhere, can: whoever stops the daemon couldn't be told to wait. A pair already
    bought is saved all the same."""
    seed(store, backend)
    real, silent = lifecycle._write_private, [True]

    def write(path, text):
        if silent[0]:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(path, text)

    monkeypatch.setattr(lifecycle, "_write_private", write)
    monkeypatch.setattr(auth, "on_rotation", lifecycle.say_saving, raising=False)      # as serve() sets it
    with pytest.raises(AuthError) as e:
        auth.refresh(client, store)
    assert not e.value.revoked and spent(backend) == []
    silent[0] = False
    replace, ends = refused("replace")
    monkeypatch.setattr(private_file, "replace", replace)
    with pytest.raises(AuthError):
        auth.refresh(client, store)
    ends()
    silent[0] = True
    assert auth.refresh(client, store).plan == "pro"
    assert spent(backend) == ["cpr_1"] and store.load()["refresh_token"] == "cpr_2"


@pytest.mark.parametrize("denied, blind", [
    pytest.param((), (), id="none"),
    pytest.param(("daemon",), ("cli",), id="unreadable", marks=pytest.mark.variant(
        "the CLI may make a claim file but not open the folder: it can't see the daemon's claim, so must not spend")),
    pytest.param(("daemon", "cli"), (), id="both", marks=pytest.mark.variant(
        "neither may make a claim file: a folder lock only the ones that may write look at would miss this")),
    pytest.param(("daemon",), (), id="daemon", marks=pytest.mark.variant(
        "the holder has only the folder's lock: a CLI that makes its own claim file must look at that lock too")),
    pytest.param(("cli",), (), id="cli"),
])
def test_no_other_process_sends_the_token_whose_pair_is_not_saved_yet(
        store, backend, client, monkeypatch, denied, blind):
    """The daemon spent the token, can't save the pair and keeps it. A CLI that shares the
    store still reads the spent token: sending it would end the session for both. ``denied``:
    who may make no file beside the refresh lock, which is there already (a sandbox, a
    folder that is read-only). ``blind``: who may not open that folder, until the pair is saved."""
    if denied and private_file.WINDOWS:
        pytest.skip("Windows locks no folder: nothing is spent there")
    seed(store, backend)
    now, open_no_link = [""], private_file.open_no_link

    def open_as_allowed(path, flags, mode=0o600):
        if now[0] in denied and flags & os.O_CREAT and "spent-" in str(path):
            raise PermissionError(errno.EACCES, "Permission denied")
        if now[0] in blind and os.path.isdir(path):
            raise PermissionError(errno.EACCES, "Permission denied")
        return open_no_link(path, flags, mode)

    monkeypatch.setattr(private_file, "open_no_link", open_as_allowed)
    daemon, cli = [{"_unsaved": {}, "_claims": {}, "_unanswered": {}} for _ in range(2)]

    def running(process):
        now[0] = "cli" if process is cli else "daemon"
        for name, state in process.items():
            monkeypatch.setattr(auth, name, state, raising=False)

    replace, ends = refused("replace")
    monkeypatch.setattr(private_file, "replace", replace)
    running(daemon)
    with pytest.raises(AuthError):
        auth.refresh(client, store)
    ends()
    running(cli)
    with pytest.raises(AuthError) as e:
        auth.refresh(client, store, explicit=True)
    assert not e.value.revoked and spent(backend) == ["cpr_1"] and not backend.revoked
    running(daemon)
    assert auth.refresh(client, store).plan == "pro"
    running(cli)
    blind = ()
    assert auth.refresh(client, store, force=True).plan == "pro"
    assert spent(backend) == ["cpr_1", "cpr_2"] and not backend.revoked
    assert not list(auth.lock_path().parent.glob("spent-*"))
