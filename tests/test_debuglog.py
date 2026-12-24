"""Debug logs: only a staff account turns them on, entries are scrubbed, and
the uploader posts what was written."""

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_daemon_actions import _send

from brindle import active_ping, debuglog
from brindle.pro import auth


class _Server:
    """A fake backend and credential store; ``me`` and ``creds`` can change mid-test."""

    def __init__(self, me: dict):
        self.me, self.posted, self.tokens = me, [], []
        self.by_token, self.asked = {}, []      # /me answers for particular tokens; each /me asked
        self.creds = {"refresh_token": "r-a", "access_token": "a", "access_expires_at": time.time() + 3600,
                      "base_url": "https://brindle.test/v1", "signin": "sign-in-a"}
        self.refresh_refused = False
        self.me_status = 200
        self.upload_status = 202

    def load(self):
        return dict(self.creds)

    def save(self, creds):
        self.creds = dict(creds)

    def delete(self):
        self.creds.clear()

    def request(self, method, url, form, headers):
        if url.endswith("/me"):
            self.asked.append((url, headers.get("Authorization")))
            return self.me_status, self.by_token.get(headers.get("Authorization"), self.me)
        if url.endswith("/token/refresh"):
            if self.refresh_refused:
                return 400, {"error": "invalid_grant"}
            new = form["refresh_token"] + "2"
            return 200, {"access_token": new.removeprefix("r-"), "refresh_token": new, "expires_in": 900}
        self.posted.append((url, dict(form)))
        self.tokens.append(headers.get("Authorization"))
        client = form["client"]
        fields = ("install_id", "app_version", "engine_version", "os")
        if not all(isinstance(client.get(field), str) and len(client[field]) <= 64 for field in fields):
            return 422, {"error": "invalid client metadata"}
        return self.upload_status, {"error": "private response content"} if self.upload_status >= 400 else {}


@pytest.fixture
def server(monkeypatch):
    def make(me: dict) -> _Server:
        s = _Server(me)
        monkeypatch.setenv("BRINDLE_PRO_BASE_URL", s.creds["base_url"])
        with auth.refresh_lock():
            auth._note_signin()
        monkeypatch.setattr(debuglog, "_account", lambda: (s, s))
        monkeypatch.setattr(debuglog, "_staff", {})
        monkeypatch.setattr(debuglog, "_app_version", None)
        monkeypatch.setattr(debuglog, "_upload_refusals", set(), raising=False)
        return s
    return make


def test_debuglog_staff_entry_is_scrubbed_and_uploaded(server):
    s = server({"sub": "u1", "staff": True})
    assert _send("PUT", "/v1/debug", {"enabled": True}) == (200, {"enabled": True, "staff": True})
    secrets = ["sk-ant-" + "x" * 30, "opaque-access-123456789", "example-password-123456789",
               "opaque-bearer-123456789"]

    assert debuglog.record("sidebar", "error", f"draw failed in {Path.home()}/proj",
                           {"env": f"key {secrets[0]}", "access_token": secrets[1], "password": secrets[2],
                            "headers": {"Authorization": f"Bearer {secrets[3]}"},
                            "said": f"sent Bearer {secrets[3]}"})
    (line,) = debuglog.log_path().read_text().splitlines()
    assert str(Path.home()) not in line and "~/proj" in line

    assert debuglog.upload_once() == 1
    ((url, body),) = s.posted
    assert url == "https://brindle.test/v1/debug/logs"
    assert body["entries"] == [json.loads(line)] and body["client"]["install_id"]
    assert not any(x in line or x in json.dumps(body) for x in secrets)
    assert debuglog.upload_once() == 0      # nothing new since


def test_debuglog_refusal_warns_once_and_preserves_the_batch(server, caplog):
    s = server({"staff": True})
    assert _send("PUT", "/v1/debug", {"enabled": True})[0] == 200
    version = "0.6.23+release.42.0123456789ab"
    assert _send("POST", "/v1/debug/log", {"source": "app", "message": "pane stalled", "app_version": version}) == (
        200, {"recorded": True},
    )

    s.upload_status = 422
    assert debuglog.upload_once() == debuglog.upload_once() == 0
    warnings = [r.getMessage() for r in caplog.records if r.name == debuglog.__name__]
    assert len(warnings) == 1 and "422" in warnings[0] and "private response content" not in warnings[0]

    s.upload_status = 202
    assert debuglog.upload_once() == 1
    assert s.posted[-1][1]["client"]["app_version"] == version
    assert debuglog.upload_once() == 0


def test_debuglog_keeps_recording_during_staff_check_outage(server):
    s = server({"staff": True})
    assert _send("GET", "/v1/debug")[1]["enabled"] is True
    assert debuglog.record("daemon", "info", "before the outage")
    s.me_status = 503

    assert debuglog.upload_once() == 0 and not s.posted
    assert debuglog.record("daemon", "info", "during the outage")
    assert _send("GET", "/v1/debug?fresh=1")[1]["staff"] is False
    assert debuglog.record("daemon", "info", "after the fresh check failed")
    assert debuglog.cached_staff() is True

    s.me_status = 200
    assert debuglog.upload_once() == 3


@pytest.mark.variant("The daemon must learn staff without Settings being opened")
def test_debuglog_daemon_learns_staff_without_a_settings_request(server, monkeypatch):
    s = server({"staff": True})
    uploader = debuglog.Uploader()
    monkeypatch.setattr(uploader._stop, "wait", lambda _: True)
    uploader._run()

    assert debuglog.record("daemon", "info", "terminal daemon")
    assert debuglog.upload_once() == 1
    assert len(s.posted) == 1
    version = "0.6.23-rc.2"
    assert _send("GET", f"/v1/debug?app_version={version}")[1]["enabled"] is True
    assert debuglog.record("daemon", "info", "desktop connected")
    assert debuglog.upload_once() == 1
    assert s.posted[-1][1]["client"]["app_version"] == version


def test_debuglog_daemon_rechecks_a_non_staff_account_for_promotion(server, monkeypatch):
    s = server({"staff": False})
    now = time.time()
    monkeypatch.setattr(debuglog, "time", SimpleNamespace(time=lambda: now))
    uploader = debuglog.Uploader()
    monkeypatch.setattr(uploader._stop, "wait", lambda _: True)
    uploader._run()
    assert not debuglog.record("daemon", "info", "before promotion")

    s.me["staff"] = True
    now += debuglog.STAFF_TTL_S
    uploader._run()     # nearly every account isn't staff: not asked again on each pass
    assert not debuglog.record("daemon", "info", "not asked again yet")

    now += debuglog.NOT_STAFF_RECHECK_S
    uploader._run()
    assert debuglog.record("daemon", "info", "after promotion")


@pytest.mark.variant("A saved off switch must outlast the staff default")
def test_debuglog_staff_default_and_saved_off(server, monkeypatch):
    s = server({"sub": "u1", "staff": True})
    assert not debuglog.record("sidebar", "info", "before staff is known")
    assert _send("GET", "/v1/debug") == (200, {"enabled": True, "staff": True})
    with monkeypatch.context() as patch:
        def no_credentials():
            pytest.fail("recording must use the on-disk staff answer")

        patch.setattr(debuglog, "_account", no_credentials)
        assert debuglog.record("sidebar", "info", "staff default")

    assert _send("PUT", "/v1/debug", {"enabled": False}) == (200, {"enabled": False, "staff": True})
    debuglog._staff.clear()  # another process
    assert not debuglog.record("sidebar", "info", "saved off")
    assert debuglog.upload_once() == 0 and not s.posted
    assert _send("GET", "/v1/debug") == (200, {"enabled": False, "staff": True})


def test_debuglog_account_switch_to_non_staff_stops_uploads(server):
    s = server({"sub": "u1", "staff": True})
    assert _send("GET", "/v1/debug")[1]["staff"] is True
    assert debuglog.record("app", "info", "before the switch")
    s.me = {"sub": "u2"}
    s.creds.update(signin="sign-in-b", refresh_token="r-b")
    auth._note_signin()
    assert not debuglog.record("app", "info", "before the new account is checked")

    assert _send("GET", "/v1/debug") == (200, {"enabled": False, "staff": False})
    assert _send("PUT", "/v1/debug", {"enabled": True})[0] == 403       # a non-staff account can't turn it on
    assert debuglog.upload_once() == 0 and s.posted == []
    assert not debuglog.record("app", "info", "non-staff")

    s.me["staff"] = True
    assert _send("GET", "/v1/debug?fresh=1") == (200, {"enabled": True, "staff": True})


@pytest.mark.parametrize("revocation", [
    pytest.param("staff", marks=pytest.mark.variant("a saved denial must win over a stale ping copy of the grant")),
    pytest.param("write-fails", marks=pytest.mark.variant("a failed staff answer write leaves the saved grant stale")),
    pytest.param("remove-fails", marks=pytest.mark.variant("denial still applies locally when the grant cannot be removed")),
    pytest.param("sign-in", marks=pytest.mark.variant("revoked refresh credentials invalidate the sign-in marker")),
])
def test_debuglog_upload_stops_recording_after_revocation(server, monkeypatch, revocation):
    s = server({"staff": True})
    assert _send("GET", "/v1/debug")[1]["staff"] is True
    assert debuglog.record("daemon", "info", "before revocation")
    if revocation == "sign-in":
        s.creds["access_expires_at"] = 0
        s.refresh_refused = True
    else:
        s.me["staff"] = False

    recording_during_write = []
    write_fails = revocation in ("write-fails", "remove-fails")
    with monkeypatch.context() as patch:
        # A busy active-ping state lock leaves its copy stale.
        patch.setattr(active_ping, "note_staff", lambda *args, **kwargs: None)
        if write_fails:
            replace_json = debuglog.config._replace_json

            def fail_staff_write(path, value):
                if path == debuglog._staff_answer_path() and not s.me["staff"]:
                    recording_during_write.append(debuglog.enabled())
                    raise OSError("staff answer write failed")
                replace_json(path, value)

            patch.setattr(debuglog.config, "_replace_json", fail_staff_write)
        if revocation == "remove-fails":
            unlink = Path.unlink

            def fail_staff_removal(path, *args, **kwargs):
                if path == debuglog._staff_answer_path():
                    raise OSError("staff answer removal failed")
                return unlink(path, *args, **kwargs)

            patch.setattr(Path, "unlink", fail_staff_removal)
        assert debuglog.upload_once() == 0 and not s.posted
        assert not debuglog.record("daemon", "info", "after revocation")
        if write_fails:
            assert recording_during_write and not any(recording_during_write)
            # A fresh process sees only the saved answer.
            with monkeypatch.context() as fresh_process:
                fresh_process.setattr(debuglog, "_staff_denied", set())
                assert debuglog.enabled() is (revocation == "remove-fails")
        if revocation != "sign-in":
            s.me["staff"] = True
            assert _send("GET", "/v1/debug?fresh=1")[1]["enabled"] is True
            assert debuglog.record("daemon", "info", "after staff access is restored")
    if revocation == "sign-in":
        assert not s.creds


@pytest.mark.variant("The off switch can land while an upload is starting")
def test_debuglog_toggle_off_during_upload_keeps_the_batch_pending(server, monkeypatch):
    s = server({"staff": True})
    assert _send("GET", "/v1/debug")[1]["staff"] is True
    assert debuglog.record("daemon", "info", "pending entry")
    pending = debuglog._pending

    def turn_off_then_read():
        assert _send("PUT", "/v1/debug", {"enabled": False})[1]["enabled"] is False
        return pending()

    with monkeypatch.context() as patch:
        patch.setattr(debuglog, "_pending", turn_off_then_read)
        assert debuglog.upload_once() == 0 and not s.posted

    assert _send("PUT", "/v1/debug", {"enabled": True})[1]["enabled"] is True
    assert debuglog.upload_once() == 1


@pytest.mark.variant("Same-account staff revocation must not reuse a cached authorization during app installation")
def test_debuglog_fresh_staff_check_sees_a_revocation_the_cache_hides(server):
    s = server({"sub": "u1", "staff": True})
    assert _send("GET", "/v1/debug")[1]["staff"] is True
    s.me = {"sub": "u1", "staff": False}        # revoked on the backend, the same account
    assert _send("GET", "/v1/debug")[1]["staff"] is True        # still cached
    # The app asks fresh right before installing an update: the backend's answer, now.
    assert _send("GET", "/v1/debug?fresh=1")[1]["staff"] is False
    assert not debuglog.record("app", "info", "after staff revocation")
    assert len(s.asked) == 2


def test_debuglog_switch_mid_check_or_upload_uses_the_snapshot_account(server, monkeypatch):
    s = server({"sub": "u1", "staff": True})
    s.by_token["Bearer b"] = {"sub": "u2"}      # B is not staff
    a = dict(s.creds)
    b = {**a, "refresh_token": "r-b", "access_token": "b", "base_url": "https://other.test/v1",
         "signin": "sign-in-b"}
    real_snapshot, real_pending = debuglog._snapshot, debuglog._pending

    def snapshot_then_switch():         # B signs in on another backend right after the read
        got = real_snapshot()
        s.creds = dict(b)
        auth._note_signin()
        return got

    monkeypatch.setattr(debuglog, "_snapshot", snapshot_then_switch)
    # A's successful answer must not make Settings show the switch for B.
    assert _send("GET", "/v1/debug?fresh=1") == (200, {"enabled": False, "staff": False})
    monkeypatch.setattr(debuglog, "_snapshot", real_snapshot)
    assert debuglog.staff() is False        # A's cached answer isn't B's
    assert s.asked == [("https://brindle.test/v1/me", "Bearer a"), ("https://other.test/v1/me", "Bearer b")]

    s.creds = dict(a)
    auth._note_signin()
    assert debuglog.staff(refresh=True) is True
    s.creds["access_expires_at"] = 0
    assert debuglog.record("app", "info", "private")

    def pending_then_switch():
        got = real_pending()
        s.creds = dict(b)
        auth._note_signin()
        return got

    monkeypatch.setattr(debuglog, "_pending", pending_then_switch)
    assert debuglog.upload_once() == 1
    # Posted as A (checked, refreshed from A's snapshot) to A's backend, never as B or to B's backend.
    assert s.tokens == ["Bearer a2"] and s.posted[0][0] == "https://brindle.test/v1/debug/logs"


def test_debuglog_rotation_keeps_pending_entries(server, monkeypatch):
    s = server({"sub": "u1", "staff": True})
    assert _send("PUT", "/v1/debug", {"enabled": True})[0] == 200
    debuglog.record("app", "info", "a")
    size = debuglog.log_path().stat().st_size
    assert debuglog.upload_once() == 1
    # b fits; c rotates [a, b] away, and the new file is as large as the old cursor.
    monkeypatch.setattr(debuglog, "MAX_BYTES", size * 5 // 2)
    debuglog.record("app", "info", "b")
    debuglog.record("app", "info", "c")
    assert debuglog.rotated_path().exists()

    assert debuglog.upload_once() == 2
    assert [e["message"] for e in s.posted[-1][1]["entries"]] == ["b", "c"]
    assert debuglog.upload_once() == 0
