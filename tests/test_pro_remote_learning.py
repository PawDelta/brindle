"""The cloud learner: what it sends, what it never sends, and how it falls
back (to no suggestion: the learner only ever runs on the server)."""
import json
import time
from dataclasses import replace

import pytest

from brindle import plugins
from brindle.learning import Outcome, TaskInfo
from brindle.pro import auth, credentials
from brindle.pro import learning as cloud
from brindle.pro.learning import CloudLearner
from pro_fixtures import (  # noqa: F401 - fixtures
    BASE, backend, claims, fixed_identity, pro_env, sign, signing_key, token,
)

REPO = "/work/secret-client-project"
TEXT = "Fix the crash in src/zebra_module.py on branch feat/zebra-hotfix"
FILES = ("src/zebra_module.py", "tests/test_zebra.py")
AGENT = "worker-zebra-7"
FORBIDDEN = ("zebra", "src/", "tests/", "secret-client-project", "/work", "feat/", AGENT,
             "claude", "opus", "Fix the crash")
COSTS = {"developer": 2, "reviewer": 3, "cheap": 0}


def task(agent_id=AGENT, profile="developer", weight="heavy", text=TEXT, files=FILES):
    return TaskInfo(repo_root=REPO, task=text, files=tuple(files), weight=weight,
                    agent_id=agent_id, profile=profile, provider="claude", model="claude-opus-4",
                    started_at=time.time() - 60)


@pytest.fixture
def remote(backend):
    """The fake backend plus the hosted-learning endpoints."""
    backend.records, backend.suggests = [], []
    backend.suggest_pick = None
    backend.suggest_note = None

    def record(form, headers):
        if not backend._bearer(headers):
            return 401, {"error": "invalid_token"}
        backend.records.append(dict(form))
        return 200, {"recorded": True, "applied": form["event"] == "merged"}

    def suggest(form, headers):
        if not backend._bearer(headers):
            return 401, {"error": "invalid_token"}
        backend.suggests.append(dict(form))
        pick = backend.suggest_pick or form["default"]
        over = pick != form["default"]
        reply = {"profile": pick, "overrode": over,
                 "reason": "cheaper and as good" if over else None, "key_id": form["key_id"]}
        if backend.suggest_note is not None:
            reply["note"] = backend.suggest_note
        return 200, reply

    backend.routes["POST /learning/record"] = record
    backend.routes["POST /learning/suggest"] = suggest
    return backend


def login_as(backend, store, features=("learning",)):
    t = backend.issue()
    store.save({"access_token": t["access_token"], "refresh_token": t["refresh_token"],
                "access_expires_at": time.time() + 900, "base_url": BASE,
                "entitlement": sign(backend.key, claims(features=list(features)))})


@pytest.fixture
def parts(tmp_path, remote, fixed_identity):
    store = credentials.FileStore(tmp_path / "pro")
    secrets_ = credentials.FileStore(tmp_path / "pro", account="learning-keys")
    login_as(remote, store)
    return store, secrets_


def make(parts, backend, **kw):
    store, secrets_ = parts
    kw.setdefault("cost", lambda n: COSTS.get(n, 2))
    return CloudLearner(REPO, client=auth.Client(BASE, backend), store=store,
                        key_store=secrets_, start_thread=kw.pop("start_thread", False), **kw)


def no_forbidden(body):
    blob = json.dumps(body)
    for s in FORBIDDEN:
        assert s not in blob, s


# -- payloads ---------------------------------------------------------------------------------


def test_record_payload_keys_and_contents(parts, remote):
    lr = make(parts, remote)
    lr.record(replace(task(), agent="qa"), Outcome("reported", wall_seconds=12.5))
    lr.record(task(), Outcome("review", approved=False))
    lr.record(task(), Outcome("escalated"))
    lr.record(task(), Outcome("merged", checks_passed=True, tokens=1234, wall_seconds=61.5))
    lr.record(task(agent_id="rev-1", profile="reviewer-codex"),
              Outcome("verdict", approved=True, wall_seconds=9.5))
    lr.record(task(agent_id="rev-2", profile="reviewer"),
              Outcome("no_verdict", wall_seconds=14.0))
    lr.flush()
    reported, review, escalated, merged, verdict, no_verdict = remote.records
    assert set(review) == {"org_id", "key_id", "repo_key", "agent_ref", "profile", "weight", "features", "event",
                           "approved", "checks_passed", "review_rounds", "escalations",
                           "tokens", "wall_seconds"}
    assert set(verdict) == set(review)
    assert set(reported) == set(escalated) == set(merged) == set(no_verdict) == set(review) - {"approved"}
    assert reported["event"] == "reported" and reported["wall_seconds"] == 12.5
    assert review["approved"] is False and review["event"] == "review"
    assert (review["org_id"], review["key_id"]) == ("org_1", "k1")
    assert merged == {**merged, "profile": "developer", "weight": "heavy", "event": "merged",
                      "checks_passed": True, "review_rounds": 1, "escalations": 1,
                      "tokens": 1234, "wall_seconds": 61.5}
    assert verdict == {**verdict, "profile": "review.gpt", "weight": "heavy", "event": "verdict",
                       "approved": True, "wall_seconds": 9.5, "features": merged["features"]}
    assert verdict["agent_ref"] != merged["agent_ref"]
    assert no_verdict == {**no_verdict, "profile": "reviewer", "weight": "heavy",
                          "event": "no_verdict", "wall_seconds": 14.0}
    dec = type("D", (), {"baseline_profile": "developer", "learned": True})()
    key = cloud.OrgKey("org_1", "k1", b"0" * 32)
    assert "baseline_profile" in cloud.record_payload(key, "id", task(), Outcome("merged"), decision=dec, cost=lr.cost)
    assert "baseline_profile" not in cloud.record_payload(key, "id", task(profile="reviewer"),
                                                          Outcome("verdict", approved=True), decision=dec, cost=lr.cost)
    assert "baseline_profile" not in cloud.record_payload(key, "id", task(profile="reviewer"),
                                                          Outcome("no_verdict"), decision=dec, cost=lr.cost)
    for body in remote.records:
        no_forbidden(body)
        assert set(body) <= cloud.RECORD_KEYS


def test_new_signals_go_only_to_a_server_that_said_it_takes_them(parts, remote):
    plain = remote.routes["POST /learning/record"]

    def advertising(form, headers):
        status, reply = plain(form, headers)
        return status, {**reply, "signals": 1}

    remote.routes["POST /learning/record"] = advertising
    lr = make(parts, remote)
    done = Outcome("removed_unmerged", wall_seconds=5.0, cost_usd=0.42, failure="idle")
    lr.record(task(), done)
    lr.record(task(), done)
    lr.flush()
    before, after = remote.records
    assert not set(before) & cloud.SIGNAL_KEYS       # an older server 422s on these
    assert after["cost_usd"] == 0.42 and after["stalled"] is True and after["failure"] == "idle"
    no_forbidden(after)


def test_negotiated_model_signals_use_the_run_and_candidate_models(parts, remote, waited, monkeypatch):
    from brindle import profiles

    known = profiles.Profile("developer", "", "antigravity", "", model="gemini-4-argon-high")
    private = "account-specific-deployment"
    candidates = {"developer": known, "reviewer": replace(known, model=private),
                  "unpinned": replace(known, model=None)}
    monkeypatch.setattr(profiles, "load_profile", lambda name, root: candidates[name])
    lr = make(parts, remote)
    suggest = remote.routes["POST /learning/suggest"]
    remote.routes["POST /learning/suggest"] = lambda form, headers: (
        200, {**suggest(form, headers)[1], "signals": 2})
    record = remote.routes["POST /learning/record"]
    remote.routes["POST /learning/record"] = lambda form, headers: (
        200, {**record(form, headers)[1], "signals": 3})
    lr.suggest(task(), list(candidates))
    lr.suggest(task(), list(candidates))
    lr.record(task(), Outcome("reported"))
    lr.record(replace(task(), model="claude-sonnet-5-6[1m]"), Outcome("reported"))
    lr.record(replace(task(), model="claude-haiku-4-5-20251001"), Outcome("reported"))
    lr.record(replace(task(), model=private), Outcome("reported"))
    lr.record(replace(task(), model=None), Outcome("reported"))
    lr.record(replace(task(), provider="custom-provider"), Outcome("reported"))
    lr.flush()
    old, actual, dated, custom, unpinned, custom_provider = remote.records
    assert "provider" not in old and "model" not in old
    assert (actual["provider"], actual["model"]) == ("claude", "claude-sonnet-5-6")
    assert dated["model"] == "claude-haiku-4-5"
    assert custom["model"] == "other"
    assert unpinned["provider"] == "claude" and "model" not in unpinned
    assert "provider" not in custom_provider and "model" not in custom_provider
    lr.suggest(task(), list(candidates))
    lr.suggest(task(), list(candidates))
    first, level_two, supported, downgraded = remote.suggests
    assert all("models" not in body for body in (first, level_two, downgraded))
    assert supported["models"] == {
        "developer": {"provider": "antigravity", "model": "gemini-4-argon"},
        "reviewer": {"provider": "antigravity", "model": "other"},
    }
    assert private not in json.dumps(remote.records + remote.suggests)


def test_unsafe_and_rogue_profile_names_are_never_sent_or_followed(parts, remote):
    lr = make(parts, remote)
    lr.record(task(profile="my profile/../x"), Outcome("merged"))
    lr.flush()
    assert remote.records == []
    assert lr.suggest(task(), ["developer", "/etc/passwd"]) is None
    assert remote.suggests == []
    remote.routes["POST /learning/suggest"] = [(200, {"profile": "rogue"})]   # not among the candidates
    assert lr.suggest(task(), ["developer", "reviewer"]) is None


def test_records_are_sent_by_the_background_thread(parts, remote, db):
    # `db`: the database exists before the sender thread and this one both open it (a
    # terminal record is looked up by the sender and marked sent by this thread), so
    # neither makes its schema while the other waits on it.
    lr = make(parts, remote, start_thread=True)
    lr.record(task(), Outcome("merged"))
    assert lr.flush(5)
    assert len(remote.records) == 1


# -- repo_key and agent_ref ---------------------------------------------------------------------------


def test_the_legacy_install_secret_is_never_used(parts, remote, tmp_path):
    legacy = credentials.FileStore(tmp_path / "pro", account=credentials.LEARNING_SECRET)
    legacy.save({"secret": "ab" * 32})
    assert cloud.install_secret(legacy) == bytes.fromhex("ab" * 32)
    remote.key_status = (403, {"error": "entitlement_required"})
    lr = make(parts, remote)
    assert lr.suggest(task(), ["developer", "reviewer"]) is None
    lr.record(task(), Outcome("merged"))
    lr.flush()
    assert remote.records == [] and remote.suggests == []


# -- fallbacks ----------------------------------------------------------------------------------------


@pytest.fixture
def waited(monkeypatch):
    """suggest() waits for its request thread: these tests check what the
    server's answer did, which a slow machine could otherwise deliver only
    after suggest() stopped waiting and the test looked."""
    monkeypatch.setattr(cloud, "SUGGEST_TIMEOUT", None)


def fallback_case(parts, remote):
    lr = make(parts, remote)
    assert lr.suggest(task(), ["developer", "reviewer"]) is None   # brindle routes by weight
    lr.record(task(), Outcome("merged"))
    lr.flush()
    return lr


def test_offline_gives_no_suggestion(parts, remote, waited):
    remote.routes["POST /learning/suggest"] = [auth.TransportError("down")]
    lr = fallback_case(parts, remote)
    assert not lr.active()     # backs off instead of retrying every call
    assert remote.records == []


@pytest.mark.parametrize("status,error", [(429, "rate_limited"), (403, "entitlement_required")])
def test_server_refusals_give_no_suggestion(parts, remote, waited, status, error):
    remote.routes["POST /learning/suggest"] = [(status, {"error": error})]
    assert not fallback_case(parts, remote).active()


# -- wiring --------------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def fresh_plugins():
    plugins.reset()
    yield
    plugins.reset()


# -- brindle learning seed ------------------------------------------------------------------------------


def seed_history(db, root, n=3):
    """``n`` finished decisions (with task rows holding text and files), plus one still running."""
    from brindle.db import Task

    for i in range(n):
        tid, aid = f"t{i}", f"worker-zebra-{i}"
        db.add_task(Task(id=tid, repo_root=root, agent_id=aid, caller_id=None, caller_ws_id="ws",
                         profile="developer", task_text=TEXT, mode="x", isolate=1, branch="feat/zebra-hotfix",
                         done_when=None, files=json.dumps(list(FILES)), depends_on=None,
                         state="merged", created_at=time.time(), weight="heavy"))
        db.add_routing_decision(root, task_id=tid, agent_id=aid, weight=None, baseline_profile="reviewer",
                                profile="developer", learned=bool(i % 2))
        db.note_routing_outcome(aid, review=True, outcome="merged" if i != 1 else "removed_unmerged")
    db.add_routing_decision(root, task_id="running", agent_id="worker-running", weight="light",
                            baseline_profile="developer", profile="developer", learned=False)


@pytest.fixture
def seed_cli(parts, remote, repo, db, monkeypatch):
    from typer.testing import CliRunner

    from brindle import git
    from brindle.cli import app

    monkeypatch.setattr(cloud, "CloudLearner", lambda root, **kw: make(parts, remote))
    monkeypatch.chdir(repo)
    root = git.main_repo_root(str(repo))
    seed_history(db, root)
    return lambda: CliRunner().invoke(app, ["learning", "seed"]), root


def test_seed_marks_merged_as_checks_passed_and_carries_the_live_agent_ref(seed_cli, parts, remote):
    run, _ = seed_cli
    assert run().exit_code == 0
    by_event = {r["event"]: r for r in remote.records}
    assert by_event["merged"]["checks_passed"] is True
    assert by_event["removed_unmerged"]["checks_passed"] is False
    live = make(parts, remote)
    expect = {live.key(live.org()).agent_ref(f"worker-zebra-{i}") for i in range(3)}
    assert {r["agent_ref"] for r in remote.records} == expect


def test_seed_without_the_learning_entitlement_exits_nonzero(seed_cli, parts, remote):
    run, _ = seed_cli
    login_as(remote, parts[0], features=())
    res = run()
    assert res.exit_code != 0
    assert "learning entitlement" in res.output
    assert remote.records == []
