"""Remote mode of the Team chat journey: ``scripts/team_chat_e2e.py --server URL`` runs the journey's steps
against a deployed server (chat-test.pawdelta.com) instead of one it starts locally. The daemons are still
this machine's, real brindle daemons.

Before a section runs: three test accounts (owner, member, outsider) exist in the Cognito pool; each signs in
through the client's own device flow, its code approved on the server's page in a headless browser; and the
owner makes the organization, its member and a channel through the server's HTTP API. The accounts'
passwords are only in ``~/.pawdelta-chat-test/accounts.json`` (0600).

The API can't give the new organization a plan: the first run stops and says so. Give it a Team or
Enterprise plan (the server repository's ``scripts/brindle_owner.py``, pointed at the deployment's tables),
then run again.

Every section reuses that one organization (the plan is granted by hand), where the local run has a fresh
server each. So each start clears what earlier sections left, and a section that invited the outsider costs
a new outsider account in the pool.

It needs the AWS CLI (profile ``pawdelta-dev``) and Playwright for Python:

    uv run --with playwright playwright install chromium
    uv run --with playwright python scripts/team_chat_e2e.py --server https://chat-test.pawdelta.com --all
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from brindle.pro import auth

POOL, REGION, PROFILE = "us-east-1_cpHl9Sn3V", "us-east-1", "pawdelta-dev"
DOMAIN = "chat-test.example.com"        # a domain reserved for examples: no mail reaches anyone
PEOPLE = ("owner", "member", "outsider")
ORG = "team-chat-journey"
API = "/api/brindle/v1"
SETTINGS = {"team_chat": True, "transcripts": False, "slack": False, "outside_agents": False,
            "agent_work_requests": False}                              # as the local server's seed starts
LOCAL_ONLY = {"b2": "it drives the fake Slack workspace inside the local server"}
OUTSIDE = "a test of this checkout against fakes and local server code, not of a deployed server"
CODE_FIELD = "input[name=user_code]"
SIGNED_IN: dict = {}                     # (base, email): the driver's own sign-in, kept between sections


class RemoteError(Exception):
    """The deployment could not be made ready. Never holds a password or a token."""


# -- the test accounts -----------------------------------------------------------------------------


def accounts_file() -> Path:
    return Path.home() / ".pawdelta-chat-test" / "accounts.json"


def load_accounts(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        raise RemoteError(f"{path} is not JSON; delete it and run again") from None


def save_accounts(path: Path, accounts: dict) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".accounts-")          # made 0600
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(accounts, out, indent=2)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def aws_cognito(command: str, request: dict, allowed: str = "") -> None:
    """``aws cognito-idp <command>``; the ``allowed`` error is no failure."""
    argv = ["aws", "cognito-idp", command, "--profile", PROFILE, "--region", REGION,
            "--cli-input-json", "file:///dev/stdin"]        # the password stays out of the process list
    got = subprocess.run(argv, input=json.dumps(request), capture_output=True, text=True, check=False)
    if got.returncode == 0:
        return
    code = re.search(r"An error occurred \((\w+)\)", got.stderr)
    if code and code[1] == allowed:
        return
    # Never the CLI's own message: a refused request can be quoted in it, password and all.
    raise RemoteError(f"aws cognito-idp {command} failed: {code[1] if code else f'exit {got.returncode}'} "
                      f"(is `aws sts get-caller-identity --profile {PROFILE}` working?)")


def ensure_accounts(path: Path, cognito=aws_cognito, renew: str = "") -> dict:
    """The three accounts, in the pool with the passwords ``path`` holds. ``renew``: the person who gets a
    new account, one no earlier section has seen."""
    accounts = load_accounts(path)
    if renew:
        accounts[renew] = {"email": f"{renew}-{secrets.token_hex(4)}@{DOMAIN}",
                           "password": secrets.token_urlsafe(24) + "aA1!"}
    for name in PEOPLE:
        accounts.setdefault(name, {"email": f"{name}@{DOMAIN}", "password": secrets.token_urlsafe(24) + "aA1!"})
    save_accounts(path, accounts)       # before the pool takes them: a password it holds is never lost
    for name in PEOPLE:
        email = accounts[name]["email"]
        cognito("admin-create-user", {"UserPoolId": POOL, "Username": email, "MessageAction": "SUPPRESS",
                                      "UserAttributes": [{"Name": "email", "Value": email},
                                                         {"Name": "email_verified", "Value": "true"}]},
                allowed="UsernameExistsException")
        cognito("admin-set-user-password", {"UserPoolId": POOL, "Username": email, "Permanent": True,
                                            "Password": accounts[name]["password"]})
    return accounts


# -- the device flow's browser half ----------------------------------------------------------------


def drive_sign_in(page, uri: str, code: str, account: dict) -> None:
    """Sign ``account`` in (when the page asks) and approve ``code`` on the server's device page."""
    page.goto(uri)
    if not page.locator(CODE_FIELD).count():
        link = page.locator("a:has-text('PawDelta account')")
        if link.count():
            with page.expect_navigation():
                link.first.click()
        # Cognito's hosted page: classic shows both fields (twice, one copy hidden); managed login asks
        # for the address first and the password after it.
        username = page.locator("input[name=username]:visible").first
        username.fill(account["email"])
        password = page.locator("input[name=password]:visible")
        if not password.count():
            username.press("Enter")
        password.first.fill(account["password"])
        with page.expect_navigation():
            password.first.press("Enter")
        if not page.locator(CODE_FIELD).count():
            page.goto(uri)
    page.locator(CODE_FIELD).fill(code)
    with page.expect_navigation():
        page.locator("button[name=decision][value=approve]").click()
    if "approved" not in page.title().lower():
        raise RemoteError(f"the server did not approve the device code (page: {page.title()!r})")


def approve_in_browser(uri: str, code: str, account: dict) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RemoteError("Playwright for Python is missing: run with `uv run --with playwright ...`, after "
                          "`uv run --with playwright playwright install chromium`") from None
    page = None
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                drive_sign_in(page, uri, code, account)
            finally:
                browser.close()
    except RemoteError:
        raise
    except Exception as e:
        # Playwright's message quotes what it was typing, the password too: only the kind and place.
        where = page.url.split("?")[0] if page else "browser start (is `playwright install chromium` done?)"
        raise RemoteError(f"sign-in did not complete ({type(e).__name__} at {where})") from None


# -- the deployment, through its HTTP API ----------------------------------------------------------


def signing_key(client: auth.Client) -> tuple[str, str]:
    """(kid, raw public key in hex) of the server's signing key, which this run's processes pin."""
    status, got = client.get("/keys")
    try:
        key = got["keys"][0]
        raw = base64.urlsafe_b64decode(key["x"] + "=" * (-len(key["x"]) % 4))
        return key["kid"], raw.hex()
    except (KeyError, IndexError, TypeError, ValueError):
        raise RemoteError(f"GET /keys gave no signing key (HTTP {status})") from None


def driver_token(client: auth.Client, name: str, account: dict, approve) -> str:
    """An access token (15 minutes) for the driver's own calls as ``name``: the kept sign-in refreshed,
    else a device flow of its own."""
    who = client.base, account["email"]
    kept = SIGNED_IN.get(who)
    if kept:
        status, got = client.post("/token/refresh", {"grant_type": "refresh_token", "client_id": auth.CLIENT_ID,
                                                     "refresh_token": kept["refresh_token"]})
        if status == 200:
            SIGNED_IN[who] = got
            return got["access_token"]
    flow = auth.start_device_flow(client)
    approve(flow.verification_uri, flow.user_code, account)
    SIGNED_IN[who] = auth.poll_device_token(client, flow)
    return SIGNED_IN[who]["access_token"]


def ask(client: auth.Client, people: dict, name: str, method: str, path: str, body: dict | None = None) -> dict:
    """The server's answer to ``name`` (the driver's device of theirs)."""
    status, got = client.call(method, path, None if body is None else auth.JSONBody(body),
                              people[name]["access_token"], {"X-Brindle-Device-Id": f"team-chat-e2e-{name}"})
    if not 200 <= status < 300:
        said = " ".join(str(got[k]) for k in ("error", "error_description") if got.get(k))
        raise RemoteError(f"{name}'s {method} {path}: HTTP {status} {said}".rstrip())
    return got


def reset_org(client: auth.Client, people: dict, org: str) -> None:
    """The organization's switches as a new server has them, and no outside agent (revoking one also cancels
    the requests it still has waiting)."""
    got = ask(client, people, "owner", "GET", f"/orgs/{org}/chat/settings")
    change = {k: v for k, v in SETTINGS.items() if got["settings"].get(k) != v}
    if change:
        ask(client, people, "owner", "PUT", f"/orgs/{org}/chat/settings", {**change, "if_version": got["version"]})
    for agent in ask(client, people, "owner", "GET", f"/orgs/{org}/chat/agents")["agents"]:
        ask(client, people, "owner", "DELETE", f"/orgs/{org}/chat/agents/{agent['agent']}")


def channels(client: auth.Client, people: dict, name: str, org: str) -> list[dict]:
    """The channels ``name`` is in now."""
    got = ask(client, people, name, "GET", f"/orgs/{org}/chat/conversations")
    return [c for c in got["conversations"] if c["type"] == "channel"]


def clear_channels(client: auth.Client, people: dict, org: str) -> None:
    """Earlier sections' channels stop counting: the owner's lose their repository links (the journey expects
    a repository no channel links yet), and the member leaves theirs, which hides those channels' rows from
    their Inbox (a work request's row stays there even once the request is settled)."""
    for c in channels(client, people, "owner", org):
        if c["links"]:
            ask(client, people, "owner", "PUT", f"/orgs/{org}/chat/conversations/{c['conv']}/links",
                {"repos": [], "if_version": c["version"]})
    for c in channels(client, people, "member", org):
        ask(client, people, "member", "DELETE",
            f"/orgs/{org}/chat/conversations/{c['conv']}/members/{people['member']['sub']}")


def seed_org(client: auth.Client, people: dict, new_outsider) -> tuple[str, str]:
    """(org, conv): the owner's organization (made once) with Team chat on and the member in it, and a new
    channel of theirs. The outsider is left out of the organization: the journey invites them.
    ``new_outsider`` signs in an account no section has seen."""
    orgs = ask(client, people, "owner", "GET", "/orgs")["orgs"]
    owned = [o for o in orgs if o["name"] == ORG and o["role"] == "owner"]
    org = (owned[0] if owned else ask(client, people, "owner", "POST", "/orgs", {"name": ORG}))["org_id"]
    try:
        reset_org(client, people, org)
    except RemoteError as e:
        raise RemoteError(f"{e}\nDoes the organization {org} ({ORG}) have a Team or Enterprise plan? The API "
                          "can't grant one: use the server repository's scripts/brindle_owner.py on the "
                          "deployment's tables, then run again.") from None
    present = {m["sub"] for m in ask(client, people, "owner", "GET", f"/orgs/{org}/members")["members"]}
    old = people["outsider"]["sub"]
    if old in present:
        # A section invited them. Leaving ends their direct conversations for good (a direct conversation's
        # people are fixed), so the next section takes someone who was never there.
        people["outsider"] = new_outsider()
        ask(client, people, "owner", "DELETE", f"/orgs/{org}/members/{old}")
    if people["member"]["sub"] not in present:
        invite = ask(client, people, "owner", "POST", f"/orgs/{org}/invites", {"email": people["member"]["email"]})
        ask(client, people, "member", "POST", "/invites/accept", {"invite_code": invite["invite_code"]})
    clear_channels(client, people, org)
    made = ask(client, people, "owner", "POST", f"/orgs/{org}/chat/conversations",
               {"type": "channel", "name": f"general-{uuid.uuid4().hex[:6]}",
                "members": [{"kind": "person", "id": people["member"]["sub"]}]})
    return org, made["conversation"]["conv"]


def prepare(client: auth.Client, accounts: Path, approve, cognito) -> dict:
    """The seed the journey's sections read, in the local server's shape, with each person's ``sub``."""
    made = ensure_accounts(accounts, cognito)
    kid, public_key = signing_key(client)

    def person(name: str, account: dict) -> dict:
        token = driver_token(client, name, account, approve)
        status, me = client.get("/me", token)
        if status != 200 or not me.get("sub"):
            raise RemoteError(f"{name}'s GET /me: HTTP {status}")
        return {"access_token": token, "sub": me["sub"], "email": account["email"]}

    def new_outsider() -> dict:
        return person("outsider", ensure_accounts(accounts, cognito, renew="outsider")["outsider"])

    people = {name: person(name, made[name]) for name in PEOPLE}
    org, conv = seed_org(client, people, new_outsider)
    return {"base": client.base, "kid": kid, "public_key_hex": public_key, "users": people,
            "chat": {"org": org, "conv": conv}}


class Server:
    """What the journey's run has in place of its local server: ``start`` makes the deployment ready, and
    ``stop`` leaves it with no outside agent. ``failed``: the journey's exception, raised for anything that
    goes wrong before the section runs."""

    def __init__(self, url: str, work: Path, failed: type[Exception] = RemoteError, *, transport=None,
                 accounts: Path | None = None, approve=approve_in_browser, cognito=aws_cognito) -> None:
        self.url, self.seed_path, self.failed = url.rstrip("/") + API, work / "seed.json", failed
        self.transport, self.accounts = transport, accounts
        self.approve, self.cognito = approve, cognito
        self.seed: dict = {}
        self.daemons: list = []

    def start(self) -> None:
        try:
            client = auth.Client(self.url, transport=self.transport)
            self.seed = prepare(client, self.accounts or accounts_file(), self.approve, self.cognito)
        except (RemoteError, auth.AuthError, OSError, KeyError, TypeError) as e:
            raise self.failed(f"setting up {self.url}: {type(e).__name__}: {e}") from None
        # What a daemon's process reads: the key to pin and the channel. No token goes in it.
        self.seed_path.write_text(json.dumps({k: self.seed[k] for k in ("base", "kid", "public_key_hex", "chat")}))

    def ready(self) -> None:
        pass

    def stop(self) -> None:
        """A local run's server is thrown away; this one stays up, so no agent's token or switch a section
        turned on is left on it. A failure is said, not raised: it must not hide the section's results."""
        if not self.seed:
            return
        try:
            client = auth.Client(self.url, transport=self.transport)
            owner = load_accounts(self.accounts or accounts_file())["owner"]
            token = driver_token(client, "owner", owner, self.approve)       # a section can outlast the token
            reset_org(client, {"owner": {"access_token": token}}, self.seed["chat"]["org"])
        except (RemoteError, auth.AuthError, OSError, KeyError, TypeError) as e:
            print(f"warning: outside agents and switches may be left on {self.url}: {e}", file=sys.stderr)

    def sign_in(self, daemon) -> None:
        got = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(self.seed_path), daemon.name],
                             env=daemon.env(), capture_output=True, text=True, check=False, cwd=str(daemon.home))
        if got.returncode == 0:
            return
        # The run never entered, so nothing else stops the daemons started before this one, or removes
        # the sign-ins their homes hold.
        for made in self.daemons:
            made.stop()
            shutil.rmtree(made.home, ignore_errors=True)
        last = (got.stderr.strip().splitlines() or [f"exit {got.returncode}"])[-1]
        raise self.failed(f"{daemon.name}: signing in failed: {last}")


def signing_in(make):
    """``make`` (the run's daemon factory), its daemon signing in through the device flow rather than
    taking the local seed's tokens."""
    def daemon(name, server: Server, work: Path):
        made = make(name, server, work)
        made.sign_in = lambda: server.sign_in(made)
        server.daemons.append(made)
        return made

    return daemon


def sign_in_main(seed_path: str, name: str, *, transport=None, accounts: Path | None = None,
                 approve=approve_in_browser) -> None:
    """In a daemon's own environment: the client's device-flow login into its credential file, then the
    journey's organization."""
    from brindle.pro import keys
    from brindle.pro.credentials import FileStore

    seed = json.loads(Path(seed_path).read_text())
    keys.PINNED_KEYS[seed["kid"]] = seed["public_key_hex"]          # this deployment's key, in this process
    account = load_accounts(accounts or accounts_file())[name]
    client = auth.Client(seed["base"], transport=transport)
    store = FileStore()

    def show(message: str) -> None:
        found = re.search(r"open (\S+)\s+and enter the code: (\S+)", message)
        approve(found[1], found[2], account)

    auth.login(client, store, show=show)
    auth.switch_org(client, store, seed["chat"]["org"], explicit=True)


# -- the command -----------------------------------------------------------------------------------


def runnable(cards: list[str]) -> list[str]:
    return [c for c in cards if c not in LOCAL_ONLY]


def not_run(cards: list[str], outside: list[str]) -> list[str]:
    """What of this request a deployed server's run leaves out: neither passed nor failed."""
    lines = [f"NOT RUN REMOTELY {c}: {LOCAL_ONLY[c]}" for c in cards if c in LOCAL_ONLY]
    lines += [f"NOT RUN REMOTELY {entry}: {OUTSIDE}" for entry in sorted(set(outside))]
    return lines + [f"{len(lines)} not run remotely (none counted as passed)"] if lines else []


def plan(url: str, cards: list[str], outside: list[str]) -> list[str]:
    """The ``--dry-run`` lines. Calls nothing."""
    base = url.rstrip("/") + API
    auth.check_url(base)
    return [
        f"Dry run: nothing is called. Server: {base}",
        f"1. Test accounts in Cognito pool {POOL} (aws profile {PROFILE}): "
        f"{', '.join(f'{name}@{DOMAIN}' for name in PEOPLE)}; passwords kept in {accounts_file()} (0600)",
        f"2. Pin the server's signing key for this run (GET {base}/keys)",
        "3. Sign each account in by the device flow, approved in a headless browser",
        f"4. As the owner: the organization {ORG!r} (made once; needs a Team or Enterprise plan), Team chat on, "
        "what earlier runs left cleared (outside agents, channel links, the member's channels), the member "
        "invited and accepting, a new channel",
        "5. Two local brindle daemons (owner, member) sign in by the device flow and run: "
        f"{', '.join(runnable(cards)) or 'nothing'}",
        *not_run(cards, outside),
    ]


if __name__ == "__main__":
    try:
        sign_in_main(*sys.argv[1:])
    except (RemoteError, auth.AuthError) as error:
        sys.exit(str(error))
