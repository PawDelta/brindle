"""What keeps the user count right: a send that never reached the server
doesn't use up the day, and a signed-in home isn't counted as not staff
before its staff answer was looked for."""

import json
import threading
from contextlib import contextmanager
from datetime import timedelta

import pytest

from brindle import active_ping, config, filelock, usage_events
from test_active_ping import WAIT, account, ping, seen  # noqa: F401 - fixtures


def _claimed_day():
    return config._read_json(active_ping._state_path()).get("last_sent")


@pytest.mark.parametrize("at, claimed", [
    ("connect", False),     # the lookup, the connection or TLS: nothing was written
    pytest.param("request", True, marks=pytest.mark.variant(
        "a write that fails part way may have reached the server: the flag must be set before it")),
    pytest.param("response", True, marks=pytest.mark.variant(
        "a request written whose answer is lost may already be counted")),
])
def test_only_a_send_that_could_not_have_written_its_request_gives_the_day_back(ping, at, claimed):
    ping.app.post("/v1/active-ping", json=seen())
    ping.command()
    ping.drain()
    before = _claimed_day()
    ping.clock.day += timedelta(days=1)

    def fail():
        del ping.hooks[at]
        raise ConnectionError("failed")

    ping.hooks[at] = fail
    ping.command()
    ping.drain()
    assert _claimed_day() == (ping.clock.day.isoformat() if claimed else before)
    sent = len(ping.requests)
    ping.command()
    ping.drain()
    assert len(ping.requests) - sent == (0 if claimed else 1)


def test_nothing_goes_as_not_staff_before_the_staff_answer_is_looked_for(ping, account):
    """A throwaway home on a staff machine shares its sign-in: until a
    trigger looked the answer up, the ping, a setup step and a usage batch
    all wait, claiming nothing and asking nothing."""
    ping.clock.seconds = 12 * 3600.0        # the local and UTC days agree
    ping.command()                          # signed out: pinged, not staff
    ping.drain()
    usage_events.count("worker_started")
    before = _claimed_day()
    ping.requests.clear()
    ping.clock.day += timedelta(days=1)
    account.sign_in("s1")
    active_ping.record_funnel("signed_in")
    ping.clock.seconds += 3600.0            # the step's own random while is over

    active_ping.send_if_due()               # sends ahead of any lookup: a command's, the app's
    active_ping.send_if_due(app=True)
    assert (ping.requests, account.asked, _claimed_day()) == ([], [], before)

    ping.command()                          # its trigger looks, then sends
    ping.drain()
    active_ping.send_if_due(app=True)       # the setup step goes with the app
    assert account.asked == ["me"]
    sent = {path.rsplit("/", 1)[1]: json.loads(body).get("staff") for _, _, path, body, _ in ping.requests}
    assert sent == {"active": True, "funnel": True, "usage": True}


@pytest.mark.parametrize("fails", [
    "deadline",     # ran out after the new day was saved
    pytest.param("state write", marks=pytest.mark.variant(
        "the new day never reached the disk: the one claimed before midnight is what to give back")),
])
def test_a_send_that_fails_before_the_write_gives_back_the_day_on_disk(ping, monkeypatch, fails):
    """It fails between the last check and the write, the connection having
    crossed midnight: nothing was written, so neither a day nor the install's
    first send stays taken."""
    ping.app.post("/v1/active-ping", json=seen())
    bound, make_body, replace = active_ping._bound, active_ping._ping_body, config._replace_json

    def cross_midnight():
        del ping.hooks["connect"]
        ping.clock.day += timedelta(days=1)

    def expired(client):
        monkeypatch.setattr(active_ping, "_bound", bound)
        raise TimeoutError("past the request's deadline")

    def full(*args, **kwargs):
        monkeypatch.setattr(config, "_replace_json", replace)
        raise OSError("no space left")

    def last_checks(*args):         # connected: it fails from here
        if fails == "deadline":
            monkeypatch.setattr(active_ping, "_bound", expired)
        else:
            monkeypatch.setattr(config, "_replace_json", full)
        monkeypatch.setattr(active_ping, "_ping_body", make_body)
        return make_body(*args)

    ping.hooks["connect"] = cross_midnight
    monkeypatch.setattr(active_ping, "_ping_body", last_checks)
    ping.command()
    ping.drain()
    assert (ping.requests, _claimed_day()) == ([], None)

    ping.clock.day += timedelta(days=1)
    ping.command()
    ping.drain()
    assert json.loads(ping.requests[0][3])["new"] is True


@pytest.mark.variant("with no ping due, the steps and batches alone must still notice the sign-out")
def test_a_sign_out_since_the_trigger_looked_holds_nothing_back(ping, account):
    """The ping has gone for the day, and then the person signs out: what
    else waits goes, without staff, not held for a trigger to look again."""
    account.sign_in("s1")
    ping.command()
    ping.app.post("/v1/active-ping/send")
    ping.drain()
    ping.requests.clear()
    account.sign_out()
    active_ping.record_funnel("signed_in")
    ping.clock.seconds += 3600.0

    active_ping.send_if_due(app=True)
    sent = [(path.rsplit("/", 1)[1], json.loads(body).get("staff")) for _, _, path, body, _ in ping.requests]
    assert sent == [("funnel", None)]


def test_overlapping_triggers_make_one_lookup(ping, account, monkeypatch):
    """A command's helper and the daemon look at once: the second waits for
    the first's lookup and makes none of its own."""
    account.sign_in("s1")
    reached = threading.Event()     # the second trigger waits for the first, or ran to its end
    locked = filelock.locked

    def second():
        try:
            active_ping._ask_staff(True)
        finally:
            reached.set()

    other = threading.Thread(target=second)

    @contextmanager
    def watched(path, **how):
        if threading.current_thread() is other and path == active_ping._staff_ask_path():
            try:
                with locked(path, blocking=False):
                    pass
            except BlockingIOError:
                reached.set()
        with locked(path, **how) as fd:
            yield fd

    def answer():
        if other.ident is None:
            other.start()
            assert reached.wait(WAIT)
        return 200, {"staff": True}

    monkeypatch.setattr(filelock, "locked", watched)
    account.me["reply"] = answer
    active_ping._ask_staff(False)
    other.join(WAIT)
    assert account.asked == ["me"]


def test_a_notice_accepted_during_the_wait_still_gets_the_lookup_and_a_while_of_its_own(ping, account, monkeypatch):
    """A trigger started before the notice can't look anything up yet. Once
    accepted it looks, and its send doesn't go right beside that call."""
    config._replace_json(active_ping._state_path(), {})      # no notice seen yet,
    active_ping._person_path().unlink()                      # on this install or another
    account.sign_in("s1")
    monkeypatch.setattr(active_ping, "_delay", lambda app: 100.0)
    asked_at, sent_at = [], []

    def answer():
        asked_at.append(ping.clock.now())
        return 200, {"staff": True}

    account.me["reply"] = answer
    ping.hooks["request"] = lambda: sent_at.append(ping.clock.now())
    wait, accepted = active_ping._wait_to_send, []

    def accept_then_wait(app):
        if not accepted:
            accepted.append(ping.app.post("/v1/active-ping", json=seen()))
        wait(app)

    monkeypatch.setattr(active_ping, "_wait_to_send", accept_then_wait)
    active_ping.send_later()
    assert [json.loads(body).get("staff") for *_, body, _ in ping.requests] == [True]
    assert sent_at[0] - asked_at[0] >= 100.0


@pytest.mark.variant("an expired sign-in whose refresh fails never reaches /me, and must not hold the ping")
def test_a_lookup_that_cannot_ask_still_lets_the_ping_go(ping, account):
    account.sign_in("s1", expires_in=-60.0)
    ping.command()
    ping.drain()
    assert account.asked == ["refresh"]
    assert ["staff" in json.loads(body) for *_, body, _ in ping.requests] == [False]
