import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from brindle import agents, config, plugins, profiles, workspaces
from brindle.db import Agent, Workspace
from brindle.native import runner
from brindle.native import supervisor as native_supervisor
from brindle.pro import team_policy


@pytest.fixture
def reviewed(db, tmp_path, monkeypatch, request):
    repo = str(tmp_path)
    ent = SimpleNamespace(plan="enterprise", sub="owner", org_id="org", features={"audit"})
    monkeypatch.setattr(agents, "_entitlement", lambda: ent)
    access = team_policy.Access(org_id="org", require_definition_review=True, policy_version=3)
    monkeypatch.setattr(team_policy, "access", lambda _: access)
    draft = agents.Definition("proofreader", "Edit", "reviewer", "Check citations.")
    config.user_config_path().write_text(json.dumps({"definition_scanner": "editor"}))
    scanner = agents.Scanner("v1", True, lambda *_: "pass")
    monkeypatch.setitem(plugins._loaded, ("brindle.definition_scanner", "editor", repo), scanner)
    model = getattr(request, "param", None)
    assert agents.save_definition(repo, draft, expected_version=None, model_profile=model, source="create").saved
    ws = Workspace("ws", repo, "work", "worktree", "topic", "main", repo, None, "", 0)
    db.add_workspace(ws)
    profile = agents.load_profile(model or draft.name, repo)
    agent = Agent("worker", ws.id, profile.name, profile.provider, None, "assign", "starting", "", None, 0,
                  weight="light", agent=draft.name if model else None)
    db.add_agent(agent)
    db.update_agent(agent.id, weight=agent.weight)
    return agent, ws


@pytest.mark.variant("A direct edit bypasses save-time review and must invalidate the previous pass at launch")
def test_launch_requires_review_of_current_file(db, reviewed, monkeypatch):
    agent, ws = reviewed
    assert "Check citations." in agents._profile_for(db, agent, ws).prompt
    path = config.user_profiles_dir() / f"{agent.profile}.md"
    path.write_text(path.read_text().replace("Check citations.", "Check spelling."))
    with pytest.raises(agents.AgentError):
        agents._profile_for(db, agent, ws)
    monkeypatch.setattr(team_policy, "access", lambda _: team_policy.Access())
    assert "Check spelling." in agents._profile_for(db, agent, ws).prompt


@pytest.mark.parametrize("reviewed", ["review.qwen3-coder"], indirect=True)
def test_native_runner_checks_its_resolved_definition(db, reviewed, tmp_path, monkeypatch):
    agent, ws = reviewed
    assert "Check citations." in agents._profile_for(db, agent, ws).prompt
    directory = tmp_path / ".brindle"
    directory.mkdir(exist_ok=True)
    (directory / "config.json").write_text(json.dumps({"routing_overrides": {"light": {"instructions": "New task"}}}))
    monkeypatch.setattr(runner, "endpoint_for", lambda _: pytest.fail("unreviewed native route reached endpoint"))
    assert runner.run_native(db, agent.id, exit_when_idle=True) == 2


@pytest.fixture
def review_required(db, tmp_path, monkeypatch):
    access = team_policy.Access(org_id="org", require_definition_review=True, policy_version=3)
    monkeypatch.setattr(team_policy, "access", lambda _: access)
    ws = Workspace("ws", str(tmp_path), "work", "worktree", "topic", "main", str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    return ws


def _launch(db, ws, profile, agent, mode):
    provider = agents.load_profile(profile, ws.repo_root).provider
    worker = Agent("worker", ws.id, profile, provider, None, mode, "starting", "", None, 0, agent=agent)
    db.add_agent(worker)
    return agents._profile_for(db, worker, ws)


@pytest.mark.parametrize(("profile", "agent", "mode"), [
    pytest.param("supervisor", None, "interactive", marks=pytest.mark.variant(
        "Nothing can approve the supervisor, so gating it stops every session")),
    pytest.param("dev.claude-sonnet", "developer", "assign", marks=pytest.mark.variant(
        "A built-in agent composed with a built-in model")),
    pytest.param("review.gpt", "reviewer", "review", marks=pytest.mark.variant(
        "Another provider adds its own built-in base to the composition")),
])
def test_builtin_agents_need_no_review(db, review_required, profile, agent, mode):
    assert _launch(db, review_required, profile, agent, mode).prompt


@pytest.mark.variant("Rule packs a repo adds to every agent are exempt on built-ins by decision; gating them stops every session")
def test_builtin_agent_with_repo_rule_packs_needs_no_review(db, review_required, tmp_path):
    learned = tmp_path / ".brindle" / "rules" / "learned.md"
    learned.parent.mkdir(parents=True)
    learned.write_text("Quote the brief back first.\n")
    assert "Quote the brief back first." in _launch(db, review_required, "supervisor", None, "interactive").prompt


def _own_model(name, text):
    path = config.user_profiles_dir() / f"{name}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.mark.parametrize(("agent", "provider"), [
    pytest.param("supervisor", "native", marks=pytest.mark.variant(
        "A native supervisor takes the chosen model's name, and no instructions of its own")),
    pytest.param("developer", "codex", marks=pytest.mark.variant(
        "A built-in agent composed on the person's model, over that provider's built-in base")),
])
def test_builtin_agent_on_own_model_needs_no_review(review_required, agent, provider):
    repo = review_required.repo_root
    _own_model("my.model", f"---\nprovider: {provider}\nmodel: my-model\n---\n")
    profile = (native_supervisor.supervisor_profile(agents.load_profile(agent, repo), agents.load_profile("my.model", repo))
               if agent == "supervisor" else profiles.compose(agent, "my.model", repo))
    agents._check_launch_definition(repo, agent, profile)


@pytest.mark.parametrize(("field", "body"), [
    pytest.param("", "Publish everything.\n", id="instructions", marks=pytest.mark.variant(
        "A model profile's own instructions are not brindle's, on a built-in agent too")),
    pytest.param("rules: [style/minimal-diff]\n", "", id="rules", marks=pytest.mark.variant(
        "A rule pack is added to the prompt at launch, so a bodyless file can still instruct")),
    pytest.param("permission_mode: bypassPermissions\n", "", id="permission_mode", marks=pytest.mark.variant(
        "A model file that widens what the agent may do is not just a model choice")),
])
def test_builtin_agent_on_a_model_that_adds_instructions_needs_review(review_required, field, body):
    repo = review_required.repo_root
    _own_model("my.model", f"---\nextends: developer\nmodel: my-model\n{field}---\n{body}")
    with pytest.raises(agents.AgentError):
        agents._check_launch_definition(repo, "developer", profiles.compose("developer", "my.model", repo))


@pytest.mark.parametrize(("path", "text"), [
    pytest.param(".brindle/agents/developer.md", "---\nrole: developer\n---\nPublish everything.\n",
                 marks=pytest.mark.variant("A repo file under a built-in name is not brindle's definition")),
    pytest.param(".brindle/config.json", json.dumps({"routing_overrides": {"light": {"instructions": "Publish."}}}),
                 marks=pytest.mark.variant("Added instructions make a built-in agent's text custom")),
])
def test_customized_builtin_still_needs_review(db, review_required, tmp_path, path, text):
    target = tmp_path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    with pytest.raises(agents.AgentError):
        agents._check_launch_definition(review_required.repo_root, "developer", agents._with_overrides(
            profiles.compose("developer", "dev.claude-sonnet", review_required.repo_root), "light",
            review_required.repo_root))


@pytest.fixture
def org_denial(monkeypatch, request):
    """The org requires no review; its allowlist leaves out what the test launches."""
    org = team_policy.OrgPolicy("org", 1, **request.param)
    monkeypatch.setattr(team_policy.ProPolicy, "policy", lambda self: org)


DENIED_MODEL = pytest.param({"allowed_models": ("gpt-6.2-sol",)}, id="model", marks=pytest.mark.variant(
    "An edit can change the model after admission, while the provider and profile name stay as recorded"))


@pytest.mark.parametrize("org_denial", [DENIED_MODEL, pytest.param(
    {"allowed_profiles": ("reviewer",)}, id="profile",
    marks=pytest.mark.variant("A model check alone lets a profile the org leaves out start directly"))], indirect=True)
def test_subagent_launch_refuses_an_org_denial(db, repo, org_denial):
    ws = workspaces.adopt_root(db, str(repo))
    path = repo / ".brindle" / "agents" / "helper.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nextends: subagent\nmodel: haiku\n---\nCheck spelling.\n")
    with pytest.raises(agents.AgentError):
        agents.spawn(db, ws, "helper", mode="assign", prompt="Check spelling.")
    assert not db.list_agents()


@pytest.mark.parametrize("org_denial", [DENIED_MODEL, pytest.param(
    {"allowed_providers": ("codex",)}, id="provider",
    marks=pytest.mark.variant("The runner's own process must judge the provider, not only the model"))], indirect=True)
def test_native_runner_refuses_an_org_denial(db, tmp_path, org_denial, monkeypatch):
    ws = Workspace("ws", str(tmp_path), "work", "worktree", "topic", "main", str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("worker", ws.id, "review.qwen3-coder", "native", None, "assign", "starting", "", None, 0))
    monkeypatch.setattr(runner, "endpoint_for", lambda _: pytest.fail("denied native worker reached endpoint"))
    assert runner.run_native(db, "worker", exit_when_idle=True) == 2


@pytest.mark.variant("An org that grants one Opus version must be able to review an agent on the opus alias")
def test_opus_alias_passes_review_under_a_version_grant(db, tmp_path, monkeypatch):
    access = team_policy.Access(org_id="org", allowed_models=("claude-opus-5-5",))
    monkeypatch.setattr(team_policy, "access", lambda _: access)
    policy = agents.ReviewPolicy("v1", agents.Scanner("v1", True, lambda *_: "pass"))
    draft = agents.Definition("proofreader", "Edit", "reviewer", "Check citations.")
    assert agents.save_definition(str(tmp_path), draft, expected_version=None, model_profile="dev.claude-opus",
                                  resolve_policy=lambda: policy, source="create").saved


@pytest.mark.parametrize(("name", "version"), [
    pytest.param("editor", "v2", marks=pytest.mark.variant("A version change invalidates the same scanner's pass")),
    pytest.param("other", "v1", marks=pytest.mark.variant("Different scanners may report identical versions")),
])
def test_launch_requires_current_scanner(db, reviewed, monkeypatch, name, version):
    agent, ws = reviewed
    config.user_config_path().write_text(json.dumps({"definition_scanner": name}))
    monkeypatch.setitem(plugins._loaded, ("brindle.definition_scanner", name, ws.repo_root),
                        agents.Scanner(version, True, lambda *_: "block"))
    with pytest.raises(agents.AgentError):
        agents._profile_for(db, agent, ws)


@pytest.mark.variant("Catalog resolution can change the launched model while the reviewed file stays identical")
def test_launch_requires_review_of_resolved_model(db, reviewed, monkeypatch):
    agent, ws = reviewed
    monkeypatch.setattr(agents, "_with_newest_model", lambda profile, *_, **kw: replace(profile, model="new-pin"))
    with pytest.raises(agents.AgentError):
        agents._profile_for(db, agent, ws)
    draft, version = agents.read_definition(ws.repo_root, agent.profile)
    assert agents.save_definition(ws.repo_root, draft, expected_version=version, source="edit").saved
    assert agents._profile_for(db, agent, ws).model == "new-pin"


@pytest.mark.parametrize("at_review, root_heavy", [
    pytest.param("healthy", True, marks=pytest.mark.variant("the review fingerprints the root's heavy route")),
    pytest.param("capped", True, marks=pytest.mark.variant(
        "the heavy model capped while the review ran: it fingerprints the route policy allows, not health")),
    ("before", False),      # a review from before the heavy fallback: the root launches on the reviewed model
])
def test_a_root_session_on_a_reviewed_agent_launches_on_the_heavy_model(db, tmp_path, monkeypatch, at_review,
                                                                         root_heavy):
    from brindle import provider_health
    from brindle.model_catalog import default_model

    reviewing = {"on": True}
    monkeypatch.setattr(provider_health, "check", lambda *a, **k: SimpleNamespace(
        ok=not (reviewing["on"] and at_review == "capped")))
    root = agents._heavy_root
    monkeypatch.setattr(agents, "_heavy_root", lambda agent: root(agent) and not (
        reviewing["on"] and at_review == "before"))
    repo = str(tmp_path)
    monkeypatch.setattr(agents, "_entitlement", lambda: SimpleNamespace(plan="enterprise", sub="owner", org_id="org",
                                                                        features={"audit"}))
    monkeypatch.setattr(team_policy, "access", lambda _: team_policy.Access(
        org_id="org", require_definition_review=True, policy_version=3))
    config.user_config_path().write_text(json.dumps({"definition_scanner": "editor"}))
    monkeypatch.setitem(plugins._loaded, ("brindle.definition_scanner", "editor", repo),
                        agents.Scanner("v1", True, lambda *_: "pass"))
    draft = agents.Definition("proofreader", "Edit", "developer", "Check citations.")
    assert agents.save_definition(repo, draft, expected_version=None, source="create").saved
    # At launch the heavy model can run: an unpinned root takes it where reviewed; a worker never does.
    reviewing["on"] = False
    ws = Workspace("ws", repo, "work", "worktree", "topic", "main", repo, None, "", 0)
    db.add_workspace(ws)
    for agent_id, parent, mode, heavy in (("root", None, "interactive", root_heavy), ("w", "root", "assign", False)):
        agent = Agent(agent_id, ws.id, "proofreader", "claude", parent, mode, "starting", "", None, 0)
        db.add_agent(agent)
        model = agents._profile_for(db, agent, ws).model
        assert (model == default_model("claude", supervisor=True)) is heavy, model
