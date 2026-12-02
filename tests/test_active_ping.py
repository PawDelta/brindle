import json
import os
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

from brindle import active_ping, cli, config, debuglog, login_shell_env, sidebar_follow
from brindle.daemon.app import build_app
from brindle.pro import auth

SEND_IN_BACKGROUND = active_ping.send_in_background     # the real dispatcher, before `ping` queues it
STDERR_IS_TERMINAL = getattr(cli, "_stderr_is_terminal", None)  # the real check, before `ping` stands in a terminal
WAIT = 5.0      # seconds a coordination step may take before the test fails there
HEADERS = {"Content-Type": "application/json", "User-Agent": "brindle"}


@pytest.fixture
def ping(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BRINDLE_NO_ACTIVE_PING")
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.delenv("BRINDLE_SIDEBAR_ROOT", raising=False)
    # A person at a terminal runs the commands (CliRunner's stderr is no terminal).
    monkeypatch.setattr(cli, "_stderr_is_terminal", lambda: True, raising=False)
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
    assert headers == HEADERS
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


def test_tool_and_internal_commands_never_show_the_notice_or_send(ping, monkeypatch):
    """Service starts, hooks, status lines and the other `_` commands, every
    daemon and privacy command: none is a person using brindle. The root and
    daemon callbacks run before a subcommand's --help is read, so --help
    reaches the real dispatch without running the command."""
    from brindle import mcp_server, redact
    from brindle.daemon import lifecycle

    monkeypatch.setattr(mcp_server, "main", lambda: None)
    monkeypatch.setattr(redact, "guard_std", lambda: None)
    monkeypatch.setattr(lifecycle, "serve", lambda **kwargs: None)
    monkeypatch.setattr(lifecycle, "leave", lambda code: None)

    tools = [*((args, {}) for args in (
        ("mcp",), ("mcp", "--check"), ("daemon",),
        *(("daemon", sub, "--help") for sub in ("status", "stop", "schema")),
        *((name, "--help") for name in ("_hook", "_statusline", "_after-launch", "_headless")),
        ("privacy", "status"), ("privacy", "on"))),
        # Public commands where brindle runs them: an agent's pane, the session sidebar.
        (("--version",), {"BRINDLE_AGENT_ID": "a-1"}),
        (("watch", "--help"), {sidebar_follow.SIDEBAR_ROOT_ENV: "a-root"})]

    def run(args, env):
        with monkeypatch.context() as context:
            for name, value in env.items():
                context.setenv(name, value)
            return ping.command(*args)

    for args, env in tools:
        assert active_ping.NOTICE not in run(args, env).stderr, args
        assert ping.app.get("/v1/active-ping").json()["notice_seen"] is False, args

    assert ping.command().stderr.strip() == active_ping.NOTICE
    ping.drain()
    assert len(ping.requests) == 1
    ping.clock.day += timedelta(days=1)       # a send is due again
    for args, env in tools:
        run(args, env)
    ping.drain()
    assert len(ping.requests) == 1


def test_privacy_setting_applies_to_queued_pings_and_both_clients(ping):
    route = "/v1/active-ping"
    ping.app.post(route, json={"notice_seen": True})
    ping.command()      # queues the day's send
    ping.command("privacy", "off")
    assert ping.app.get(route).json()["enabled"] is False
    assert config.user_settings()["active_ping"] is False
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.requests == []

    assert ping.app.post(route, json={"enabled": True}).json()["enabled"] is True
    ping.command()
    ping.drain()
    assert len(ping.requests) == 1


@pytest.mark.parametrize("stream", [
    "pipe",
    pytest.param("closed", marks=pytest.mark.variant("a closed stderr raises on isatty")),
    pytest.param("devnull", marks=pytest.mark.variant("the app's probe sent stderr to /dev/null")),
    pytest.param("none", marks=pytest.mark.variant("pythonw and detached starts have no sys.stderr")),
])
def test_only_a_terminal_can_take_the_notice(ping, monkeypatch, stream):
    """The app's setup probe (stderr piped or nulled) on a true first run: the
    notice isn't used up and nothing is sent, so a person still sees it."""
    monkeypatch.setattr(cli, "_stderr_is_terminal", STDERR_IS_TERMINAL)
    read = None
    if stream == "none":
        err = None
    elif stream == "pipe":
        read, write = os.pipe()
        err = os.fdopen(write, "w")
    else:
        err = open(os.devnull, "w")     # noqa: SIM115 - closed below, or by the test
        if stream == "closed":
            err.close()
    saved, sys.stderr = sys.stderr, err
    try:
        # Rejected by the check itself, not by an error the trigger swallows.
        assert STDERR_IS_TERMINAL() is False
        cli._active_ping_command()
    finally:
        sys.stderr = saved
        if err is not None:
            err.close()
        if read is not None:
            os.close(read)
    ping.drain()
    assert (active_ping.status()["notice_seen"], ping.requests) == (False, [])

    # The whole command, its stderr captured (not a terminal), likewise.
    assert active_ping.NOTICE not in ping.command().stderr
    ping.drain()
    assert (active_ping.status()["notice_seen"], ping.requests) == (False, [])


def _repo_config(folder, filename, settings):
    (folder / ".brindle").mkdir(parents=True, exist_ok=True)
    (folder / ".brindle" / filename).write_text(json.dumps(settings))


def _linked_worktree(tmp_path):
    """A linked worktree of a checkout whose own config turns the ping off."""
    main, tree = tmp_path / "main", tmp_path / "tree"
    gitdir = main / ".git" / "worktrees" / "tree"
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_text("../..\n")
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {gitdir}\n")
    _repo_config(main, "config.json", {"active_ping": False})
    return tree


@pytest.mark.parametrize("opt_out", [
    pytest.param(("env", "BRINDLE_AIRGAP", "1"), marks=pytest.mark.variant("environment air gap stops both clients")),
    pytest.param(("env", "BRINDLE_NO_ACTIVE_PING", "1"), marks=pytest.mark.variant("brindle environment opt-out")),
    pytest.param(("env", "DO_NOT_TRACK", "1"), marks=pytest.mark.variant("standard environment opt-out")),
    pytest.param(("env", "DO_NOT_TRACK", "true"), marks=pytest.mark.variant("DO_NOT_TRACK=true was not an opt-out")),
    pytest.param(("env", "DO_NOT_TRACK", "YES"), marks=pytest.mark.variant("DO_NOT_TRACK=yes, in any case")),
    pytest.param(("login shell", "DO_NOT_TRACK", "1"), marks=pytest.mark.variant(
        "the desktop daemon ignored an opt-out set in the person's shell profile")),
    pytest.param(("setting",), marks=pytest.mark.variant("brindle privacy off before the first command")),
    pytest.param(("repo", "config.json", {"airgap": True}), marks=pytest.mark.variant(
        "a checkout's air gap on a first run, before the notice")),
    pytest.param(("repo", "config.local.json", {"active_ping": False}), marks=pytest.mark.variant(
        "the local config's opt-out")),
    pytest.param(("worktree",), marks=pytest.mark.variant("a linked worktree inherits its main checkout's opt-out")),
])
def test_every_opt_out_holds_a_true_first_run_and_the_app(ping, monkeypatch, tmp_path, opt_out):
    route = "/v1/active-ping"
    kind, *what = opt_out
    if kind == "env":
        monkeypatch.setenv(*what)
    elif kind == "login shell":
        monkeypatch.setattr(login_shell_env, "_values", dict([what]))
    elif kind == "setting":
        config.set_user("active_ping", False)
    elif kind == "repo":
        (tmp_path / ".git").mkdir()
        _repo_config(tmp_path, *what)
    else:
        monkeypatch.chdir(_linked_worktree(tmp_path))
    assert active_ping.NOTICE not in ping.command().stderr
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
    [(_, _, _, body, headers)] = ping.requests
    payload = json.loads(body)
    assert payload.pop("staff") is True
    assert payload == {"install": config._read_json(active_ping._state_path())["install"]}
    assert headers == HEADERS       # the account's token went to /me only, never with the ping


def test_an_offline_staff_check_holds_off_helpers_for_an_hour(ping, monkeypatch):
    """Offline, the helper's /me fails: later commands don't start another
    helper (nor would one ask) until the back-off is over."""
    now = SimpleNamespace(t=1_000_000.0)
    monkeypatch.setattr(debuglog, "time", SimpleNamespace(time=lambda: now.t))
    monkeypatch.setattr(debuglog, "_staff", {})
    credentials = {"refresh_token": "r", "access_token": "a", "access_expires_at": now.t + 10 * 3600}
    online, asked, launched = [False], [], []

    def request(*args):
        asked.append(args)
        if not online[0]:
            raise auth.TransportError("offline")
        return 200, {"staff": False}

    monkeypatch.setattr(debuglog, "_account", lambda: (SimpleNamespace(load=lambda: dict(credentials)),
                                                       SimpleNamespace(request=request)))
    monkeypatch.setattr(cli, "_launch_active_ping", lambda: launched.append(1) or active_ping.send_if_due())

    ping.app.post("/v1/active-ping", json={"notice_seen": True})
    ping.command()
    assert (len(launched), len(asked), ping.requests) == (1, 1, [])
    monkeypatch.setattr(debuglog, "_staff", {})     # a new helper process: nothing in memory
    now.t += 3600 - 1
    ping.command()
    active_ping.send_if_due()       # nor does a helper already started ask
    assert (len(launched), len(asked), ping.requests) == (1, 1, [])

    online[0] = True
    now.t += 1      # an hour on
    ping.command()
    assert (len(launched), len(asked), len(ping.requests)) == (2, 2, 1)


@pytest.fixture
def signed_in(ping, monkeypatch):
    """A real login store (the file backend) and a backend that fails for
    account A, under a fake clock."""
    from brindle.pro import credentials

    now = SimpleNamespace(t=1_000_000.0)
    monkeypatch.setattr(debuglog, "time", SimpleNamespace(time=lambda: now.t))
    monkeypatch.setattr(debuglog, "_staff", {})
    store = credentials.FileStore()
    asked = []

    def request(method, url, form, headers):
        asked.append(url)
        if url.endswith("/token/refresh"):
            return 503, {"error": "temporarily_unavailable"}
        if headers.get("Authorization") == "Bearer a":
            raise auth.TransportError("offline")
        return 200, {"staff": False}

    monkeypatch.setattr(debuglog, "_account", lambda: (store, SimpleNamespace(request=request)))
    ping.app.post("/v1/active-ping", json={"notice_seen": True})

    def account(name, expires_in=3600.0):
        return {"refresh_token": f"r-{name}", "access_token": name, "access_expires_at": now.t + expires_in}

    return SimpleNamespace(store=store, asked=asked, account=account)


@pytest.mark.parametrize("change", [
    "signed out", pytest.param("another account", marks=pytest.mark.variant("a switch, not a sign-out"))])
def test_a_failed_staff_check_holds_off_only_its_own_account(ping, signed_in, change):
    signed_in.store.save(signed_in.account("a"))
    ping.command()
    ping.drain()
    assert (len(signed_in.asked), ping.requests) == (1, [])
    if change == "signed out":
        signed_in.store.delete()
    else:
        signed_in.store.save(signed_in.account("b"))
    ping.command()      # within the hour of A's failure
    ping.drain()
    assert len(ping.requests) == 1


def test_a_refresh_outage_is_not_a_non_staff_answer(ping, signed_in):
    """An expired access token and a 503 from /token/refresh: the install may
    be staff, so the day stays unclaimed and nothing is sent until it can tell."""
    signed_in.store.save(signed_in.account("staff", expires_in=-1))
    ping.command()
    ping.drain()
    assert [url.rsplit("/", 1)[1] for url in signed_in.asked] == ["refresh"]
    assert ping.requests == []
    assert "last_sent" not in config._read_json(active_ping._state_path())
    assert debuglog.staff_backing_off()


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
