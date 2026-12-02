import json
import re
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from brindle import active_ping, cli, config, debuglog
from brindle.daemon.app import build_app

SEND_IN_BACKGROUND = active_ping.send_in_background     # the real dispatcher, before `ping` queues it
WAIT = 5.0      # seconds a coordination step may take before the test fails there


@pytest.fixture
def ping(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRINDLE_NO_ACTIVE_PING")
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.setenv("BRINDLE_PRO_BASE_URL", "https://pro.example/api/brindle/v1")
    monkeypatch.setenv("BRINDLE_PRO_TOKEN", "unrelated-account-token")

    clock = SimpleNamespace(day=date(2026, 11, 28))
    monkeypatch.setattr(active_ping, "date", SimpleNamespace(today=lambda: clock.day))
    requests = []
    jobs = []

    class Connection:
        def __init__(self, host, port, **kwargs):
            self.host = host

        def request(self, method, path, body, headers):
            requests.append((self.host, method, path, body, headers))

        def getresponse(self):
            return self

        def close(self):
            pass

    monkeypatch.setattr(active_ping.http.client, "HTTPSConnection", Connection)

    def queue():
        jobs.append(active_ping.send_if_due)

    monkeypatch.setattr(cli, "_launch_active_ping", queue)
    monkeypatch.setattr(active_ping, "send_in_background", queue)
    app = TestClient(build_app("token"), headers={"Authorization": "Bearer token"})

    def command(*args):
        result = CliRunner().invoke(cli.app, args or ("--version",))
        assert result.exit_code == 0, result.exception
        return result

    def drain():
        while jobs:
            jobs.pop(0)()

    return SimpleNamespace(app=app, command=command, drain=drain, requests=requests, clock=clock)


@pytest.mark.variant("CLI and app must share one daily claim that rolls over, with only the id in the body")
def test_cli_first_run_and_app_share_one_ping_per_day(ping, monkeypatch):
    route = "/v1/active-ping"
    assert ping.app.get(route).json()["notice_seen"] is False
    assert ping.app.post(route + "/send").is_success
    ping.drain()
    assert ping.requests == []

    # Let the helper send as soon as it is launched to check the notice
    # has already been saved and the state lock released.
    with monkeypatch.context() as launch:
        launch.setattr(cli, "_launch_active_ping", active_ping.send_if_due)
        ping.command()
    assert ping.app.get(route).json()["notice_seen"] is True
    [(host, method, path, body, headers)] = ping.requests
    assert (host, method, path) == ("pro.example", "POST", "/api/brindle/v1/active")
    install = json.loads(body)["install"]
    assert re.fullmatch(r"[0-9a-f]{32}", install)
    assert body == f'{{"install": "{install}"}}'
    assert headers == {"Content-Type": "application/json", "User-Agent": "brindle"}
    assert stat.S_IMODE(active_ping._state_path().stat().st_mode) == 0o600

    assert active_ping.NOTICE not in ping.command().stderr
    assert ping.app.post(route + "/send").is_success
    ping.drain()
    assert len(ping.requests) == 1

    ping.clock.day += timedelta(days=1)
    assert ping.app.post(route + "/send").is_success
    ping.drain()
    assert ping.requests == [ping.requests[0]] * 2


@pytest.mark.variant("a policy bump must hold sends until the new notice is shown")
def test_new_policy_notice_holds_sends(ping, monkeypatch):
    route = "/v1/active-ping"
    assert ping.app.post(route, json={"notice_seen": True}).json()["notice_seen"] is True
    monkeypatch.setattr(active_ping, "POLICY_VERSION", "2026-12-01")
    assert ping.app.get(route).json()["notice_seen"] is False
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.requests == []
    assert ping.command().stderr.strip() == active_ping.NOTICE
    ping.drain()
    assert len(ping.requests) == 1


def test_service_startup_does_not_mark_the_cli_notice_seen(ping, monkeypatch):
    from brindle import mcp_server, redact
    from brindle.daemon import lifecycle

    monkeypatch.setattr(mcp_server, "main", lambda: None)
    monkeypatch.setattr(redact, "guard_std", lambda: None)
    monkeypatch.setattr(lifecycle, "serve", lambda **kwargs: None)
    monkeypatch.setattr(lifecycle, "leave", lambda code: None)

    starts = (("mcp",), ("mcp", "--check"), ("daemon",))
    for args in starts:
        result = ping.command(*args)
        assert active_ping.NOTICE not in result.stderr
        assert ping.app.get("/v1/active-ping").json()["notice_seen"] is False

    assert ping.command().stderr.strip() == active_ping.NOTICE
    ping.drain()
    assert len(ping.requests) == 1
    ping.clock.day += timedelta(days=1)
    for args in starts:
        ping.command(*args)
    ping.drain()
    assert len(ping.requests) == 1


def test_privacy_setting_applies_to_queued_pings_and_both_clients(ping):
    route = "/v1/active-ping"
    ping.app.post(route, json={"notice_seen": True})
    ping.command()
    ping.command("privacy", "off")
    assert ping.app.get(route).json()["enabled"] is False
    assert config.user_settings()["active_ping"] is False
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.requests == []

    assert ping.app.post(route, json={"enabled": True}).json()["enabled"] is True
    ping.command("privacy", "status")
    ping.drain()
    assert len(ping.requests) == 1


@pytest.mark.parametrize("variable", [
    pytest.param("BRINDLE_AIRGAP", marks=pytest.mark.variant("environment air gap stops both clients")),
    pytest.param("BRINDLE_NO_ACTIVE_PING", marks=pytest.mark.variant("brindle environment opt-out")),
    pytest.param("DO_NOT_TRACK", marks=pytest.mark.variant("standard environment opt-out")),
])
def test_environment_disables_cli_first_run_and_app(ping, monkeypatch, variable):
    route = "/v1/active-ping"
    monkeypatch.setenv(variable, "1")
    ping.command()
    ping.drain()
    assert ping.requests == []
    assert ping.app.get(route).json()["notice_seen"] is False

    ping.app.post(route, json={"notice_seen": True})
    ping.command()
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.app.get(route).json()["enabled"] is False
    assert ping.requests == []


@pytest.mark.parametrize("nested_config", [
    pytest.param(False, marks=pytest.mark.variant("air gap read from an ordinary subdirectory")), pytest.param(True, marks=pytest.mark.variant("a nested .brindle hid the checkout's air gap"))])
def test_repo_airgap_applies_before_the_cli_loads_config(ping, tmp_path, monkeypatch, nested_config):
    route = "/v1/active-ping"
    ping.app.post(route, json={"notice_seen": True})
    (tmp_path / ".git").mkdir()
    (tmp_path / ".brindle").mkdir()
    (tmp_path / ".brindle" / "config.json").write_text('{"airgap": true}')
    nested = tmp_path / "nested"
    nested.mkdir()
    if nested_config:   # a subfolder's own .brindle can't hide the checkout's air gap
        (nested / ".brindle").mkdir()
        (nested / ".brindle" / "config.json").write_text("{}")
    monkeypatch.chdir(nested)
    ping.command()
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.requests == []


def test_app_send_leaves_a_contended_claim_to_the_lock_holder(ping):
    route = "/v1/active-ping"
    ping.app.post(route, json={"notice_seen": True})
    with active_ping._locked(active_ping._state_path()):
        ping.app.post(route + "/send")
        ping.drain()
        assert ping.requests == []
    ping.command()
    ping.drain()
    assert len(ping.requests) == 1


def test_a_send_in_flight_holds_off_another_trigger(ping, monkeypatch):
    """The app asks again while a send is still looking up the account: the
    second request's thread neither repeats the lookup nor sends."""
    route = "/v1/active-ping"
    ping.app.post(route, json={"notice_seen": True})
    monkeypatch.setattr(active_ping, "send_in_background", SEND_IN_BACKGROUND)
    looking_up, release, lookups = threading.Event(), threading.Event(), []

    def staff(refresh=False):
        lookups.append(threading.current_thread())
        if len(lookups) == 1:       # the first send holds here, mid-lookup
            looking_up.set()
            release.wait()
        return False

    monkeypatch.setattr(debuglog, "staff", staff)

    def sends():
        return [t for t in threading.enumerate() if t.name == "brindle-active-ping"]

    try:
        ping.app.post(route + "/send")
        assert looking_up.wait(WAIT), "the first send never reached its lookup"
        [first] = sends()
        ping.app.post(route + "/send")
        for thread in sends():
            if thread is not first:
                thread.join(WAIT)
                assert not thread.is_alive(), "the second trigger waited on the send in flight"
        assert lookups == [first]
    finally:
        release.set()
    first.join(WAIT)
    assert not first.is_alive()
    assert len(ping.requests) == 1


@pytest.mark.parametrize("meanwhile", [pytest.param("sent", marks=pytest.mark.variant("a competing daily claim between read and lock")), pytest.param("opted out", marks=pytest.mark.variant(
    "an opt-out made after the first read still stops the lookup"))])
def test_a_trigger_that_read_before_another_sent_rechecks_under_the_send(ping, monkeypatch, meanwhile):
    """A helper reads that the day is due, then gets the send only after
    another helper sent (or the person opted out): it stops before looking
    up the account."""
    route = "/v1/active-ping"
    ping.app.post(route, json={"notice_seen": True})
    lookups, injected = [], []
    monkeypatch.setattr(debuglog, "staff", lambda refresh=False: lookups.append(1) or False)
    locked = active_ping._locked

    @contextmanager
    def late(path, **kwargs):
        if path.name == "active-ping-send.json":    # between this trigger's first read and its send
            if meanwhile == "sent":
                state = config._read_json(active_ping._state_path())
                config._replace_json(active_ping._state_path(),
                                     {**state, "install": "0" * 32, "last_sent": ping.clock.day.isoformat()})
            else:
                active_ping.update(enabled=False)
            injected.append(meanwhile)
        with locked(path, **kwargs):
            yield

    monkeypatch.setattr(active_ping, "_locked", late)
    active_ping.send_if_due()
    assert injected == [meanwhile]      # the trigger did get past its first read
    assert (lookups, ping.requests) == ([], [])


@pytest.mark.variant("the packaged child must keep interpreter isolation and bytecode suppression")
def test_the_cli_helper_keeps_the_launchers_isolation(tmp_path):
    """The packaged launcher runs Python with -I -B; the helper a command
    starts must too, or PYTHONPATH and sitecustomize reach it."""
    parent = "\n".join([
        "import subprocess",
        "from brindle import cli",
        "popen, argv = subprocess.Popen, []",
        "subprocess.Popen = lambda args, **kwargs: argv.extend(args)",
        "cli._launch_active_ping()",
        "subprocess.Popen = popen",
        "probe = argv[:argv.index('-m')] + ['-c', 'import sys; print(sys.flags.isolated, sys.flags.dont_write_bytecode)']",
        "print(subprocess.run(probe, capture_output=True, text=True).stdout)",
    ])
    launched = subprocess.run([sys.executable, "-I", "-B", "-c", parent], capture_output=True, text=True, cwd=tmp_path)
    assert launched.stdout.split() == ["1", "1"], launched.stderr


def test_staff_install_posts_staff_flag(ping, monkeypatch):
    route = "/v1/active-ping"
    credentials = {"refresh_token": "staff-refresh", "access_token": "staff-access",
                   "access_expires_at": time.time() + 3600}
    store = SimpleNamespace(load=lambda: dict(credentials))
    transport = SimpleNamespace(request=lambda *args: (200, {"staff": True}))
    monkeypatch.setattr(debuglog, "_account", lambda: (store, transport))
    monkeypatch.setattr(debuglog, "_staff", {})

    ping.app.post(route, json={"notice_seen": True})
    ping.command()
    ping.app.post(route + "/send")
    ping.drain()
    [(_, _, _, body, _)] = ping.requests
    payload = json.loads(body)
    assert payload.pop("staff") is True
    assert payload == {"install": config._read_json(active_ping._state_path())["install"]}


@pytest.mark.variant("an unknown staff status must not claim the day or send as a non-staff install")
def test_unknown_staff_status_leaves_the_day_unclaimed(ping, monkeypatch):
    monkeypatch.setattr(debuglog, "staff", lambda: None)
    ping.command()
    ping.drain()
    assert ping.requests == []

    monkeypatch.setattr(debuglog, "staff", lambda: False)
    ping.command()
    ping.drain()
    assert len(ping.requests) == 1
