"""scripts/team_chat_remote.py, the journey's ``--server`` mode, against a fake server behind the client's
transport: the seeding and sign-in steps, and what must never happen (a secret in an error, a skipped step
counted as passed, a dry run that calls something). Nothing here starts a process, a browser or a socket."""

import base64
import itertools
import json
import os
import shutil
import sys
import time
import types
import urllib.parse
from pathlib import Path
from unittest import mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from brindle.pro import auth, keys
from brindle.pro.credentials import FileStore
from pro_fixtures import claims, pro_env, sign  # noqa: F401 - pro_env isolates the credential store

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import team_chat_e2e as tc  # noqa: E402
import team_chat_remote as remote  # noqa: E402

URL = "https://pawdelta.test"
BASE = URL + remote.API
KID = "remote-test-key"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class FakeServer:
    """The routes the remote mode uses, with server-assigned ids and an account made on first approval."""

    def __init__(self) -> None:
        self.key = Ed25519PrivateKey.generate()
        self.count = itertools.count(1)
        self.codes: dict = {}       # device_code -> {user_code, email}
        self.tokens: dict = {}      # access or refresh token -> sub
        self.emails: dict = {}      # sub -> email
        self.orgs: dict = {}        # org id -> {name, members: {sub: role}, settings, version}
        self.invites: dict = {}     # code -> (org id, email)
        self.convs: dict = {}       # conversation id -> {members: set, links: list, version}
        self.agents: set = set()
        self.approvals: list = []
        self.plan = True            # whether a new organization has a plan with Team chat

    def approve(self, uri: str, code: str, account: dict) -> None:
        next(c for c in self.codes.values() if c["user_code"] == code)["email"] = account["email"]
        self.approvals.append(account["email"])

    def sub(self, name: str) -> str:
        return next(s for s, email in self.emails.items() if email.startswith(f"{name}@"))

    def issue(self, sub: str) -> dict:
        n = next(self.count)
        self.tokens[f"at-{n}"] = self.tokens[f"rt-{n}"] = sub
        return {"access_token": f"at-{n}", "refresh_token": f"rt-{n}", "token_type": "Bearer", "expires_in": 900}

    def request(self, method: str, url: str, form, headers) -> tuple[int, dict]:
        url = urllib.parse.urlsplit(url)
        path = url.path.removeprefix(remote.API)
        query = dict(urllib.parse.parse_qsl(url.query))
        sub = self.tokens.get(headers.get("Authorization", "").removeprefix("Bearer "))
        match method, path.strip("/").split("/"):
            case "GET", ["keys"]:
                raw = self.key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
                return 200, {"keys": [{"kid": KID, "x": b64(raw)}]}
            case "POST", ["device", "authorize"]:
                n = next(self.count)
                self.codes[f"dev-{n}"] = {"user_code": f"CODE-{n:04}", "email": None}
                return 200, {"device_code": f"dev-{n}", "user_code": f"CODE-{n:04}", "expires_in": 600,
                             "verification_uri": f"{BASE}/device/approve", "interval": 1}
            case "POST", ["device", "token"]:
                email = self.codes[form["device_code"]]["email"]
                if email is None:
                    return 400, {"error": "authorization_pending"}
                known = [s for s, e in self.emails.items() if e == email]
                who = known[0] if known else f"sub-{next(self.count)}"
                self.emails[who] = email
                return 200, self.issue(who)
            case "POST", ["token", "refresh"]:
                return 200, self.issue(self.tokens.pop(form["refresh_token"]))
        if sub is None:
            return 401, {"error": "invalid_token"}
        match method, path.strip("/").split("/"):
            case "GET", ["me"]:
                return 200, {"sub": sub, "email": self.emails[sub]}
            case "GET", ["entitlement"]:
                org = query.get("org_id", "org_personal")
                if org != "org_personal" and sub not in self.orgs[org]["members"]:
                    return 404, {"error": "not_found"}
                token = sign(self.key, claims(iss=BASE, kid=KID, sub=sub, org_id=org, plan="enterprise",
                                              features=["team_chat"]))
                return 200, {"entitlement": token}
            case "GET", ["orgs"]:
                return 200, {"orgs": [{"org_id": i, "name": o["name"], "role": o["members"][sub]}
                                      for i, o in self.orgs.items() if sub in o["members"]]}
            case "POST", ["orgs"]:
                org = f"org_{next(self.count)}"
                self.orgs[org] = {"name": form["name"], "members": {sub: "owner"}, "version": 0,
                                  "settings": dict.fromkeys(remote.SETTINGS, False), "plan": self.plan}
                return 200, {"org_id": org}
            case "POST", ["invites", "accept"]:
                org, email = self.invites.pop(form["invite_code"])
                if email != self.emails[sub]:
                    return 403, {"error": "email_mismatch"}
                self.orgs[org]["members"][sub] = "member"
                return 200, {}
            case _, ["orgs", org, *rest]:
                return self.org_route(method, self.orgs[org], org, rest, form, sub)
        return 404, {"error": "not_found"}

    def org_route(self, method: str, held: dict, org: str, rest: list, form, sub: str) -> tuple[int, dict]:
        match method, rest:
            case "GET", ["chat", "settings"]:
                return 200, {"settings": held["settings"], "version": held["version"]}
            case "PUT", ["chat", "settings"]:
                if not held["plan"]:
                    return 403, {"error": "entitlement_required"}
                assert form["if_version"] == held["version"]
                held["settings"].update({k: v for k, v in form.items() if k != "if_version"})
                held["version"] += 1
                return 200, {}
            case "GET", ["members"]:
                return 200, {"members": [{"sub": s} for s in held["members"]]}
            case "DELETE", ["members", who]:
                del held["members"][who]
                return 200, {}
            case "POST", ["invites"]:
                code = f"inv-{next(self.count)}"
                self.invites[code] = (org, form["email"])
                return 200, {"invite_code": code}
            case "POST", ["chat", "conversations"]:
                assert all(m["id"] in held["members"] for m in form["members"])
                conv = f"conv_{next(self.count)}"
                self.convs[conv] = {"members": {sub, *(m["id"] for m in form["members"])}, "links": [], "version": 1}
                return 200, {"conversation": {"conv": conv}}
            case "GET", ["chat", "conversations"]:
                return 200, {"conversations": [{"conv": i, "type": "channel", "links": c["links"], "version": c["version"]}
                                               for i, c in self.convs.items() if sub in c["members"]]}
            case "PUT", ["chat", "conversations", conv, "links"]:
                assert form["if_version"] == self.convs[conv]["version"]
                self.convs[conv].update(links=form["repos"], version=form["if_version"] + 1)
                return 200, {}
            case "DELETE", ["chat", "conversations", conv, "members", who]:
                self.convs[conv]["members"].remove(who)
                return 200, {}
            case "GET", ["chat", "agents"]:
                return 200, {"agents": [{"agent": a} for a in sorted(self.agents)]}
            case "DELETE", ["chat", "agents", agent]:
                self.agents.remove(agent)
                return 200, {}
        return 404, {"error": "not_found"}


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(remote, "SIGNED_IN", {})
    monkeypatch.setitem(keys.PINNED_KEYS, KID, "00" * 32)          # taken out again after the test
    # The device flow waits between polls: a stand-in clock module, real time and no waiting.
    monkeypatch.setattr(auth, "time", mock.Mock(time=time.time, monotonic=time.monotonic))
    return FakeServer()


def start(server: FakeServer, work: Path, pool: list | None = None) -> remote.Server:
    """A section's server start-up against the fake; ``pool`` takes what would go to Cognito."""
    pool = [] if pool is None else pool
    made = remote.Server(URL, work, tc.Failed, transport=server, accounts=work / "secret" / "accounts.json",
                         approve=server.approve, cognito=lambda command, request, **_: pool.append((command, request)))
    made.start()
    return made


def test_the_org_member_and_channel_are_seeded_through_the_servers_api(server, tmp_path):
    pool: list = []
    first = start(server, tmp_path, pool)
    org, seed = first.seed["chat"]["org"], first.seed
    held = server.orgs[org]
    assert set(held["members"]) == {server.sub("owner"), server.sub("member")}     # the journey invites the outsider
    assert held["settings"] == remote.SETTINGS
    # The sections read ids and emails from the seed: the server's own, not the local seed's names.
    assert tc.sub_of(seed, "member") == server.sub("member") != "member"
    assert tc.email_of(seed, "outsider") == server.emails[server.sub("outsider")]
    # Passwords go to the pool and the 0600 file, never into what the daemons' processes read.
    accounts = tmp_path / "secret" / "accounts.json"
    passwords = [a["password"] for a in json.loads(accounts.read_text()).values()]
    sent = [r["Password"] for command, r in pool if command == "admin-set-user-password"]
    assert sorted(sent) == sorted(passwords) and len(set(passwords)) == 3
    written = first.seed_path.read_text()
    assert not any(secret in written for secret in [*passwords, *server.tokens])
    if os.name == "posix":
        assert accounts.stat().st_mode & 0o777 == 0o600


    # The next section, after one that added the outsider, linked a repository and registered an agent: the
    # same organization with none of that left, and an outsider who was never in it.
    before, gone = seed["chat"]["conv"], server.sub("outsider")
    held["members"][gone] = "member"
    held["settings"]["outside_agents"] = True
    server.convs[before]["links"] = ["github.com/acme-search/search-infra"]
    server.agents.add("planner-bot")
    second = start(server, tmp_path, pool)
    assert second.seed["chat"]["org"] == org and len(server.orgs) == 1
    assert second.seed["chat"]["conv"] != before
    assert not server.convs[before]["links"] and server.sub("member") not in server.convs[before]["members"]
    assert not server.agents and held["settings"] == remote.SETTINGS
    new = second.seed["users"]["outsider"]
    assert gone not in held["members"] and new["sub"] != gone and new["email"] != seed["users"]["outsider"]["email"]
    assert len(server.approvals) == 4          # only the new outsider signed in through the browser again

    # The end of a section leaves no agent's token or switch behind on a server that stays up.
    server.agents.add("planner-bot")
    held["settings"]["agent_work_requests"] = True
    second.stop()
    assert not server.agents and held["settings"] == remote.SETTINGS


def test_a_daemon_signs_in_by_the_device_flow_into_the_seeded_org(server, tmp_path):
    seeded = start(server, tmp_path)
    remote.sign_in_main(str(seeded.seed_path), "member", transport=server,
                        accounts=tmp_path / "secret" / "accounts.json", approve=server.approve)
    stored = FileStore().load()
    assert stored["org_id"] == seeded.seed["chat"]["org"]
    assert server.tokens[stored["access_token"]] == server.sub("member")
    assert stored["access_token"] != seeded.seed["users"]["member"]["access_token"]     # its own sign-in


def test_an_org_with_no_plan_stops_the_run_naming_the_org(server, tmp_path):
    server.plan = False
    with pytest.raises(tc.Failed) as raised:
        start(server, tmp_path)
    (org,) = server.orgs            # made, and named to the operator who grants its plan
    assert org in str(raised.value)


class Page:
    """Cognito's hosted page, then the server's device page. Managed login asks for the address first."""

    def __init__(self, managed: bool) -> None:
        self.managed, self.state, self.typed = managed, "gate", {}

    def shown(self) -> set:
        return {"gate": {"link"}, "form": {"username"} if self.managed else {"username", "password"},
                "password": {"password"}, "approve": {"code", "approve"}, "done": set()}[self.state]

    def act(self, what: str) -> None:
        assert what in self.shown()
        step = {"link": "form", "username": "password", "password": "approve", "approve": "done"}[what]
        self.state = step

    def locator(self, selector: str):
        page = self
        key = next(k for part, k in (("PawDelta", "link"), ("username", "username"), ("password", "password"),
                                     ("user_code", "code"), ("decision", "approve")) if part in selector)

        class Field:
            first = property(lambda self: self)

            def count(self):
                return int(key in page.shown())

            def fill(self, value):
                assert self.count(), f"no {key} field on the {page.state} page"
                page.typed[key] = value

            def click(self):
                page.act(key)

            def press(self, _):
                page.act(key)

        return Field()

    def goto(self, uri: str) -> None:
        pass

    def expect_navigation(self):
        return mock.MagicMock()

    def title(self) -> str:
        return "Device approved" if self.state == "done" else "PawDelta"


@pytest.mark.parametrize("managed", [False, True], ids=["classic", "managed-login"])
def test_the_hosted_page_is_completed_and_the_code_approved(managed):
    page = Page(managed)
    account = {"email": "owner@chat-test.example.com", "password": "pw-Aa1!"}
    remote.drive_sign_in(page, f"{BASE}/device/approve", "ABCD-EFGH", account)
    assert page.state == "done"
    assert page.typed == {"username": account["email"], "password": account["password"], "code": "ABCD-EFGH"}


def test_a_refused_cognito_call_never_repeats_the_password(monkeypatch):
    def refused(argv, input, **_):
        assert "s3cret-pw" not in " ".join(argv)               # not in the process list either
        return types.SimpleNamespace(returncode=254, stderr=f"An error occurred (InvalidPasswordException): {input}")

    monkeypatch.setattr(remote.subprocess, "run", refused)
    with pytest.raises(remote.RemoteError) as raised:
        remote.aws_cognito("admin-set-user-password", {"Password": "s3cret-pw"})
    assert "s3cret-pw" not in str(raised.value)
    remote.aws_cognito("admin-create-user", {}, allowed="InvalidPasswordException")     # an allowed error passes


def test_a_failed_browser_sign_in_never_quotes_the_password(monkeypatch):
    page = mock.Mock(url="https://auth.example/login?state=x")
    page.goto.side_effect = RuntimeError('call log: fill("s3cret-pw")')
    playwright = mock.MagicMock()
    playwright.return_value.__enter__.return_value.chromium.launch.return_value.new_page.return_value = page
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", types.SimpleNamespace(sync_playwright=playwright))
    with pytest.raises(remote.RemoteError) as raised:
        remote.approve_in_browser("https://pawdelta.test", "ABCD-EFGH", {"email": "o@x.test", "password": "s3cret-pw"})
    assert "s3cret-pw" not in str(raised.value) and raised.value.__suppress_context__
    # A browser that won't start ends the same way: a setup failure, not a traceback.
    playwright.return_value.__enter__.return_value.chromium.launch.side_effect = RuntimeError("no executable")
    with pytest.raises(remote.RemoteError):
        remote.approve_in_browser("https://pawdelta.test", "ABCD-EFGH", {"email": "o@x.test", "password": "s3cret-pw"})


def test_a_dry_run_calls_nothing_and_a_local_only_card_is_never_a_pass(monkeypatch, tmp_path):
    def called(*_, **__):
        raise AssertionError("called")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(remote.subprocess, "run", called)
    monkeypatch.setattr(remote.subprocess, "Popen", called)
    monkeypatch.setattr(auth.UrllibTransport, "request", called)
    monkeypatch.setattr(tc, "REMOTE", None)
    assert tc.main(["--server", URL, "--dry-run"]) == 0
    assert not remote.accounts_file().exists()
    assert tc.main(["--server", URL, "--card", "b2"]) == 1          # nothing ran, so nothing passed


def test_a_daemon_that_cannot_sign_in_stops_the_ones_started_before_it(monkeypatch):
    made = {}

    class Daemon:
        def __init__(self, name, server, work):
            self.name, self.home, self.running = name, work / name, False
            self.home.mkdir()
            made[name] = self

        def env(self):
            return {}

        def start(self):
            self.running = True

        def stop(self):
            self.running = False

    monkeypatch.setattr(tc, "REMOTE", URL)
    monkeypatch.setattr(remote.Server, "start", lambda self: None)
    monkeypatch.setattr(remote.subprocess, "run", lambda argv, **_: types.SimpleNamespace(
        returncode=int(argv[-1] == "member"), stderr="Traceback\nthe page was not recognised"))
    run = tc.Run(make=Daemon)
    try:
        with pytest.raises(tc.Failed, match="member"):
            run.__enter__()
        assert not made["owner"].running and not made["owner"].home.exists()
    finally:
        shutil.rmtree(run.work, ignore_errors=True)
