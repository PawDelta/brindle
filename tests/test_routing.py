"""Routing by weight: assign/handoff's `weight` picks an available profile for
the tier, after an explicit profile and a milestone's, before the default."""

import asyncio
import json
import shutil
import time

import pytest

from brindle import agents, autopilot, doctor, learning, mcp_server, plugins, quota, visual_offers, workspaces
from brindle.config import RepoConfig, load_repo_config, user_config_path
from brindle.db import Agent
from test_launch_health import detached, flag, launches  # noqa: F401 - fixtures: the real spawn, no CLI process
from test_merge_order import fake_spawn


class Picker(learning.LearningPlugin):
    def __init__(self, prefer=None, reason="its record is better", note=None):
        self.prefer, self.reason, self.asked, self.defaults = prefer, reason, [], []
        self.note = note

    def record(self, task, outcome):
        pass

    def suggest(self, task, candidates, default=None):
        self.asked.append((task, list(candidates)))
        self.defaults.append(default)
        if self.prefer not in candidates:
            return None
        self.last_reason = self.reason if self.prefer != default else None
        self.last_note = self.note if self.prefer == default else None
        return self.prefer


@pytest.fixture(autouse=True)
def clear_cache():
    plugins.reset()
    yield
    plugins.reset()


@pytest.fixture
def boss(db, repo, monkeypatch):
    (repo / ".brindle").mkdir(exist_ok=True)
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing",
                       "@0", None, time.time()))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    return ws


@pytest.fixture(autouse=True)
def everything_available(monkeypatch):
    monkeypatch.setattr("brindle.local_setup.memory_problem", lambda profile: None)
    # Every CLI is installed. Where one really is (claude, the conftest stand-in
    # on PATH), its own path: Windows asks that program its version, and
    # "/usr/bin/claude" isn't a file there.
    real_which = shutil.which
    monkeypatch.setattr("shutil.which", lambda cli: real_which(cli) or f"/usr/bin/{cli}")
    monkeypatch.setattr(quota, "headroom", lambda provider, cfg=None, repo_root=None: 100.0)


def config(repo, **kw):
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps(kw))


def choose(db, repo, requested=None, weight=None, why=None):
    return autopilot.choose_profile(db, "boss", str(repo), requested, "task", None, weight, why)


def install(monkeypatch, plugin):
    from brindle.pro import learning as pro_learning

    plugins.reset()
    monkeypatch.setattr(pro_learning, "CloudLearner", lambda repo_root: plugin)


@pytest.mark.parametrize("names,expected", [
    (["missing-worker", "developer"], "developer"),
    pytest.param(["missing-worker"], "dev.gpt", marks=pytest.mark.variant("failure path: an entirely missing routing tier cascades to the next heavier tier and remains a doctor warning")),
])
def test_unknown_routing_profiles_are_skipped_and_diagnosed_by_doctor(db, repo, boss, names, expected):
    path = user_config_path()
    path.write_text(json.dumps({"routing": {"light": names}}))
    why = []
    assert choose(db, repo, weight="light", why=why) == (expected, False)
    assert "missing-worker" not in why[0]
    if len(names) == 1:
        assert "every light candidate was out" in why[0]
    [check] = [c for c in doctor.routing_checks(load_repo_config(repo), str(repo))
               if c.name == "routing light"]
    assert check.level == doctor.WARN
    assert f"no profile missing-worker in {path}, skipped" in check.detail
    assert check.detail.startswith("developer (" if len(names) > 1 else "none configured (")


def test_invalid_weight_is_refused(db, repo, boss):
    with pytest.raises(autopilot.AutopilotError):
        choose(db, repo, weight="enormous")


@pytest.mark.variant("the reported bug: routing labelled dev.gemini as Gemini 4 Argon while the newest-model bump launched Gemini 4 Neon")
def test_priors_current_names_routing_label_actual_model(db, repo, boss, launches, detached, monkeypatch):
    from brindle import model_availability, provider_health, providers
    from brindle.model_names import model_name

    config(repo, learning="off", routing={"heavy": ["dev.gemini"]}, routing_locked=["heavy"])
    monkeypatch.setenv("BRINDLE_AGY_BIN", "/bin/agy")
    monkeypatch.setattr("brindle.antigravity.tool_names", lambda: [])
    monkeypatch.setattr(provider_health, "check", lambda *a, **kw: provider_health.Health("ok"))
    monkeypatch.setattr(providers, "signed_out", lambda *a, **kw: None)
    monkeypatch.setattr(providers, "_auth_probe", lambda *args: (0, "gemini-4-argon\ngemini-4-neon\n"))
    monkeypatch.setattr(agents, "_model_checker", model_availability.ModelAvailabilityChecker(
        discover=lambda request, limit: model_availability.Catalog(
            frozenset({"gemini-4-argon", "gemini-4-neon"}), "antigravity")))

    why = []
    profile, _ = choose(db, repo, weight="heavy", why=why)
    expected = "gemini-4-neon"
    assert model_name(expected, "antigravity").display in " ".join(why)
    agents.spawn(db, boss, profile, prompt="task", mode="assign", background_setup=True)
    assert flag(launches[-1], "--model") == expected


@pytest.mark.parametrize("weight,candidates,expected", [
    ("light", ["dev.qwen3-coder", "developer"], "developer"),
    pytest.param("medium", ["dev.gpt", "dev.claude-opus"], "dev.gpt",
                 marks=pytest.mark.variant("changing the tier preference ranking changes the routed worker")),
    pytest.param("light", None, "dev.gpt",
                 marks=pytest.mark.variant("light tasks prefer Sol over the available Claude workers")),
])
def test_weight_routing_prefers_available_candidates(db, repo, boss, monkeypatch, weight, candidates, expected):
    monkeypatch.setattr(quota, "headroom",
                        lambda provider, cfg=None, repo_root=None: 0.0 if provider == "native" else 100.0)
    if weight == "light" and candidates:
        config(repo, routing={weight: candidates})
    why = []
    assert choose(db, repo, weight=weight, why=why)[0] == expected
    if candidates and "dev.qwen3-coder" in candidates:
        assert "local model server not answering" in why[0]
    if weight == "medium":
        from brindle import worker_models

        ranked = list(worker_models.TIER_PREFERENCES[weight])
        first, second = (ranked.index(name) for name in candidates)
        ranked[first], ranked[second] = ranked[second], ranked[first]
        monkeypatch.setitem(worker_models.TIER_PREFERENCES, weight, tuple(ranked))
        assert choose(db, repo, weight=weight)[0] == "dev.claude-opus"


@pytest.mark.parametrize("weight,blocked,expected", [
    ("light", ["dev.gpt"], "dev.claude-haiku"),
    pytest.param("light", ["dev.gpt", "dev.claude-haiku"], "dev.claude-sonnet",
                 marks=pytest.mark.variant("Sonnet takes light work when both Sol and Haiku cannot run")),
    pytest.param("medium", ["dev.gpt"], "dev.claude-sonnet",
                 marks=pytest.mark.variant("medium work falls back to Sonnet when Sol cannot run")),
])
@pytest.mark.variant("availability changes must advance to the next benchmark-ranked worker")
def test_ranked_worker_fallback(db, repo, boss, monkeypatch, weight, blocked, expected):
    unavailable = autopilot._unavailable
    monkeypatch.setattr(autopilot, "_unavailable",
                        lambda name, *args, **kw: "unavailable" if name in blocked else unavailable(name, *args, **kw))
    assert choose(db, repo, weight=weight)[0] == expected


@pytest.mark.parametrize("unavailable,expected", [
    pytest.param(None, "review.claude-sonnet.high", marks=pytest.mark.variant(
        "with nothing blocking it, the default reviewer is the Sonnet high profile, not the baseline")),
    pytest.param("policy", "reviewer", marks=pytest.mark.variant(
        "an org refusal of the default reviewer must use the available baseline fallback")),
    pytest.param("codex", "reviewer", marks=pytest.mark.variant(
        "a default profile overridden to signed-out Codex must use the available baseline fallback")),
])
def test_default_reviewer_pick(db, repo, boss, monkeypatch, unavailable, expected):
    from brindle import policy

    # Keep same-model avoidance out of this test of the default and its fallbacks.
    db.add_agent(Agent("writer", boss.id, "dev.claude-opus", "claude", None,
                       "assign", "done", "@0", "done", time.time()))
    monkeypatch.setattr(agents, "unusable", lambda provider, env=None:
                        "not signed in" if unavailable == "codex" and provider == "codex" else None)
    monkeypatch.setattr(policy, "check_assign", lambda cfg, root, name, *args, **kwargs:
                        policy.Decision(allowed=not (unavailable == "policy" and name == "review.claude-sonnet.high")))
    if unavailable == "codex":
        path = repo / ".brindle" / "agents" / "review.claude-sonnet.high.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text("---\nextends: reviewer\nprovider: codex\n---\n")
    chosen, note = agents._review_choice(db, boss, None, RepoConfig(review_sizing=False))
    assert chosen == expected
    assert (note is not None) == (unavailable is not None)


@pytest.mark.parametrize("weight", [
    pytest.param("medium", marks=pytest.mark.variant("weighted routing uses the eligible profile picked by the learner")),
    pytest.param(None, marks=pytest.mark.variant("without a weight, explicit learner candidates can contain stale ids")),
])
def test_learning_plugin_reorders_the_remaining_candidates(db, repo, boss, monkeypatch, weight):
    picker = Picker(prefer="dev.claude-sonnet")
    install(monkeypatch, picker)
    config(repo, learning="cloud", learning_candidates=["retired-worker", "dev.claude-sonnet"])
    assert choose(db, repo, weight=weight) == ("dev.claude-sonnet", True)
    assert all("retired-worker" not in candidates for _, candidates in picker.asked)


@pytest.mark.parametrize("pinned", [
    False,
    pytest.param(True, marks=pytest.mark.variant(
        "a pinned tier that can't run must refuse, not escape the pin through default_agent")),
])
def test_an_exhausted_cascade_refuses_and_says_why(db, repo, boss, monkeypatch, pinned):
    if pinned:   # medium pinned to Sonnet, which can't run; everything else could
        unavailable = autopilot._unavailable
        monkeypatch.setattr(autopilot, "_unavailable", lambda name, *args, **kw: "unavailable"
                            if name == "dev.claude-sonnet" else unavailable(name, *args, **kw))
        config(repo, default_agent="dev.gpt", routing={"medium": ["dev.claude-sonnet"]},
               routing_locked={"medium": True}, routing_rules=False)
    else:
        monkeypatch.setattr("shutil.which", lambda cli: None)
        monkeypatch.setattr(quota, "headroom",
                            lambda provider, cfg=None, repo_root=None: 0.0 if provider == "native" else 100.0)
        config(repo, default_agent="reviewer")
    with pytest.raises(autopilot.AutopilotError, match="every (medium|heavy) candidate was out"):
        choose(db, repo, weight="medium" if pinned else "heavy")


def test_assign_reply_names_the_pick_and_stores_the_weight(db, repo, boss, monkeypatch):
    from brindle import limit_report
    from brindle.model_names import model_name

    monkeypatch.setattr(agents, "spawn", fake_spawn)
    resets_at = time.time() + 3600
    quota.record_limit("codex", until=resets_at)
    config(repo, pipeline=False)
    out = asyncio.run(mcp_server.assign(task="do A", branch="feat-a", weight="medium"))
    assert "Started worker" in out
    route = next(line for line in out.splitlines() if "→" in line)
    job, worker = route.split("→", 1)
    assert "Medium" in job and "job" in job
    assert model_name("sonnet").display in worker and "dev.claude-sonnet" in worker
    assert "developer-" not in out
    assert "dev.gpt" in out and limit_report.when(resets_at) in out
    [t] = db.list_tasks(str(repo), state="started")
    assert t.weight == "medium" and t.profile == "dev.claude-sonnet"

    from brindle import spawn

    monkeypatch.setattr(spawn, "_load", lambda: 14.0)
    monkeypatch.setattr(spawn, "_cores", lambda: 10)
    asked = "Use Sonnet for the next task"
    visual_offers.person_spoke(db, db.get_agent("boss"), asked, typed=True)
    queued = asyncio.run(mcp_server.assign(
        agent_profile="developer-sonnet", task="do B", branch="feat-b", asked=asked))
    [pending] = db.list_tasks(str(repo), state="pending")
    assert pending.id in queued and pending.agent_id is None
    assert "dev.claude-sonnet" in queued and model_name("sonnet").display in queued
    assert "developer-sonnet" not in queued


@pytest.mark.parametrize("named,override,expected", [
    ("qa", False, "dev.claude-sonnet"),
    pytest.param("qa", True, "dev.claude-opus", marks=pytest.mark.variant(
        "the agent's own agent_models order replaces the shared table and the learner")),
    pytest.param("", True, "dev.claude-opus", marks=pytest.mark.variant(
        "an unnamed weighted task is done by the repo's default agent, with its own order")),
])
@pytest.mark.variant("an agent task must take its model from the job-size table or its override and record the agent")
def test_assign_routes_an_agent_by_size(db, repo, boss, monkeypatch, launches, detached, named, override, expected):
    from brindle import cascade

    unavailable = autopilot._unavailable
    monkeypatch.setattr(autopilot, "_unavailable", lambda name, *args, **kw: "unavailable"
                        if name == "dev.claude-haiku" else unavailable(name, *args, **kw))
    monkeypatch.setattr(cascade, "table", lambda: None)   # the tier's own order, unmeasured
    plugin = Picker()
    install(monkeypatch, plugin)
    config(repo, pipeline=False, learning="cloud", default_agent="qa" if not named else "developer",
           routing={"light": ["dev.claude-haiku", "dev.claude-sonnet", "dev.gpt"]},
           **({"agent_models": {"qa": {"light": ["retired-worker", "dev.claude-haiku", "dev.claude-opus"]}}}
              if override else {}))
    out = asyncio.run(mcp_server.assign(agent_profile=named, task="cover the parser", branch="feat-qa",
                                        weight="light"))
    assert "Started worker" in out
    assert ("retired-worker" in out) == override
    [t] = db.list_tasks(str(repo), state="started")
    worker = db.get_agent(t.agent_id)
    assert (t.profile, worker.profile, worker.agent) == (expected, expected, "qa")
    assert len(launches) == 1
    assert db.routing_decision_for_agent(t.agent_id).agent == "qa"
    # The learner weighs the shared table for the agent; an agent's own order is locked.
    assert [task.agent for task, _ in plugin.asked] == ([] if override else ["qa"])


@pytest.mark.parametrize("requested", [
    "custom-opus",
    pytest.param("dev.claude-haiku", marks=pytest.mark.variant(
        "a named model with a weight still runs that exact model")),
])
@pytest.mark.variant("naming a model or a pinned profile must bypass agent routing and run exactly as named")
def test_a_pinned_profile_or_model_runs_as_itself(db, repo, boss, requested):
    path = repo / ".brindle" / "agents" / "custom-opus.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nextends: developer\nmodel: opus\n---\nCareful.\n")
    decision = {}
    assert autopilot.choose_profile(db, "boss", str(repo), requested, "task", None, "light",
                                    None, decision) == (requested, False)
    assert decision["agent"] is None


@pytest.mark.variant("one request covers several launches, and withdrawing one model leaves the others")
def test_model_choice_needs_person_reusable_and_revocable(db, repo, boss, monkeypatch, distinct_clock):
    monkeypatch.setattr(agents, "spawn", fake_spawn)
    config(repo, pipeline=False)
    monkeypatch.setenv("BRINDLE_VISUALS", "0")
    asked = "Use Opus. Don't use Haiku."
    root = db.get_agent("boss")
    visual_offers.person_spoke(db, root, asked, typed=True)
    sol = "Please use Sol for the API"
    visual_offers.person_spoke(db, root, sol, typed=True)
    visual_offers.person_spoke(db, root, "Don't use Haiku", typed=True)
    for branch in ("first", "second"):
        out = asyncio.run(mcp_server.assign("dev.claude-opus", branch, branch=branch, asked=asked))
        assert "Started worker" in out and "Requested by the person" in out
    visual_offers.person_spoke(db, root, "We shouldn't use Opus anymore.", typed=True)
    out = asyncio.run(mcp_server.assign("dev.claude-opus", "third", asked=asked, dry_run=True))
    assert not out.startswith("Dry run")
    assert asyncio.run(mcp_server.assign("dev.gpt-sol", "fourth", asked=sol, dry_run=True)).startswith("Dry run")
    visual_offers.person_spoke(db, root, "Go back to the defaults please", typed=True)
    assert not asyncio.run(mcp_server.assign("dev.gpt-sol", "fifth", asked=sol, dry_run=True)).startswith("Dry run")
    assert len(db.list_tasks(str(repo))) == 2


@pytest.mark.variant("a standing grant steers weight routing until it is withdrawn")
def test_standing_model_choice_weight_routing(db, repo, boss, distinct_clock):
    fable, sol = "dev.claude-fable", "dev.gpt-sol"
    routing = {tier: [fable, sol] for tier in ("heavy", "advanced")}
    config(repo, routing=routing, fable_for_design_only=True)
    root = db.get_agent("boss")

    assert choose(db, repo, weight="heavy")[0] == sol
    visual_offers.person_spoke(db, root, "Use Fable", typed=True)
    assert choose(db, repo, weight="heavy")[0] == fable
    assert choose(db, repo, weight="advanced")[0] == fable
    config(repo, routing=routing, fable_for_design_only=True, exclude_providers=["claude"])
    assert choose(db, repo, weight="advanced")[0] == sol
    config(repo, routing=routing, fable_for_design_only=True)
    visual_offers.person_spoke(db, root, "Use the defaults", typed=True)
    assert choose(db, repo, weight="advanced")[0] == sol


@pytest.mark.variant("staged terminal words grant a model only after CLI confirmation and survive spending the visual quote")
def test_model_choice_needs_person_confirmed_terminal_words(db, repo, boss):
    root = db.get_agent("boss")
    asked = "Use Opus for this task"
    message = f"{asked}. Show me a diagram."
    submitted = time.time()
    visual_offers.keep_typed(db, root, message, submitted + 60, submitted)
    out = asyncio.run(mcp_server.assign("dev.claude-opus", "do A", asked=asked, dry_run=True))
    assert "leave agent_profile out" in out

    visual_offers.person_spoke(db, root, message, cli_prompt=True)
    out = asyncio.run(mcp_server.assign("dev.claude-opus", "do A", asked=asked, dry_run=True))
    assert out.startswith("Dry run")
    with db.tx() as c:
        assert visual_offers.authorize(c, root.id, "visual", supervisor=True, asked="Show me a diagram.")
    out = asyncio.run(mcp_server.assign("dev.claude-opus", "do B", asked=asked, dry_run=True))
    assert out.startswith("Dry run")


def test_model_choice_needs_person_native_chat(db, repo, boss, monkeypatch):
    from brindle.daemon.routes_actions import message_agent

    db.update_agent("boss", provider="native", headless=True)
    asked = "Please use Sol"
    monkeypatch.setattr(agents, "is_alive", lambda agent: False)
    with pytest.raises(agents.AgentError):
        message_agent(db, {"id": "boss"}, {"text": asked, "typed": True})
    monkeypatch.setattr(agents, "is_alive", lambda agent: True)
    message_agent(db, {"id": "boss"}, {"text": asked})
    out = asyncio.run(mcp_server.assign("dev.gpt-sol", "do A", asked=asked, dry_run=True))
    assert "leave agent_profile out" in out
    message_agent(db, {"id": "boss"}, {"text": asked, "typed": True})
    out = asyncio.run(mcp_server.assign("dev.gpt-sol", "do A", asked=asked, dry_run=True))
    assert out.startswith("Dry run") and "Requested by the person" in out


@pytest.mark.variant("a terminal prompt filled from a bare Enter mark cannot quote its own cancelled request")
def test_model_choice_needs_person_cancelling_terminal_prompt_is_not_quotable(db, boss, distinct_clock):
    from brindle.service.errors import ServiceError

    root = db.get_agent("boss")
    now = time.time()
    visual_offers.keep_typed(db, root, None, now + 60, now)
    visual_offers.person_spoke(db, root, "Make a chart. Never mind.", cli_prompt=True, said_at=time.time())
    with db.tx() as c, pytest.raises(ServiceError):
        visual_offers.authorize(c, root.id, "visual", supervisor=True, asked="Make a chart.")


@pytest.mark.parametrize(("words", "granted", "withdrawn"), [
    ("Use Opus and fix the login bug", {"opus"}, set()),
    ("please render some options with opus", {"opus"}, set()),
    pytest.param("Review this patch with Opus", {"opus"}, set(),
                 marks=pytest.mark.variant("a review of code can only mean the model to use")),
    pytest.param("Render a chat mockup with Opus", {"opus"}, set(),
                 marks=pytest.mark.variant("an exchange word can just describe the thing to make")),
    ("Can you mock up the settings page with Opus?", {"opus"}, set()),
    pytest.param("Render some options, not with Opus", set(), {"opus"},
                 marks=pytest.mark.variant("a refusal in the with-a-model form withdraws")),
    pytest.param("Make a list of the problems with Opus", set(), set(),
                 marks=pytest.mark.variant("a model as the subject of the work is not the one to do it")),
    pytest.param("Make it work with Opus", set(), set(),
                 marks=pytest.mark.variant("compatibility with a model is not a request for it")),
    pytest.param("Review my transcript file with Opus", set(), set(),
                 marks=pytest.mark.variant("no word before the code noun can turn a record into code")),
    ("Please use the Opus model here", {"opus"}, set()),
    ("Have Opus review this", {"opus"}, set()),
    ("Let the Opus plan stand.", set(), set()),
    ("Assign this to Opus", {"opus"}, set()),
    ("Switch the reviewer to Opus", {"opus"}, set()),
    ("I'd like you to use Opus", {"opus"}, set()),
    ("I want Opus for this", {"opus"}, set()),
    ("I want to review Opus", set(), set()),
    ("Can you use Opus?", {"opus"}, set()),
    ("Use `dev.claude-opus` for this", {"opus"}, set()),
    ("Use “Opus” for this review", {"opus"}, set()),
    ("Use `opus.", set(), set()),
    ("Use Opus. Don't use Haiku.", {"opus"}, {"haiku"}),
    ("Use Opus. The routing screen is broken.", {"opus"}, set()),
    ("Use Sonnet, not Opus", set(), {"opus"}),
    ("Use claude-opus-5-6 for this", {"opus"}, set()),
    ("Use 5.6 Opus", {"opus"}, set()),
    ("Use Claude-5.6 Opus", {"opus"}, set()),
    ("Use Opus and Sonnet.", set(), set()),
    ("Use Gemini-4.0-4-Argon.", set(), set()),
    ("Use Opus?", set(), set()),
    ("Have you used Opus", set(), set()),
    ("Use Opus if the tests fail.", set(), set()),
    ("The last run with Opus cost too much.", set(), set()),
    ("Fix the login bug with Opus", set(), set()),
    ("Use the output from Opus to write the summary.", set(), set()),
    ("Use Opus's summary as a starting point.", set(), set()),
    ("Use the Opus output.", set(), set()),
    ("Use the Opus model's output to write the summary.", set(), set()),
    ("Use Opus 5.6's summary as a starting point.", set(), set()),
    ("Don't use Opus.", set(), {"opus"}),
    ("No Opus for now.", set(), {"opus"}),
    ("Stop using `opus`.", set(), {"opus"}),
    ("I want you to stop using Opus", set(), {"opus"}),
    ("You should stop using Opus", set(), {"opus"}),
    ("I told you to stop using Opus", set(), {"opus"}),
    ("Can you stop using Opus?", set(), {"opus"}),
    ("Can you please not use Opus", set(), {"opus"}),
    ("I don't want you to use Opus", set(), {"opus"}),
    ("I don't want Opus", set(), {"opus"}),
    ("Don't ever use Opus", set(), {"opus"}),
    ("No more Opus", set(), {"opus"}),
    ("No Opus or `Sonnet` for now.", set(), {"opus", "sonnet"}),
    ("Let's not use Opus", set(), {"opus"}),
    ("No, don't use Opus", set(), {"opus"}),
    ("No don't use Opus", set(), {"opus"}),
    ("No stop using Opus", set(), {"opus"}),
    ("This isn't working so stop using Opus", set(), {"opus"}),
    ("Don't merge that; stop using Opus", set(), {"opus"}),
    ("I told you not to use Opus", set(), {"opus"}),
    ("Stop, don't use Opus", set(), {"opus"}),
    ("Stop using Opus, I said", set(), {"opus"}),
    ("Don't use Opus or Sonnet", set(), {"opus", "sonnet"}),
    ("Stop using `Opus` and `Sonnet`", set(), {"opus", "sonnet"}),
    ("No Opus please, it's too expensive", set(), {"opus"}),
    ("Use Sonnet instead of Opus", set(), {"opus"}),
    ("We arent going to use Opus.", set(), {"opus"}),
    ("Opus isnt what I want", set(), {"opus"}),
    ("Drop Opus and use the defaults.", set(), {"opus"}),
    ("Use anything but Opus.", set(), {"opus"}),
    ("Go back to the defaults.", set(), {"opus", "sonnet", "haiku"}),
    ("Let Brindle choose the model", set(), {"opus", "sonnet", "haiku"}),
    ("Just use the defaults", set(), {"opus", "sonnet", "haiku"}),
    ("Use defaults again", set(), {"opus", "sonnet", "haiku"}),
    ("Use the default models from now on", set(), {"opus", "sonnet", "haiku"}),
    ("Let brindle pick models", set(), {"opus", "sonnet", "haiku"}),
])
@pytest.mark.variant("sentence-level directives accept clear choices and withdraw earlier grants")
def test_model_choice_needs_person_sentences(db, repo, boss, words, granted, withdrawn, distinct_clock):
    from brindle import model_choice

    root = db.get_agent("boss")
    families = ("opus", "sonnet", "haiku")
    if withdrawn:
        for family in families:
            visual_offers.person_spoke(db, root, f"Use {family}", typed=True)
    visual_offers.person_spoke(db, root, words, typed=True)
    for family in families:
        profile = f"dev.claude-{family}"
        if family in granted or (withdrawn and family not in withdrawn):
            assert model_choice.check(db, root.id, str(repo), profile, None)
        else:
            with pytest.raises(model_choice.ModelChoiceError):
                model_choice.check(db, root.id, str(repo), profile, None)


@pytest.mark.parametrize(("message", "asked", "typed"), [
    pytest.param('The example says “\nUse Opus.\n”', "Use Opus.", True,
                 marks=pytest.mark.variant("a directive alone on a line inside a quoted example does not grant a model")),
    pytest.param("Please use Opus", "Please use Opus", False,
                 marks=pytest.mark.variant("a pasted or unverified prompt cannot grant a model choice")),
    pytest.param("Use Sonnet. Use Opus if the tests fail.", "Use Opus", True,
                 id="wrong-model",
                 marks=pytest.mark.variant("the genuine request is for a different model family")),
])
def test_model_choice_needs_person_verified_request(db, repo, boss, message, asked, typed):
    visual_offers.person_spoke(db, db.get_agent("boss"), message, typed=typed)
    out = asyncio.run(mcp_server.assign("dev.claude-opus", "do A", asked=asked, dry_run=True))
    assert out.startswith("Not started:") and "Only the person may choose" in out


@pytest.mark.variant("weight routing and custom pinned profiles keep working without a request")
def test_model_choice_needs_person_allows_agent_and_pinned_profile(db, repo, boss, monkeypatch):
    monkeypatch.setattr(agents, "spawn", fake_spawn)
    config(repo, pipeline=False, routing={"light": ["dev.claude-haiku"]})
    path = repo / ".brindle" / "agents" / "custom-opus.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nextends: developer\nmodel: opus\n---\nCareful.\n")
    asyncio.run(mcp_server.assign("qa", "test A", branch="test-a", weight="light"))
    asyncio.run(mcp_server.assign("custom-opus", "do B", branch="feat-b", weight="light"))
    assert {t.profile for t in db.list_tasks(str(repo), state="started")} == {
        "dev.claude-haiku", "custom-opus",
    }


def test_learning_outcomes_carry_the_weight(db, repo, boss, monkeypatch):
    monkeypatch.setattr(agents, "spawn", fake_spawn)
    config(repo, pipeline=False, learning="cloud")

    class Recorder(Picker):
        def __init__(self):
            super().__init__()
            self.events = []

        def record(self, task, outcome):
            self.events.append(task)

    plugin = Recorder()
    install(monkeypatch, plugin)
    asyncio.run(mcp_server.assign(task="do A", branch="feat-a", weight="heavy"))
    [t] = db.list_tasks(str(repo), state="started")
    worker = db.get_agent(t.agent_id)
    learning.note(db, load_repo_config(repo), worker, boss, merged=True)
    assert plugin.events[0].weight == "heavy"
