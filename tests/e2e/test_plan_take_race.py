"""Two people press Build on the same approved plan (docs/design/plan-ownership-spec.md, use case 18):
brindle's real daemon routes for three accounts, each in a home of its own (its own database,
sign-in and checkout), in front of pawdelta-web's real Library app and ownership handlers, run in
this process on its MemoryStore. Every Library call brindle makes goes through its own client to
that app; nothing of brindle's or the server's ownership code is replaced.

The two Builds cross where they can cross: the server's conditional write of the design
(``store.commit_analysis_design``). When the first builder's write is reached, the store hook runs
the second builder's whole Build first, through that person's own daemon route, so the second
claims and the first one's write loses, re-reads and is refused. No waiting and no threads racing:
the interleaving is fixed at that one write.

Needs a pawdelta-web checkout (``PAWDELTA_WEB``) and its packages, which brindle doesn't install by
default::

    PAWDELTA_WEB=<checkout> uv run --group plan-e2e pytest tests/e2e/test_plan_take_race.py -q

Faked, because they are processes and not plan ownership: the supervisor CLI a Build starts
(``agents.spawn`` records the row), and delivering its first message to a pane (``agents.flush``).
"""

import contextlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from brindle import agents, doctor, visual_offers, workspaces
from brindle.daemon import holds
from brindle.daemon.app import build_app
from brindle.db import DB, Agent
from brindle.pro import credentials, keys, license
from brindle.service import sessions as svc

WEB = os.environ.get("PAWDELTA_WEB", "")
HOST = "https://library.test"     # never reached: brindle's transport hands each request to the app
API = "/api/brindle/v1"
TOKEN = "t" * 43
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PLAN = "# Notes done\n\nTwo one-line edits."
TITLE = "Mark both notes done"     # the plan's own title, not its text's heading: the Library names the doc by it
SECTIONS = [{"id": "goal", "title": "Goal", "markdown": "Both notes say done."},
            {"id": "design", "title": "Design", "markdown": "Edit each note in its own task."}]
SPLIT = [{"id": "w1", "title": "Mark note one done", "files": ["notes/one.txt"]},
         {"id": "w2", "title": "Mark note two done", "files": ["notes/two.txt"]}]
# The env the Library reads (as pawdelta-web's scripts/live_local.sh and the harness's web_server.py
# set it): no AWS, a local issuer, and the ownership actions on.
SERVER_ENV = {
    "AWS_ACCESS_KEY_ID": "local", "AWS_SECRET_ACCESS_KEY": "local", "AWS_SESSION_TOKEN": "local",
    "AWS_REGION": "us-east-1", "AWS_DEFAULT_REGION": "us-east-1", "AWS_EC2_METADATA_DISABLED": "true",
    "BRINDLE_PUBLIC_BASE_URL": "https://brindle.local", "BRINDLE_ISSUER": HOST + API,
    "BRINDLE_PRO_PRICE_ID": "price_local_pro", "BRINDLE_TEAM_PRICE_ID": "price_local_team",
    "BRINDLE_ENTERPRISE_PRICE_ID": "price_local_ent", "BRINDLE_STRIPE_WEBHOOK_SECRET": "whsec_local",
    "BRINDLE_STRIPE_SECRET_KEY": "sk_local", "BRINDLE_TRUSTED_PROXY_HOPS": "0", "BRINDLE_PLAN_OWNERSHIP": "on",
}
# brindle's side of these paths is covered by its unit tests on a fake Library; what these add is the
# real server's handlers and conditional write behind it, which line coverage of brindle can't show
# (and without PAWDELTA_WEB they skip).
pytestmark = pytest.mark.variant("brindle against pawdelta-web's real ownership handlers and store, not a fake")


def _server_code(monkeypatch):
    """pawdelta-web's app module, imported from PAWDELTA_WEB; the test is skipped without it."""
    if not WEB or not (Path(WEB) / "backend" / "pro_api").is_dir():
        pytest.skip("set PAWDELTA_WEB to a pawdelta-web checkout to run the real Library in-process")
    for name in ("fastapi", "boto3", "stripe", "anthropic"):
        try:
            __import__(name)
        except ImportError:
            pytest.skip(f"pawdelta-web needs {name}: run `PAWDELTA_WEB={WEB} uv run --group plan-e2e "
                        "pytest tests/e2e/test_plan_take_race.py`")
    for k, v in SERVER_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.delenv("BRINDLE_SMTP_PASSWORD", raising=False)
    if str(Path(WEB).resolve()) not in sys.path:
        sys.path.insert(0, str(Path(WEB).resolve()))
    from backend import main

    return main


class Blobs:
    """blob_store.BlobStore in memory (live_local.sh keeps a folder; nothing here outlives the test)."""

    def __init__(self, missing):
        self.data, self.pending, self.missing, self.lock = {}, set(), missing, threading.Lock()

    def put(self, key, data):
        with self.lock:
            self.data[key] = bytes(data)
            self.pending.add(key)

    def keep(self, key):
        with self.lock:
            if key not in self.data:
                raise self.missing(key)
            self.pending.discard(key)

    def get(self, key):
        with self.lock:
            if key not in self.data:
                raise self.missing(key)
            return self.data[key]


class Library:
    """pawdelta-web's app on a fresh MemoryStore, with one team org (``org``) of ``people``. Each
    person gets a sign-in and an entitlement from the server's own signer, as the harness's
    web_server.py seeds them; ``mail`` records every message the server tried to send."""

    def __init__(self, main, people):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from backend.pro_api import mail, runtime, service
        from backend.pro_api.analysis_reader import HeuristicReader
        from backend.pro_api.blob_store import BlobMissing
        from backend.pro_api.keywrap import LocalKeyWrapper
        from backend.pro_api.learning_crypto import LearningCipher, LocalDataKeys
        from backend.pro_api.signing import Keyring, LocalSigner
        from backend.pro_api.store import MemoryStore

        self.signer = LocalSigner(Ed25519PrivateKey.generate())
        self.rt = runtime.configure(
            store=MemoryStore(), keyring=Keyring([self.signer]), key_wrapper=LocalKeyWrapper(secrets.token_bytes(32)),
            learning_cipher=LearningCipher(LocalDataKeys(secrets.token_bytes(32))), analysis_reader=HeuristicReader(),
            alb_key_fetcher=lambda region, kid: (_ for _ in ()).throw(LookupError(kid)))
        self.rt.blob_store = Blobs(BlobMissing)
        self.store = self.rt._store
        # Uncompressed, as brindle's own client asks (urllib sends no Accept-Encoding); pawdelta-web's gzip
        # responder is written against its pinned starlette, not the one here.
        self.app = TestClient(main.app, base_url=HOST, headers={"Accept-Encoding": "identity"})
        self.mail: list[dict] = []
        self.down: set[str] = set()      # API paths answered 503 to brindle while listed (an outage)
        real_send = mail.send

        def send(rt_, to, subject, text, html=None, headers=None):
            self.mail.append({"to": list(to), "subject": subject})
            return real_send(rt_, to, subject, text, html=html, headers=headers)
        self.mail_module, self.real_send = mail, real_send
        mail.send = send
        raw = self.signer.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.kid, self.public_hex = self.signer.kid, raw.hex()

        now, rt = self.rt.now(), self.rt
        self.people = {}
        for name, role in people:
            user = service.ensure_user(rt, {"sub": f"pt-{name}", "email": f"{name}@example.test"}, "127.0.0.1")
            rt.store.put_subscription(user["org_id"], {"status": "active", "plan": "pro", "seats": 1,
                                                       "current_period_end": now + 30 * 86400, "created": now})
            rt.store.put_user_analysis_settings(user["sub"], {"store": "on", "share": "on", "assist": "on"}, now)
            self.people[name] = {"sub": user["sub"], "role": role, "email": f"{name}@example.test",
                                 **service.issue_tokens(rt, user["sub"], user["org_id"])}
        owner = next(n for n, r in people if r == "owner")
        self.org = self.call("POST", "/orgs", owner, {"name": "Plan race team"})["org_id"]
        rt.store.put_subscription(self.org, {"status": "active", "plan": "team", "seats": 10,
                                             "current_period_end": now + 30 * 86400, "created": now})
        for name, role in people:
            if name != owner:
                invite = self.call("POST", f"/orgs/{self.org}/invites", owner,
                                   {"email": self.people[name]["email"], "role": role})
                self.call("POST", "/invites/accept", name, {"invite_code": invite["invite_code"]})
        for name, role in people:
            self.people[name]["entitlement"] = service.sign_entitlement(
                rt, self.people[name]["sub"], self.org, role, "127.0.0.1")["entitlement"]

    def close(self):
        self.mail_module.send = self.real_send

    def call(self, method, path, who, body=None):
        got = self.app.request(method, API + path, json=body,
                               headers={"Authorization": f"Bearer {self.people[who]['access_token']}"})
        assert got.status_code == 200, f"{method} {path} as {who}: {got.status_code} {got.text[:400]}"
        return got.json()

    def request(self, method, url, form, headers):
        """brindle's transport (auth.UrllibTransport.request): its request, answered by the app."""
        from brindle.pro import auth

        assert url.startswith(HOST), url
        if any(url[len(HOST + API):].startswith(path) for path in self.down):
            return 503, {"error": {"code": "unavailable", "message": "down for the test"}}
        data, hdrs = None, {"Accept": "application/json", **headers}
        if isinstance(form, auth.RawBody):
            data, hdrs["Content-Type"] = form.data, form.content_type
        elif isinstance(form, auth.JSONBody):
            data, hdrs["Content-Type"] = json.dumps(form, separators=(",", ":")).encode(), "application/json"
        elif form is not None:
            from urllib.parse import urlencode
            data, hdrs["Content-Type"] = urlencode(form).encode(), "application/x-www-form-urlencoded"
        got = self.app.request(method, url[len(HOST):], content=data, headers=hdrs)
        return auth.UrllibTransport._decode_response(got.status_code, got.content, got.headers.get("content-type"))

    def record(self, doc_id):
        return self.store.get_analysis_doc(doc_id)

    def audit(self, event):
        """The org audit log's entries of ``event`` (``analysis_docs.design_<event>``)."""
        got = self.call("GET", f"/orgs/{self.org}/audit?limit=200", "author")
        return [e for e in got.get("items") or [] if str(e.get("event", "")).endswith(event)]

    def inbox(self, who):
        return [i for i in self.call("GET", "/me/inbox", who).get("items") or [] if i["kind"].startswith("plan_")]


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def _origin(tmp_path) -> Path:
    """The plan's repository: a bare origin every person clones."""
    seed = tmp_path / "seed"
    (seed / "notes").mkdir(parents=True)
    (seed / "notes" / "one.txt").write_text("one: todo\n")
    (seed / "notes" / "two.txt").write_text("two: todo\n")
    _git("init", "-q", "-b", "main", cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@example.test", "add", "-A", cwd=seed)
    _git("-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "repo", cwd=seed)
    origin = tmp_path / "origin.git"
    _git("clone", "-q", "--bare", str(seed), str(origin), cwd=tmp_path)
    return origin


@pytest.fixture
def team(tmp_path, monkeypatch):
    """The author, two builders (Priya and Jon) and the org's admin, each with a brindle home of
    their own and a checkout of the plan's repository, signed in to the one Library.
    ``team.at(person)`` makes that person's home, sign-in and daemon the current ones."""
    main = _server_code(monkeypatch)
    lib = Library(main, [("author", "owner"), ("priya", "member"), ("jon", "member")])
    from brindle.pro import auth

    monkeypatch.setattr(auth.UrllibTransport, "request", lambda self, *a: lib.request(*a))
    monkeypatch.setitem(keys.PINNED_KEYS, lib.kid, lib.public_hex)
    monkeypatch.setenv("BRINDLE_PRO_BASE_URL", HOST + API)
    monkeypatch.setenv("BRINDLE_PRO_DEV", "1")
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setattr(holds, "app_connected", lambda: True)
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: True)
    # The supervisor a Build starts is a row, not a CLI in a pane; its first message stays queued.
    monkeypatch.setattr(doctor, "preflight", lambda name: [])
    monkeypatch.setattr(svc, "cull_detached", lambda *a: None)
    monkeypatch.setattr(svc, "after_launch", lambda work: None)
    monkeypatch.setattr(agents, "flush", lambda db_, agent_id: False)

    def spawn(db_, ws_, profile, **kw):
        a = Agent(f"sup-{secrets.token_hex(3)}", ws_.id, profile, "claude", None, "interactive", "idle", "%7", None,
                  time.time(), headless=1)
        db_.add_agent(a)
        return a
    monkeypatch.setattr(agents, "spawn", spawn)
    origin = _origin(tmp_path)
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "nobody"))
    homes: dict[str, str] = {}

    @contextlib.contextmanager
    def at(person):
        """``person``'s installation is the current one until the block ends (nested: back to the
        one before, as a second daemon answering while the first waits on the Library)."""
        before = os.environ["BRINDLE_HOME"]
        os.environ["BRINDLE_HOME"] = homes[person.name]
        monkeypatch.setenv("BRINDLE_AGENT_ID", person.boss.id if person.boss else "")
        license.clear_cache()
        try:
            yield person
        finally:
            os.environ["BRINDLE_HOME"] = before
            license.clear_cache()

    people = {}
    for name in ("author", "priya", "jon"):
        acct = lib.people[name]
        person = SimpleNamespace(name=name, sub=acct["sub"], home=tmp_path / f"{name}-home", boss=None)
        homes[name] = str(person.home)
        person.repo = tmp_path / f"{name}-checkout"
        _git("clone", "-q", str(origin), str(person.repo), cwd=tmp_path)
        with at(person):
            credentials.default_store().save({
                "access_token": acct["access_token"], "refresh_token": acct["refresh_token"],
                "entitlement": acct["entitlement"], "base_url": HOST + API, "org_id": lib.org})
            person.db = DB()
            ws = workspaces.adopt_root(person.db, str(person.repo))
            person.boss = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "%1", None,
                                time.time(), headless=1)
            person.db.add_agent(person.boss)
        person.app = TestClient(build_app(TOKEN), headers=AUTH)
        people[name] = person
    yield SimpleNamespace(lib=lib, at=at, **people)
    for person in people.values():
        person.db.conn.close()
    lib.close()


def ok(response, step: str) -> dict:
    assert response.status_code == 200, f"{step}: {response.status_code} {response.text[:600]}"
    return response.json()


def approved_plan(team, *, no_org_key: bool = False) -> str:
    """The author's supervisor proposes a two-task plan; the author shares it to the org, asks for
    approval and approves it; their next sync sends the owner's sign-off. Returns its Library doc id.
    ``no_org_key``: the org's key can't be had meanwhile, so the plan is shared, and its owner's first
    sync sent, without the key of its repository (as by an app from before keys)."""
    from brindle import plans

    a = team.author
    if no_org_key:
        team.lib.down.add(f"/orgs/{team.lib.org}/learning-key")
    with contextlib.ExitStack() as outage, team.at(a):
        outage.callback(team.lib.down.clear)
        visual_offers.person_spoke(a.db, a.boss, "Make a planning doc.")
        pid = plans.propose(a.db, a.boss, PLAN, sections=SECTIONS, split=SPLIT, title=TITLE)["id"]
        ok(a.app.post(f"/v1/plans/{pid}/share", json={"scope": {"kind": "org", "id": team.lib.org},
                                                         "access": "edit"}), "share")
        rev = ok(a.app.get(f"/v1/plans/{pid}"), "read")["rev"]
        version = ok(a.app.post(f"/v1/plans/{pid}/versions/ask", json={"rev": rev}), "ask")["version"]
        ok(a.app.post(f"/v1/plans/{pid}/sync", json={}), "sync: the Library's gate")
        ok(a.app.post(f"/v1/plans/{pid}/versions/{version}/approve", json={}), "approve")
        ok(a.app.post(f"/v1/plans/{pid}/sync", json={}), "sync")
        doc = a.db.conn.execute("SELECT doc_id FROM plan_shares WHERE plan_id=?", (pid,)).fetchone()["doc_id"]
    from backend.pro_api import analysis_ownership

    team.author_plan = pid
    assert analysis_ownership.owner_of(team.lib.record(doc)) == a.sub
    return doc


def board_rev(team, person, doc) -> int:
    """The revision on ``person``'s card: the design's head as their daemon reads it."""
    with team.at(person):
        return ok(person.app.get(f"/v1/analysis-docs/{doc}"), "card")["design"]["rev"]


def press_build(team, person, doc, rev):
    with team.at(person):
        return person.app.post(f"/v1/library/designs/{doc}/ownership/build", json={"rev": rev})


def imported(person, doc) -> list[tuple]:
    return [tuple(r) for r in person.db.conn.execute(
        "SELECT id, root_id, state FROM plans WHERE json_extract(origin, '$.doc_id')=?", (doc,))]


def crossing_at_the_write(team, first):
    """Hook the server's conditional design write: the first time it is reached, ``first()`` runs to
    its end before that write goes on. Returns the list ``first``'s answer lands in."""
    store, ran = team.lib.store, []
    real = store.commit_analysis_design

    def hooked(*args, **kwargs):
        if not ran:
            ran.append(None)
            ran[0] = first()
        return real(*args, **kwargs)
    store.commit_analysis_design = hooked
    return ran


def test_two_builders_press_build_at_once_one_builds_and_the_other_is_told_who(team):
    doc = approved_plan(team)
    priya, jon = team.priya, team.jon
    rev = board_rev(team, priya, doc)
    assert board_rev(team, jon, doc) == rev

    # Priya presses Build; when her claim reaches the Library's write, Jon's Build runs first.
    ran = crossing_at_the_write(team, lambda: press_build(team, jon, doc, rev))
    try:
        lost = press_build(team, priya, doc, rev)
    finally:
        del team.lib.store.commit_analysis_design
    assert ran, f"Priya's Build never reached the Library's write: {lost.status_code} {lost.text[:600]}"
    won = ok(ran[0], "Jon's Build")
    assert won["ownership"]["owner"]["id"] == jon.sub and won["ownership"]["build"]["state"] == "claimed"
    assert lost.status_code == 409, lost.text
    err = lost.json()["error"]
    assert err["code"] == "claimed" and err["holder"]["id"] == jon.sub, err
    # Jon's machine imported the plan, under its title, into the session the Build started; Priya's
    # imported nothing.
    assert imported(jon, doc) == [(won["plan_id"], won["session"], "approved")]
    from brindle import plan_ownership as po, plans
    assert po._title_of(jon.db, plans.get(jon.db, won["plan_id"])) == TITLE
    assert imported(priya, doc) == []
    record = team.lib.record(doc)
    assert record["build"]["by"] == jon.sub and record["plan_owner"] == jon.sub
    assert [e["detail"]["code"] for e in team.lib.audit("design_ownership_refused")] == ["claimed"]

    # Jon gives it up before any worker starts; Priya's next Build claims and imports it.
    with team.at(jon):
        released = ok(jon.app.post(f"/v1/library/designs/{doc}/ownership/release",
                                   json={"note": "Priya has the time", "expected_owner": jon.sub}), "release")
    assert released["ownership"]["owner"] is None and released["ownership"]["last_release"]["by"]["id"] == jon.sub
    assert [s for _, _, s in imported(jon, doc)] == ["taken"]
    again = press_build(team, priya, doc, rev)
    built = ok(again, "Priya's Build after the release")
    assert built["ownership"]["build"]["by"]["id"] == priya.sub
    assert imported(priya, doc) == [(built["plan_id"], built["session"], "approved")]


def test_a_teammate_takes_the_plan_assigns_it_on_and_the_assignee_builds_it(team):
    doc = approved_plan(team)
    priya, jon, author = team.priya, team.jon, team.author
    # The author leaves the approved plan unassigned (a plan is taken only when nobody owns it).
    with team.at(author):
        ok(author.app.post(f"/v1/library/designs/{doc}/ownership/release",
                           json={"note": "Up for grabs", "expected_owner": author.sub}), "author's release")
    with team.at(priya):
        taken = ok(priya.app.post(f"/v1/library/designs/{doc}/ownership/take", json={}), "take")
    assert taken["ownership"]["owner"]["id"] == priya.sub
    with team.at(priya):
        assigned = ok(priya.app.post(f"/v1/library/designs/{doc}/ownership/assign",
                                     json={"to": jon.sub, "expected_owner": priya.sub}), "assign")
    block = assigned["ownership"]
    assert block["owner"]["id"] == jon.sub and block["assigned"]["by"]["id"] == priya.sub
    assert any(jon_mail for jon_mail in team.lib.mail if team.lib.people["jon"]["email"] in jon_mail["to"])
    assert "plan_assigned" in [i["kind"] for i in team.lib.inbox("jon")]
    # The author's own copy can't be built any more on their machine: someone else owns the plan.
    with team.at(team.author):
        ok(team.author.app.post(f"/v1/plans/{team.author_plan}/sync", json={}), "author's sync")
        assert team.author.db.conn.execute("SELECT state FROM plans WHERE id=?",
                                           (team.author_plan,)).fetchone()["state"] == "taken"
    built = ok(press_build(team, jon, doc, board_rev(team, jon, doc)), "Jon's Build")
    assert built["ownership"]["build"]["by"]["id"] == jon.sub
    assert imported(jon, doc) == [(built["plan_id"], built["session"], "approved")]
    kinds = [e["event"].rsplit(".", 1)[-1] for e in team.lib.audit("")
             if e.get("detail", {}).get("doc_id") == doc]
    assert {"design_taken", "design_assigned", "design_build_claimed"} <= set(kinds), kinds


def test_a_builder_whose_progress_showed_a_worker_running_stops_it_and_releases(team, monkeypatch):
    from backend.pro_api import analysis_ownership

    from brindle import plan_progress
    from brindle.db import Task

    doc = approved_plan(team)
    priya = team.priya
    built = ok(press_build(team, priya, doc, board_rev(team, priya, doc)), "Priya's Build")
    pid, root = built["plan_id"], built["session"]
    # Her supervisor's worker on w1, in a worktree of its own, at work; its process is a row (as the
    # supervisor's), so stopping it stops nothing.
    monkeypatch.setattr(agents, "_stop", lambda db_, a: None)
    with team.at(priya):
        session_ws = priya.db.get_agent(root).workspace_id
        ws = workspaces.create(priya.db, str(priya.repo), "plan-w1", "main", fetch=False, run_setup=False).workspace
        (Path(ws.path) / "notes" / "one.txt").write_text("one: done\n")
        _git("-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-qam", "w1", cwd=ws.path)
        priya.db.add_agent(Agent("a_w1", ws.id, "developer", "claude", root, "assign", "processing", "%3", None,
                                 time.time()))
        priya.db.add_task(Task("t_w1", str(priya.repo), "a_w1", root, session_ws, "developer", "w1", "assign", 1,
                               None, None, None, None, "started", time.time()))
        priya.db.conn.execute("INSERT INTO plan_tasks (plan_id, worker_id, task_id) VALUES (?,?,?)",
                              (pid, "w1", "t_w1"))
        priya.db.conn.commit()
        assert plan_progress.publish_progress(priya.db, pid) is True
    assert analysis_ownership._running(
        {"progress": team.lib.store.get_analysis_doc_item(doc, analysis_ownership.PROGRESS)})
    # The Library heard w1 is working; "Stop workers and release" stops it, reports that, and releases.
    with team.at(priya):
        released = ok(priya.app.post(f"/v1/library/designs/{doc}/ownership/release",
                                     json={"expected_owner": priya.sub, "stop_workers": True}), "release")
    block = released["ownership"]
    assert block["owner"] is None and block["build"] is None
    assert block["last_release"]["branches"] == [{"worker": "w1", "name": ws.branch, "pushed": False}]
    assert [s for _, _, s in imported(priya, doc)] == ["taken"]


def test_a_plan_shared_without_its_repository_key_is_buildable_once_its_owner_syncs_again(team):
    doc = approved_plan(team, no_org_key=True)
    priya = team.priya
    # The Library holds no key for the plan's repository: no teammate's checkout can be matched to it.
    refused = press_build(team, priya, doc, board_rev(team, priya, doc))
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "not_cloned", refused.text
    # The owner's next sync, with the org key back, finds the Library without it and sends it.
    with team.at(team.author):
        ok(team.author.app.post(f"/v1/plans/{team.author_plan}/sync", json={}), "the owner's next sync")
    built = ok(press_build(team, priya, doc, board_rev(team, priya, doc)), "Priya's Build")
    assert imported(priya, doc) == [(built["plan_id"], built["session"], "approved")]
