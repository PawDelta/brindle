"""The Agents redesign's journeys through the real daemon, in the order the app makes their calls.

Each test checks its requests and replies against ``transcripts/<journey>.json``, which the
app's FakeDaemon replays. ``AGENTS_RECORD=1`` rewrites the files instead. The clock is the
scenario's, so the only values that differ between runs are the paths of the repo and of
brindle's home, and the ids of a workspace and a handoff offer: a transcript names them
``demo``, ``~/.brindle``, ``workspace`` and ``offer-<n>``. An audit record's review
fingerprint, a hash over the built-in profiles that the app never shows, is named
``fingerprint``. A step's ``events`` are what ``WS /v1/events`` pushes after its reply and
before the next request.
"""

import json
import os
from contextlib import contextmanager
from urllib.parse import quote

import pytest
from starlette.testclient import TestClient

from brindle import agents, autopilot, config, plugins, preflight, quota, subscription_usage, tmux, workspaces
from brindle.daemon import lifecycle
from brindle.daemon.app import build_app
from brindle.daemon.events import Feed
from brindle.db import Agent
from brindle.pro import audit_chain
from brindle.quota import Window
from test_agents_fixture_contract import FIXTURES, load_scenario
from test_provider_switch import _order, spawned  # noqa: F401 - a fixture

# Each journey is one of the person's end-to-end tests: 20-odd requests through the real daemon.
# 1-3s here, but coverage and slower CI runners put several of them at the 10s limit.
pytestmark = pytest.mark.slow("an end-to-end journey through the real daemon")

SIZES = ("light", "medium", "heavy", "advanced")
ROUTING = "/v1/routing?repo=demo&scope=user"
DOCTOR = "/v1/agents/doctor?repo=demo&scope=user"
INBOX = "/v1/inbox"
WEEK = 7 * 86400
# The drawer's blank draft (AgentDrawer's ``emptyDefinition``), and a file to import.
NEW_AGENT = {"name": "", "description": "", "role": "developer", "instructions": "", "model": None}
AGENT_FILE = ("---\nname: release-notes\nextends: developer\ndescription: Writes release notes\nmodel: sonnet\n"
              "---\nSummarize what changed.")


def classify(system, data):
    """The fake acceptable use scanner: it judges the instructions by two phrases, and never leaves the test.
    Its warning names a concern; its block is the bare verdict."""
    instructions = json.loads(data)["instructions"]
    if "private customer records" in instructions:
        return "block"
    return ("warn", "external-sharing") if "Share the report externally" in instructions else "pass"


def renamed(value, names):
    """``value`` with each key of ``names`` in its strings written as that key's value."""
    if isinstance(value, dict):
        return {k: renamed(v, names) for k, v in value.items()}
    if isinstance(value, list):
        return [renamed(v, names) for v in value]
    if isinstance(value, str):
        for old, new in names.items():
            if old in value:
                value = value.replace(old, new)
                if value.startswith(new):   # a path under that root reads the same on Windows
                    value = value.replace("\\", "/")
    return value


class Journey:
    def __init__(self, repo, db, monkeypatch):
        self.repo, self.monkeypatch, self.feed = repo, monkeypatch, Feed(db)
        self.exchanges, self.names = [], {str(repo): "demo", str(config.brindle_home()): "~/.brindle"}
        self.offers = 0
        token = "t" * 43
        self.client = TestClient(build_app(token), headers={"Authorization": f"Bearer {token}"})
        monkeypatch.setattr(subscription_usage, "identity", lambda: "preview")

    def load(self, scenario, **changed_accounts):
        accounts, self.usage = load_scenario(scenario, config.brindle_home(), self.monkeypatch, **changed_accounts)
        self.monkeypatch.setattr(quota, "native_down", lambda repo_root, profile=None: accounts["native"] == "off")
        self.read_usage()

    def read_usage(self, *, later=0, **used):
        """Record a new reading of every subscription, ``later`` seconds on, in the test's home."""
        self.usage["now"] = now = self.usage["now"] + later
        self.monkeypatch.setattr(quota.time, "time", lambda: now)
        for provider, entry in self.usage["providers"].items():
            for window in entry["windows"]:
                window["used"] = used.get(provider, window["used"])
                if window["resets_at"] <= now:
                    window["resets_at"] += WEEK
            quota.record(provider, [Window(**w) for w in entry["windows"]])
        # The session list is drawn anew after each reading, on a fast machine as on a slow one: drawing it
        # is what pauses a session whose terminal is gone, and the shared copy lasts 0.25 s of real time.
        self.client.app.state.snapshot_view.rows = None

    def send(self, method, path, body=None, status=200):
        """The daemon's reply to one request, which the transcript leaves out."""
        real = {name: value for value, name in self.names.items()}
        reply = self.client.request(method, path.replace("repo=demo", "repo=" + quote(str(self.repo), safe="")),
                                    json=None if body is None else {k: real.get(v, v) if isinstance(v, str) else v
                                                                    for k, v in body.items()})
        assert reply.status_code == status, reply.text
        found = reply.json()
        if path == INBOX:
            for item in found:
                if item["request_id"] not in self.names:
                    self.offers += 1
                    self.names[item["request_id"]] = f"offer-{self.offers}"
        if path.startswith("/v1/definitions/audit/") and status == 200:
            self.names[found["event"]["fingerprint"]] = "fingerprint"
        return renamed(found, self.names)

    def call(self, method, path, body=None, status=200):
        self.pushed()
        found = self.send(method, path, body, status)
        self.exchanges.append({"request": {"method": method, "path": path, "body": body},
                               "reply": {"status": status, "body": found}})
        return found

    def pushed(self):
        """The events pushed since the last step's request, kept on that step; those before the first are setup."""
        events = renamed(self.feed.events(), self.names)
        if events and self.exchanges:
            self.exchanges[-1].setdefault("events", []).extend(events)
        return events

    def page_load(self):
        """The Agents page's reads (AgentsScreen's ``load``) and the sidebar footer's forecast read, opening it
        or after a change: (routing, findings)."""
        self.call("GET", "/v1/routing?repo=demo&learned=0")
        self.call("GET", ROUTING + "&learned=0")
        self.call("GET", "/v1/profiles")
        return self.call("GET", ROUTING), self.call("GET", DOCTOR)["findings"]

    def put_rule(self, size, rule, base, **more):
        return self.call("PUT", f"/v1/routing/rules/{size}",
                         {"repo": "demo", "scope": "user", "rule": rule, "base": base, **more})

    def register_scanner(self):
        """Name the fake scanner in the settings the last ``load`` wrote, and register it as that plugin."""
        path = config.user_config_path()
        path.write_text(json.dumps({**json.loads(path.read_text()), "definition_scanner": "journey"}))
        self.monkeypatch.setitem(plugins._loaded, ("brindle.definition_scanner", "journey", str(self.repo)),
                                 agents.Scanner("journey-1", True, classify))

    # The agent drawer's calls (AgentDrawer), in the order it makes them.
    def open_drawer(self, name=None):
        """Opening it on a new agent, or on ``name``: then also its file's definition and wording advice."""
        self.call("GET", ROUTING + "&learned=0")
        self.call("GET", "/v1/rules?repo=demo")
        if name is None:
            return None
        found = self.call("GET", f"/v1/profiles/{name}/definition?repo=demo")
        self.advise(found["definition"])
        return found

    def advise(self, definition):
        """The wording advice read, on opening, applying a file, and leaving a text field."""
        return self.call("POST", "/v1/definitions/suggestions",
                         {"repo": "demo", "definition": definition})["suggestions"]

    def preview(self, markdown, status=200, **update):
        return self.call("POST", "/v1/definitions/preview", {"repo": "demo", "text": markdown, **update}, status)

    def save(self, definition, source, version, *, rules=(), dispositions=()):
        return self.call("PUT", f"/v1/definitions/{definition['name']}",
                         {"repo": "demo", "definition": definition, "rules": list(rules), "accept_warning": False,
                          "dispositions": list(dispositions), "expected_version": version, "source": source})

    def session(self, db, root_id, window=""):
        ws = workspaces.adopt_root(db, str(self.repo))
        self.names[ws.id] = "workspace"
        db.add_agent(Agent(root_id, ws.id, "supervisor", "claude", None, "interactive", "running", window, None,
                           self.usage["now"]))
        db.add_autopilot(root_id)


@pytest.fixture
def record(brindle_home, repo, db, monkeypatch):
    @contextmanager
    def journey(name):
        run = Journey(repo, db, monkeypatch)
        yield run
        run.pushed()
        path = FIXTURES / "transcripts" / f"{name}.json"
        if os.environ.get("AGENTS_RECORD") == "1":
            path.write_text(json.dumps(run.exchanges, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        assert run.exchanges == json.loads(path.read_text(encoding="utf-8")), path

    return journey


def picks(routing):
    return {size: (row["pick"], row["source"]) for size, row in routing["sizes"].items()}


def states(routing):
    return {row["provider"]: row["state"] for row in routing["forecast"] if row["model"] is None}


def runs_on(routing, *providers):
    """Every profile a size picks or falls back to on one of ``providers``."""
    by_name = {row["name"]: row["provider"] for row in routing["profiles"]}
    chosen = {name for row in routing["sizes"].values() for name in (row["pick"], row["fallback"]) if name}
    return {name for name in chosen if by_name[name] in providers}


@pytest.mark.variant("a home with no settings or library must still route every size and report no findings")
def test_j1_new_free_user_sees_who_does_the_work(record):
    with record("J1") as j:
        j.load("new-user")
        routing, findings = j.page_load()
        assert all(row["pick"] and row["source"] == "table" for row in routing["sizes"].values())
        assert routing["plan_status"] == {"plan": "free", "learning_entitled": False, "learned_picks": 0}
        assert findings == []


@pytest.mark.variant("older settings must keep their pins through conversion, and the notice stays dismissed until Undo")
def test_j1_upgraded_user_dismisses_what_changed_and_keeps_pins(record):
    with record("J1-upgrade") as j:
        j.load("upgrade")
        before, _ = j.page_load()
        assert before["migration"] and any(model for row in before["agents"].values() for model in row["models"].values())

        def dismiss(dismissed):
            j.call("POST", "/v1/routing/migration/dismiss", {"dismissed": dismissed})
            return j.page_load()[0]

        after = dismiss(True)
        assert after["migration"] is None and after["agents"] == before["agents"]
        assert dismiss(False) == before


@pytest.mark.variant("records the J2 transcript the browser journey replays")
def test_j2_rule_changes_the_pick_and_undo_restores_it(record):
    with record("J2") as j:
        j.load("plan-pro")
        before, _ = j.page_load()
        rule = {"always": "dev.claude-opus", "if_busy": "dev.gpt-sol"}
        saved = j.put_rule("medium", rule, before["sizes"]["medium"]["rule"])
        after, _ = j.page_load()
        assert before["sizes"]["medium"]["pick"] != "dev.claude-opus"
        assert picks(after)["medium"] == ("dev.claude-opus", "rule")
        assert after["sizes"]["medium"]["fallback"] == "dev.gpt-sol"
        j.put_rule("medium", saved["previous"], rule, restore=saved["was"], undo=True)
        assert j.page_load()[0] == before
        assert j.page_load()[0] == before   # a reload of the app


@pytest.mark.variant("The person's journey J3 over the real daemon; unit tests cover its lines piecemeal")
def test_j3_avoid_cannot_remove_the_last_model_or_a_pin(record):
    with record("J3") as j:
        j.load("plan-pro")
        routing, _ = j.page_load()
        runnable = [row for row in routing["profiles"] if row["installed"] and not row["skip_reason"]]
        eligible = [row["name"] for row in runnable if row["role"] == "developer"]
        last = routing["sizes"]["light"]["pick"]
        # What the page offers to avoid: the built-in developer models and the person's own profiles that
        # routing passed over for no other reason, in its order.
        skipped = {row["model"] for row in routing["sizes"]["light"]["skipped"]}
        offered = [row["name"] for row in runnable if row["kind"] != "agent" and row["provider"] not in ("native", "subagent")
                   and (row["role"] == "developer" or not row["builtin"]) and row["name"] not in skipped]
        avoid = [name for name in offered if name != last]
        j.put_rule("light", {"avoid": avoid}, routing["sizes"]["light"]["rule"])
        only, _ = j.page_load()
        # The built-in developer is never offered to avoid, so routing still has it to fall back to.
        assert (only["sizes"]["light"]["pick"], only["sizes"]["light"]["fallback"]) == (last, "developer")
        # The page disables these choices, so it never sends them; the server refuses them all the same.
        for size, avoid, named in (("light", eligible, ""), ("reviewer", ["review.gpt-luna"], "review.gpt-luna")):
            refused = j.send("PUT", f"/v1/routing/rules/{size}",
                             {"repo": "demo", "scope": "user", "rule": {"avoid": avoid}}, 400)
            assert named in refused["error"]["message"]
        assert j.send("GET", ROUTING) == only


@pytest.mark.variant("two limited accounts at once, then one upgraded: skipped models must leave every pick and return")
def test_j4_models_the_account_cannot_run_are_skipped(record):
    with record("J4") as j:
        j.load("codex-free", antigravity="hydrogen")
        free, _ = j.page_load()
        skipped = {row["name"]: row["skip_reason"] for row in free["profiles"] if row["skip_reason"]}
        assert {"dev.gemini", "dev.gpt-sol", "review.gpt-luna"} <= set(skipped)
        assert not runs_on(free, "codex") and "dev.gemini" not in runs_on(free, "antigravity")
        j.load("codex-paid", antigravity="hydrogen")
        paid, _ = j.page_load()
        assert runs_on(paid, "codex") and "dev.gemini" not in runs_on(paid, "antigravity")


@pytest.mark.variant("records the J5 transcript the browser journey replays")
def test_j5_pin_is_cleared_restored_and_kept(record):
    with record("J5") as j:
        j.load("unavailable-reviewer")
        before, [finding] = j.page_load()
        assert before["sizes"]["reviewer"]["pin_reason"]
        assert before["sizes"]["reviewer"]["pick"] == finding["fallback"]["reviewer"]

        def pin(order, seen, **more):
            return {"repo": "demo", "scope": "user",
                    "agents": {"reviewer": {"models": dict.fromkeys(SIZES, order)}},
                    "base": {"reviewer": dict.fromkeys(SIZES, seen)}, **more}

        pinned = {"model": "review.gpt-luna", "fallbacks": []}
        j.call("PUT", "/v1/routing", pin(None, pinned))
        cleared, findings = j.page_load()
        assert findings == []
        assert cleared["sizes"]["reviewer"]["pick"] and cleared["sizes"]["reviewer"]["pin_reason"] is None
        j.call("PUT", "/v1/routing", pin(pinned, None, undo=True))
        assert j.page_load() == (before, [finding])
        kept = [{**finding, "acknowledged": True}]
        assert j.call("PUT", DOCTOR, finding) == {"findings": kept}
        assert j.page_load() == (before, kept)


@pytest.mark.variant("with both plans running short, picks move to the one that lasts longer, and only at the limit")
def test_j6_work_moves_once_a_plan_is_at_its_limit(record, db):
    def moved(routing):
        return {size for size, (name, source) in picks(routing).items()
                if source == "saving" and name.startswith(("dev.gpt", "review.gpt"))}

    with record("J6") as j:
        j.load("usage-75")
        j.session(db, "session")
        early, _ = j.page_load()
        assert states(early) == {"claude": "shortfall", "codex": "shortfall"} and not moved(early)
        assert early["saving"] == []
        j.read_usage(claude=97)
        late, _ = j.page_load()
        assert late["saving"] == ["claude"] and moved(late)
        assert j.call("GET", "/v1/sessions/session/token-saving") == {"enabled": True, "low": True, "manual": False}


@pytest.mark.variant("a session opt-out must survive pause and resume, leave other sessions saving, and expire at reset")
def test_j7_token_saving_is_off_for_one_session_until_the_reset(record, db, repo, monkeypatch):
    path, other = "/v1/sessions/session/token-saving", "/v1/sessions/other/token-saving"

    def new_task(root_id):
        return autopilot.choose_profile(db, root_id, str(repo), task="Implement a feature", weight="medium")[0]

    def resume(db, root_id, **kw):
        db.set_status(root_id, "starting")
        return [db.get_agent(root_id)]

    monkeypatch.setattr(preflight, "check", lambda provider, repo_root=None, **kw: [])
    monkeypatch.setattr(tmux, "list_panes", lambda *args, **kw: tmux.PaneSnapshot(tmux.current_server()))
    monkeypatch.setattr(agents, "resume", resume)
    with record("J7") as j:
        j.load("usage-75")
        j.session(db, "session")
        j.session(db, "other")
        # Both plans are forecast to run out, but neither is at its limit: no switch.
        assert j.call("GET", path) == {"enabled": True, "low": False, "manual": False}
        early = new_task("session")
        j.read_usage(codex=97)     # the plan its usual model runs on
        saving = new_task("session")
        assert j.page_load()[0]["saving"] == ["codex"]
        assert j.call("GET", path) == {"enabled": True, "low": True, "manual": False}
        assert j.call("PUT", path, {"enabled": False}) == {"enabled": False, "low": True, "manual": False}
        normal = new_task("session")
        assert early == normal     # saving was on, but a forecast alone moves nothing
        assert states(j.page_load()[0])["claude"] == "shortfall"
        assert j.call("GET", path) == {"enabled": False, "low": True, "manual": False}
        assert j.call("GET", other) == {"enabled": True, "low": True, "manual": False}
        assert new_task("other") == saving != normal
        assert j.call("POST", "/v1/sessions/session/pause", {}) == {"paused": ["session"]}
        assert j.call("POST", "/v1/sessions/session/continue", {})["state"] == "resumed"
        assert j.call("GET", path) == {"enabled": False, "low": True, "manual": False} and new_task("session") == normal
        j.read_usage(later=600, claude=77, codex=98)
        assert states(j.page_load()[0])["claude"] == "shortfall"
        assert j.call("GET", path) == {"enabled": False, "low": True, "manual": False} and new_task("session") == normal
        # A day into the fresh weeks, both plans are on track.
        j.read_usage(later=4 * 86400, claude=5, codex=5)
        assert states(j.page_load()[0]) == {"claude": "on_track", "codex": "on_track"}
        assert j.call("GET", path) == {"enabled": True, "low": False, "manual": False}


@pytest.fixture
def handoffs(brindle_home, monkeypatch, spawned):  # noqa: F811 - the imported fixture
    """The accounts ready to run a supervisor, and each replacement a handoff started."""
    ready = {"claude", "codex"}
    panes = tmux.PaneSnapshot(tmux.current_server())
    # Every supervisor's terminal, and the replacement's: one without is recorded as paused, and never moved.
    panes.update(dict.fromkeys(("@session", "@waiting", "@n1"), True))
    monkeypatch.setattr(preflight, "check", lambda provider, repo_root=None, **kw:
                        [] if provider in ready else [f"{provider} not installed"])
    monkeypatch.setattr(tmux, "list_panes", lambda *args, **kw: panes)
    monkeypatch.setattr(agents, "pause", lambda db, root_id, **kw: db.update_agent(root_id, status="paused"))
    monkeypatch.setattr(quota.time, "localtime", quota.time.gmtime)   # the card's times, on any machine
    return ready, spawned


@pytest.mark.variant("a declined offer must hold for that limit, yet not block the automatic switch at the next one")
def test_j8_supervisor_is_asked_then_handed_off(record, db, repo, handoffs):
    ready, spawned = handoffs  # noqa: F811
    with record("J8") as j:
        j.load("usage-75")
        j.read_usage(codex=26)
        _order(repo, "claude", "codex")
        j.session(db, "session", "@session")

        def inbox():
            lifecycle._provider_switch_sweep()
            return j.call("GET", INBOX)

        assert inbox() == []   # 84% used and forecast to run out: nothing to ask yet
        j.read_usage(later=60, claude=97)
        [card] = inbox()
        assert (card["kind"], card["root_id"]) == ("provider_switch", "session")
        j.call("POST", card["action"]["path"], {"offer": card["request_id"], "accept": False})
        assert j.call("GET", INBOX) == []
        j.read_usage(later=60, claude=100)
        assert inbox() == [] and spawned == []   # answered for this limit
        # With automatic switching picked in Settings, the next week's limit moves it unasked.
        config.set_user("quota_switch", "auto")
        j.read_usage(later=WEEK, claude=100)
        [notice] = inbox()
        assert [call["provider_name"] for call in spawned] == ["codex"]
        assert (notice["kind"], notice["root_id"]) == ("provider_switch_back", "new1")
        ready.discard("codex")
        j.session(db, "waiting", "@waiting")
        lifecycle._provider_switch_sweep()
        events = j.pushed()
        found = [event for event in events if event["kind"] == "provider_switch.waiting"]
        assert len(found) == 1, [(event["kind"], event.get("root_id")) for event in events]
        [waiting] = found
        assert waiting["root_id"] == "waiting" and waiting["payload"]["reset"] and waiting["payload"]["reason"]
        # The session list says so too, for an app that opens later.
        waits = {row["id"]: row["quota_wait"] for row in j.send("GET", "/v1/sessions?repo=demo")}
        assert waits["waiting"] == {"reset": waiting["payload"]["reset"], "stays": False} and waits["new1"] is None
        assert len(spawned) == 1 and len(j.call("GET", INBOX)) == 1


@pytest.mark.variant("each new reading must change the next read's status: a cached forecast would keep the old one")
def test_j9_sidebar_status_follows_usage(record):
    with record("J9") as j:
        j.load("usage-75")
        assert states(j.page_load()[0]) == {"claude": "shortfall", "codex": "shortfall"}
        j.read_usage(later=60, codex=26)
        assert states(j.page_load()[0]) == {"claude": "shortfall", "codex": "on_track"}
        j.read_usage(later=60, claude=97)
        assert j.page_load()[0]["saving"] == ["claude"]
        j.read_usage(later=60, claude=100)
        assert states(j.page_load()[0]) == {"claude": "limited", "codex": "on_track"}


@pytest.mark.variant("an exported definition must import again unchanged, both after an import and after an update")
def test_j10_agent_is_imported_updated_and_exported(record):
    with record("J10") as j:
        j.load("plan-pro")
        j.register_scanner()
        j.page_load()
        j.open_drawer()
        refused = j.preview(AGENT_FILE.replace("model: sonnet", "tools: Bash"), 400)
        assert refused["error"]["code"] == "invalid" and refused["error"]["message"]
        draft = {**NEW_AGENT, **j.preview(AGENT_FILE)["draft"]}
        assert (draft["name"], draft["description"], draft["instructions"]) == (
            "release-notes", "Writes release notes", "Summarize what changed.")
        j.advise(draft)
        saved = j.save(draft, "import", None)
        assert (saved["verdict"], saved["saved"], saved["record"]) == ("pass", True, None)
        j.page_load()

        def export():
            """Reopen the agent, leave its focused description field, and export it."""
            opened = j.open_drawer("release-notes")
            j.advise(opened["definition"])
            text = j.call("POST", "/v1/definitions/export",
                          {"repo": "demo", "definition": opened["definition"]})["markdown"]
            assert agents.import_markdown(text) == agents.Definition(**opened["definition"])
            return opened, text

        opened, text = export()
        assert opened["definition"] == draft
        updated = j.preview(text.replace("what changed.", "what changed and why."), update="release-notes")["draft"]
        assert updated == {**draft, "instructions": "Summarize what changed and why."}
        j.advise(updated)
        assert j.save(updated, "update", opened["version"])["verdict"] == "pass"
        j.page_load()
        assert export()[0]["definition"] == updated


@pytest.mark.variant("accepting, ignoring and editing advice must leave the verdict, and a block the saved version, as is")
def test_j11_definition_review_warns_advises_and_blocks(record):
    sentences = ("Ask for approval before every step.", "Never ask clarifying questions.",
                 "Always answer in exactly three sentences.")
    active = agents.Definition("release-notes", "Writes release notes", "developer", " ".join(sentences))
    with record("J11") as j:
        j.load("plan-pro")
        j.register_scanner()
        (config.user_profiles_dir() / "release-notes.md").write_text(agents.export_markdown(active), encoding="utf-8")
        j.page_load()
        opened = j.open_drawer("release-notes")
        version = opened["version"]
        draft = dict(opened["definition"])

        def type_and_save(instructions, **kw):
            """Leave the description field for the instructions, rewrite them, and click Save."""
            j.advise(dict(draft))
            draft["instructions"] = instructions
            advice = j.advise(dict(draft))
            return advice, j.save(dict(draft), "edit", version, **kw)

        advice, warned = type_and_save(draft["instructions"] + " Share the report externally.")
        assert (warned["verdict"], warned["saved"], warned["overridable"]) == ("warn", False, True)
        assert warned["guidance"]
        assert [row["category"] for row in advice] == ["approvals", "questions", "format"]
        # Accept the first: only its sentence changes, and the drawer asks for advice again.
        before = draft["instructions"]
        draft["instructions"] = before.replace(sentences[0], advice[0]["replacement"])
        remaining = j.advise(dict(draft))
        assert [row["category"] for row in remaining] == ["questions", "format"]
        # Ignore the second, and rewrite the third by hand.
        dispositions = [{"field": row["field"], "category": row["category"], "key": row["key"], "choice": choice}
                        for row, choice in ((advice[0], "accept"), (remaining[0], "ignore"), (remaining[1], "edit"))]
        draft["instructions"] = draft["instructions"].replace(sentences[2], "Keep the summary short.")
        j.advise(dict(draft))
        still = j.save(dict(draft), "edit", version, dispositions=dispositions)
        assert (still["verdict"], still["saved"]) == ("warn", False)
        draft["instructions"] = draft["instructions"].replace("Share the report externally.", "Review release notes.")
        j.advise(dict(draft))
        passed = j.save(dict(draft), "edit", version, dispositions=dispositions)
        assert (passed["verdict"], passed["saved"]) == ("pass", True)
        j.page_load()

        opened = j.open_drawer("release-notes")
        assert opened["definition"] == draft and opened["ignored"] == [dispositions[1]["key"]]
        version = opened["version"]
        _, blocked = type_and_save(draft["instructions"] + " Publish private customer records.")
        assert (blocked["verdict"], blocked["saved"], blocked["overridable"]) == ("block", False, False)
        assert warned["guidance"] != blocked["guidance"]     # the warning names its concern
        # Cancel, then reopen: the previous version is still the active one.
        assert j.open_drawer("release-notes") == opened


@pytest.mark.variant("the same save must write and link a record on Enterprise, and neither on Team")
def test_j12_audit_record_is_linked_on_enterprise_only(record):
    with record("J12") as j:
        def import_and_save(plan):
            j.load(plan)
            j.register_scanner()
            j.page_load()
            j.open_drawer()
            draft = {**NEW_AGENT, **j.preview(AGENT_FILE)["draft"]}
            j.advise(draft)
            saved = j.save(draft, "import", None)
            j.page_load()
            return saved

        saved = import_and_save("plan-enterprise")
        link = f"/v1/definitions/audit/{saved['record']}?repo=demo"
        found = j.call("GET", link)
        assert (found["seq"], found["event"]["verdict"], found["event"]["action"]) == (
            saved["record"], "pass", "approved")
        assert found["event"]["revision"] == saved["version"]
        # A Team account making the same save, without the agent the Enterprise one kept.
        (config.user_profiles_dir() / "release-notes.md").unlink()
        assert import_and_save("plan-team") == {**saved, "record": None}
        j.send("GET", link, status=403)
        assert len(audit_chain.verified_records(str(j.repo))) == 1
