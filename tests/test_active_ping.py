import json
import re
import stat
import time
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from brindle import active_ping, cli, config, debuglog
from brindle.daemon.app import build_app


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
            requests.append((self.host, method, path, json.loads(body), headers))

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


def test_cli_notice_and_app_share_one_ping_per_day(ping):
    route = "/v1/active-ping"
    assert ping.app.get(route).json()["notice_seen"] is False
    assert ping.app.post(route + "/send").is_success
    ping.drain()
    assert ping.requests == []

    assert ping.command().stderr.strip() == active_ping.NOTICE
    ping.drain()
    assert ping.requests == []
    assert ping.app.get(route).json()["notice_seen"] is True

    assert active_ping.NOTICE not in ping.command().stderr
    assert ping.app.post(route + "/send").is_success
    ping.drain()
    [(host, method, path, body, headers)] = ping.requests
    assert (host, method, path) == ("pro.example", "POST", "/api/brindle/v1/active")
    assert set(body) == {"install"}
    assert re.fullmatch(r"[0-9a-f]{32}", body["install"])
    assert headers == {"Content-Type": "application/json", "User-Agent": "brindle"}
    assert stat.S_IMODE(active_ping._state_path().stat().st_mode) == 0o600

    ping.clock.day += timedelta(days=1)
    assert ping.app.post(route + "/send").is_success
    ping.drain()
    assert ping.requests == [ping.requests[0]] * 2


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
    assert ping.requests == []
    ping.command()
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
    for args in starts:
        ping.command(*args)
    ping.drain()
    assert ping.requests == []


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
    "BRINDLE_AIRGAP",
    pytest.param("BRINDLE_NO_ACTIVE_PING", marks=pytest.mark.variant("brindle environment opt-out")),
    pytest.param("DO_NOT_TRACK", marks=pytest.mark.variant("standard environment opt-out")),
])
def test_environment_disables_cli_and_app(ping, monkeypatch, variable):
    route = "/v1/active-ping"
    ping.app.post(route, json={"notice_seen": True})
    monkeypatch.setenv(variable, "1")
    ping.command()
    ping.app.post(route + "/send")
    ping.drain()
    assert ping.app.get(route).json()["enabled"] is False
    assert ping.requests == []


def test_repo_airgap_applies_before_the_cli_loads_config(ping, tmp_path, monkeypatch):
    route = "/v1/active-ping"
    ping.app.post(route, json={"notice_seen": True})
    (tmp_path / ".brindle").mkdir()
    (tmp_path / ".brindle" / "config.json").write_text('{"airgap": true}')
    nested = tmp_path / "nested"
    nested.mkdir()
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


def test_staff_install_is_excluded_without_claiming_the_day(ping, monkeypatch):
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
    assert ping.requests == []

    credentials.clear()
    ping.app.post(route + "/send")
    ping.drain()
    assert len(ping.requests) == 1
