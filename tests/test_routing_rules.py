import json
from pathlib import Path
from shutil import copyfile

import pytest

from brindle import agents, autopilot, cascade, learning
from brindle.config import RepoConfig, load_repo_config
from brindle.db import Agent, Workspace
from brindle.routing_rules import validate_rule
from test_unrunnable_skip import account, free_codex  # noqa: F401 - account fixture


SCENARIOS = Path(__file__).parent / "fixtures" / "agents_routing"


@pytest.mark.variant("an installed custom model absent from every tier list must enter the automatic ranking")
def test_no_rule_ranks_every_runnable_model(brindle_home, tmp_path):
    library = tmp_path / ".brindle" / "agents"
    library.mkdir(parents=True)
    copyfile(SCENARIOS / "dev.hydrogen.md", library / "dev.hydrogen.md")
    copyfile(SCENARIOS / "new-user/config.json", library.parent / "config.json")
    runnable = {"dev.claude-sonnet", "dev.gpt", "dev.hydrogen"}
    found = cascade.workers(load_repo_config(tmp_path), str(tmp_path), "medium",
                            availability=lambda n: None if n in runnable else "offline")
    assert set(found.order) == runnable
    assert found.order == cascade.order([n for n in found.pool if n in runnable], "medium")


@pytest.mark.variant("a learner preferring the third model must yield until both explicit choices are busy")
def test_always_uses_backup_then_ranked_remainder(db, tmp_path, monkeypatch):
    from test_routing import Picker

    settings = json.loads((SCENARIOS / "upgrade/config.json").read_text())
    rule = settings["routing_rules"]["medium"]
    cfg = RepoConfig(routing_rules={"medium": rule})
    available = {"dev.gpt", rule["always"], rule["if_busy"]}
    picker = Picker(prefer="dev.gpt")
    monkeypatch.setattr(learning, "plugin", lambda *args: picker)
    monkeypatch.setattr(autopilot, "_unavailable", lambda n, *args, **kw: None if n in available else "busy")
    for expected in (rule["always"], rule["if_busy"], "dev.gpt"):
        pick, _, _ = autopilot._route_by_weight(db, cfg, str(tmp_path), "medium", "task", None)
        assert pick == expected
        available.remove(expected)


@pytest.mark.variant("a conflicting pin already on disk cannot bypass Avoid during dispatch")
def test_avoid_excludes_even_a_previously_saved_pin(brindle_home, tmp_path):
    cfg = RepoConfig(agent_models={"qa": {"heavy": ["dev.gemini"]}},
                     routing_rules={"heavy": {"avoid": ["dev.gemini"]}})
    found = cascade.workers(cfg, str(tmp_path), "heavy", agent="qa", availability=lambda n: None)
    assert found.first and "dev.gemini" not in found.order
    assert dict(found.skipped)["dev.gemini"]


@pytest.mark.variant("an Avoid rule that empties the pool or contradicts a pin must be refused")
def test_refuse_avoid_that_would_remove_last_model_or_conflict_with_pin():
    pool = ["dev.gpt", "dev.gemini"]
    validate_rule("heavy", {"avoid": [pool[0]]}, pool, pins=[pool[1]])
    for avoided, pins in [(pool, []), ([pool[0]], [pool[0]])]:
        with pytest.raises(ValueError) as refused:
            validate_rule("heavy", {"avoid": avoided}, pool, pins=pins)
        assert str(refused.value)


@pytest.mark.variant("when a pin becomes busy the size preference must still run")
def test_agent_pin_precedes_always_only_while_runnable(brindle_home, tmp_path):
    cfg = RepoConfig(agent_models={"qa": {"medium": ["dev.claude-sonnet"]}},
                     routing_rules={"medium": {"always": "dev.gpt"}})
    blocked = {}
    for expected in ("dev.claude-sonnet", "dev.gpt"):
        found = cascade.workers(cfg, str(tmp_path), "medium", agent="qa", availability=blocked.get)
        assert found.first == expected
        assert dict(found.skipped).items() >= blocked.items()
        blocked[expected] = "busy"


def test_manual_saving_routes_automatic_reviews_and_preview(db, tmp_path, monkeypatch):
    from brindle.service.routing import RoutingPolicy, RoutingPreview

    repo = str(tmp_path)
    ws = Workspace("ws", repo, "feat", "branch", "feat", "main", repo, None, "", 0)
    cfg = RepoConfig(routing_rules={}, review_sizing=False, skip_unrunnable=False)
    claude, other = "review.claude-sonnet.high", "review.gpt"
    available = {claude, other}

    def check(name, *args, **kwargs):
        if name not in available:
            raise agents.AgentError("offline")

    monkeypatch.setattr(agents, "_reviewer_can_run", check)
    preview = RoutingPreview(db, cfg, RoutingPolicy.load(repo), None)
    preview.availability = lambda name: None if name in available else "offline"
    db.set_manual_token_saving(True)
    assert agents._review_choice(db, ws, None, cfg) == (other, None)
    row = preview.picks(saving=False)[0]["reviewer"]
    assert (row.pick, row.fallback, row.source) == (other, claude, "saving")
    assert agents._review_choice(db, ws, claude, cfg)[0] == claude
    cfg.routing_rules["reviewer"] = {"always": claude}
    assert agents._review_choice(db, ws, None, cfg)[0] == preview.picks(saving=False)[0]["reviewer"].pick == claude
    cfg.routing_rules["reviewer"] = {"avoid": [other]}
    assert preview.picks(saving=False)[0]["reviewer"].pick == claude
    cfg.routing_rules.clear()
    cfg.reviewer = "review.claude-sonnet.low"
    available.add(cfg.reviewer)
    assert agents._review_choice(db, ws, None, cfg)[0] == cfg.reviewer
    assert preview.picks(saving=False)[0]["reviewer"].pick == cfg.reviewer
    available.remove(cfg.reviewer)
    cfg.reviewer = claude
    available.remove(other)
    assert agents._review_choice(db, ws, None, cfg)[0] == claude

    # A repository pin protects its cheaper small-review choice too.
    settings = tmp_path / ".brindle" / "config.json"
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(json.dumps({"reviewer": claude}))
    available.update({other, "review.claude-sonnet.low"})
    cfg = load_repo_config(repo)
    preview = RoutingPreview(db, cfg, RoutingPolicy.load(repo), None)
    preview.availability = lambda name: None if name in available else "offline"
    monkeypatch.setattr("brindle.review_scope.small_branch", lambda *_: True)
    assert agents._review_choice(db, ws, None, cfg)[0] == "review.claude-sonnet.low"
    assert preview.picks(saving=False)[0]["reviewer"].pick == claude

    # Sizing a non-Claude review can introduce a Claude profile the owner never chose.
    db.add_workspace(ws)
    db.add_agent(Agent("w", ws.id, "developer", "codex", None, "assign", "done", "", None, 0))
    settings.write_text(json.dumps({"reviewer": other}))
    cfg = load_repo_config(repo)
    assert agents._review_choice(db, ws, None, cfg)[0] == other
    available.remove(other)
    assert agents._review_choice(db, ws, None, cfg)[0] == "review.claude-sonnet.low"


@pytest.mark.variant("a user-selected default reviewer has the same priority as a repository selection")
def test_manual_saving_respects_user_reviewer(db, tmp_path, monkeypatch):
    from brindle import config

    repo = str(tmp_path)
    ws = Workspace("ws", repo, "feat", "branch", "feat", "main", repo, None, "", 0)
    config.set_user("reviewer", "review.claude-sonnet.high")
    cfg = load_repo_config(repo)
    db.set_manual_token_saving(True)
    monkeypatch.setattr(agents, "_reviewer_can_run", lambda *args, **kwargs: None)
    assert agents._review_choice(db, ws, None, cfg)[0] == cfg.reviewer


@pytest.mark.variant("an offline review_profile must not pin the unchosen default Claude fallback")
def test_manual_saving_offline_review_profile_does_not_pin_default(db, tmp_path, monkeypatch):
    repo = str(tmp_path)
    ws = Workspace("ws", repo, "feat", "branch", "feat", "main", repo, None, "", 0)
    settings = tmp_path / ".brindle" / "config.json"
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(json.dumps({"review_profile": "review.gpt"}))
    cfg = load_repo_config(repo)

    def check(name, *args, **kwargs):
        if name not in {"review.claude-sonnet.high", "review.gemini"}:
            raise agents.AgentError("offline")

    monkeypatch.setattr(agents, "_reviewer_can_run", check)
    db.set_manual_token_saving(True)
    assert agents._review_choice(db, ws, None, cfg)[0] == "review.gemini"


@pytest.mark.variant("a Codex Free reviewer pin must fall back to Sonnet even when its CLI is installed")
def test_free_codex_reviewer_pin_uses_scenario_fallback(account, tmp_path, db, monkeypatch):
    scenario = SCENARIOS / "unavailable-reviewer"
    library = tmp_path / ".brindle" / "agents"
    library.mkdir(parents=True)
    copyfile(SCENARIOS / "review.gpt-luna.md", library / "review.gpt-luna.md")
    copyfile(scenario / "config.json", library.parent / "config.json")
    expected = json.loads((scenario / "routing.json").read_text())["sizes"]["reviewer"]
    cfg = load_repo_config(tmp_path)
    cfg.review_sizing = False
    ws = Workspace("ws", str(tmp_path), "feat", "branch", "feat", "main", str(tmp_path), None, "", 0)

    free_codex(account)
    monkeypatch.setattr(agents, "unusable", lambda provider, env: None if provider in ("claude", "codex") else "offline")
    cfg.skip_unrunnable = False
    assert agents._review_choice(db, ws, None, cfg)[0] == "review.gpt-luna"
    cfg.skip_unrunnable = True
    choice, reason = agents._review_choice(db, ws, None, cfg)
    assert choice == expected["pick"] and reason


@pytest.mark.variant("upgrading must convert a locked list, keep the reviewer pin and honour a higher scope's unlock")
def test_upgrade_migrates_locked_list_and_preserves_reviewer_pin(brindle_home, tmp_path):
    settings = json.loads((SCENARIOS / "upgrade/config.json").read_text())
    expected = settings.pop("routing_rules")
    directory = tmp_path / ".brindle"
    directory.mkdir()
    (directory / "config.json").write_text(json.dumps(settings))
    cfg = load_repo_config(tmp_path)
    assert cfg.routing_rules == expected and cfg.agent_models == settings["agent_models"]
    available = lambda n: None if n == "dev.claude-haiku" else "busy"
    assert not cascade.workers(cfg, str(tmp_path), "medium", availability=available).order
    # A higher scope unlocking the list takes its Always rule out of the notice too.
    (directory / "config.local.json").write_text('{"routing_locked": {"medium": false}}')
    unlocked = load_repo_config(tmp_path)
    assert "medium" not in unlocked.migrated_lists
    assert cascade.workers(unlocked, str(tmp_path), "medium", availability=available).first == "dev.claude-haiku"
    (directory / "config.local.json").write_text('{"routing_rules": false}')
    assert not cascade.workers(load_repo_config(tmp_path), str(tmp_path), "medium", availability=available).order


@pytest.mark.variant("every model of a locked list runs in order, and none that was never on it")
def test_upgrade_keeps_a_locked_lists_later_backups(db, tmp_path):
    from brindle.service.routing import RoutingPolicy, RoutingPreview

    names = ["dev.claude-opus", "dev.gpt", "dev.claude-sonnet", "dev.claude-haiku"]
    directory = tmp_path / ".brindle"
    directory.mkdir()
    (directory / "config.json").write_text(json.dumps({"routing": {"medium": names}, "routing_locked": {"medium": True}}))
    cfg = load_repo_config(tmp_path)
    order = cascade.workers(cfg, str(tmp_path), "medium",
                            availability=lambda n: "busy" if n in names[:2] else None).order
    assert order == names[2:]
    db.set_manual_token_saving(True)
    preview = RoutingPreview(db, cfg, RoutingPolicy.load(str(tmp_path)), None)
    preview.availability = lambda name: "busy" if name == names[0] else None
    row = preview.picks(saving=False)[0]["medium"]
    assert (row.pick, row.fallback) == (names[1], names[2])

    # With only the first choice pinned, preview the same automatic backup
    # that will take over when that choice becomes unavailable.
    cfg.routing_rules["medium"] = {"always": names[1]}
    preview.availability = lambda name: None
    row = preview.picks(saving=False)[0]["medium"]
    preview.availability = lambda name: "busy" if name == names[1] else None
    replacement = preview.picks(saving=False)[0]["medium"].pick
    assert replacement and not replacement.startswith("dev.claude")
    assert (row.pick, row.fallback) == (names[1], replacement)


@pytest.mark.variant("removed and over-ceiling pins must be skipped with a reason rather than silently dropped")
def test_removed_and_over_ceiling_worker_pins_have_skip_reasons(brindle_home, tmp_path):
    pins = ["removed-pin", "dev.claude-opus"]
    cfg = RepoConfig(agent_models={"qa": {"light": pins}})
    found = cascade.workers(cfg, str(tmp_path), "light", agent="qa", ceiling="light", availability=lambda n: None)
    assert found.first and not set(pins).intersection(found.order)
    assert all(dict(found.skipped).get(pin) for pin in pins)


LOCKED = {"routing": {"medium": ["dev.gemini"]}, "routing_locked": {"medium": True}}


@pytest.mark.parametrize("settings, agent, expected", [
    pytest.param({"routing": {"medium": []}, "routing_locked": {"medium": True}}, None, None, id="empty locked size",
                 marks=pytest.mark.variant("a locked empty list converts to no rule, and must still run nothing")),
    pytest.param({**LOCKED, "agent_models": {"qa": {"medium": ["dev.gpt"]}}}, "qa", "dev.gpt", id="agent pin",
                 marks=pytest.mark.variant("the size's lock must not drop an agent's own pin from outside its list")),
    pytest.param({**LOCKED, "routing_rules": {"medium": {"always": "dev.gemini"}}}, None, "dev.gpt", id="saved rule",
                 marks=pytest.mark.variant("a rule saved since, even one naming the same model, is a preference")),
])
def test_locked_upgrade_worker_never_leaves_its_list(db, tmp_path, monkeypatch, settings, agent, expected):
    directory = tmp_path / ".brindle"
    directory.mkdir()
    (directory / "config.json").write_text(json.dumps({**settings, "learning": "off"}))
    monkeypatch.setattr(autopilot, "_unavailable", lambda n, *a, **kw: None if n == "dev.gpt" else f"{n} is offline")
    pick, _, why = autopilot._route_by_weight(db, load_repo_config(tmp_path), str(tmp_path), "medium", "task", None,
                                              agent=agent)
    assert pick == expected and ("dev.gemini is offline" in why or agent or not settings["routing"]["medium"])


@pytest.mark.parametrize("settings, held", [
    pytest.param({"reviewer": "review.gemini", "routing_locked": {"reviewer": True}}, True, id="locked reviewer",
                 marks=pytest.mark.variant("the reported bug: an updated reviewer lock fell back to an unlisted model")),
    pytest.param({"reviewer": "review.gemini", "routing_locked": {"reviewer": True}, "agent_models": {
        "reviewer": dict.fromkeys(("light", "medium", "heavy", "advanced"), ["review.gemini"])}}, True, id="size pins",
                 marks=pytest.mark.variant("size pins take a separate path from the reviewer lock")),
    pytest.param({"reviewer": "review.gemini"}, False, id="unlocked",
                 marks=pytest.mark.variant("an unlocked reviewer still falls back")),
])
def test_locked_upgrade_reviewer_never_leaves_its_list(db, tmp_path, monkeypatch, settings, held):
    repo = str(tmp_path)
    directory = tmp_path / ".brindle"
    directory.mkdir()
    (directory / "config.json").write_text(json.dumps(settings))
    ws = Workspace("ws", repo, "feat", "branch", "feat", "main", repo, None, "", 0)

    def check(name, *args, **kwargs):
        if name != "review.gpt":
            raise agents.AgentError(f"{name} is offline")

    monkeypatch.setattr(agents, "_reviewer_can_run", check)
    cfg = load_repo_config(repo)
    if held:
        with pytest.raises(agents.AgentError, match="review.gemini is offline"):
            agents._review_choice(db, ws, None, cfg)
    else:
        assert agents._review_choice(db, ws, None, cfg)[0] == "review.gpt"


def test_invalid_scoped_rule_rejected_at_load(brindle_home, tmp_path):
    directory = tmp_path / ".brindle"
    directory.mkdir()
    for rule in ({"avoid": None}, {"always": ["dev.gpt"]}, {"always": "dev.gpt", "then": ["developer"]}):
        (directory / "config.json").write_text(json.dumps({"routing_rules": {"heavy": rule}}))
        with pytest.raises(ValueError):
            load_repo_config(tmp_path)
