import json

import pytest

from brindle import learning, model_names, profiles
from brindle.pro import learning as pro_learning
from test_launch_health import detached, flag, launches  # noqa: F401


def test_learner_history_under_an_old_id_is_recorded_under_the_renamed_profile():
    key = pro_learning.OrgKey("org_1", "k1", b"0" * 32)
    task = learning.TaskInfo(repo_root="/repo", task="fix it", profile="developer-codex")
    body = pro_learning.record_payload(key, "id", task, learning.Outcome("merged"))
    assert body["profile"] == "dev.gpt"


@pytest.mark.variant("a built-in profile added without a model entry would show its raw id in the app")
def test_every_builtin_profile_has_a_display_name():
    for name in profiles._builtin_names("brindle.builtin_agents"):
        p = profiles.load_profile(name)
        shown = model_names.describe(p)
        assert set(shown) == {"display", "maker", "tool", "effort"}, name
        assert shown["display"] and shown["maker"] and shown["tool"], name
        assert "default" not in shown["display"].lower(), name
        if p.model:
            assert p.model not in shown["display"], name   # a raw id like gpt-6.1-sol or qwen3-coder:30b
        assert shown["effort"] == p.effort, name


@pytest.mark.variant("a model added to the catalog must reach pricing, display and worker tiers from that one edit")
def test_catalog_models_reach_pricing_display_and_worker_tiers():
    from brindle import model_catalog, pricing, worker_models

    for model in model_catalog.CATALOG.keys() | model_names.MODELS.keys():
        assert pricing.price_for(model) is not None, model
        shown = model_names.model_name(model)
        assert shown.display and shown.display != model, model
        assert shown.family and shown.maker, model
    for model in model_names.MODELS:
        assert worker_models.model_tiers(model), model
    for pick in worker_models.CATALOG:
        found = model_catalog.lookup(pick.model)
        if found:
            assert (pick.label, pick.tiers) == (found.name.display, found.tiers)


@pytest.mark.variant("a version bump must preserve tier priority and saved worker picks")
def test_worker_routes_upgrade_in_place(monkeypatch):
    from brindle import doctor, worker_models
    from brindle.config import DEFAULT_ROUTING, RepoConfig, user_profiles_dir
    from brindle.worker_models import find, runs

    assert DEFAULT_ROUTING["medium"] == [
        "dev.gpt", "dev.claude-sonnet", "developer", "dev.claude-opus", "dev.gpt-terra", "dev.gpt-sol",
    ]
    assert DEFAULT_ROUTING["heavy"] == [
        "dev.claude-opus", "dev.gemini", "developer", "dev.gpt", "dev.gpt-sol", "dev.gpt-astra",
    ]
    monkeypatch.setattr(worker_models, "_signed_in", None)
    monkeypatch.setattr(doctor, "signed_in_providers", lambda: ["codex"])
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    old = user_profiles_dir() / "developer-or-glm-4.6.md"
    old.parent.mkdir(parents=True, exist_ok=True)
    original = "---\nextends: developer-local\nmodel: z-ai/glm-4.6\n---\nPersonal instructions"
    old.write_text(original)
    for profile, old_id, new_id, provider, model in (
        ("dev.gpt-sol", "gpt-6.1-sol", "gpt-6.2-sol", "codex", "gpt-6.2-sol"),
        ("dev.gpt-astra", "gpt-6-astra", "gpt-6.2-astra", "codex", "gpt-6.2-astra"),
        # A hosted pick is never moved to a newer (pricier) model behind the person's back.
        ("developer-or-glm-4.6", "or-glm-4.6", "or-glm-4.6", "native", "z-ai/glm-4.6"),
    ):
        cfg = RepoConfig()
        worker_models.apply(cfg, {"routing_heavy": old_id})
        assert cfg.routing["heavy"] == [profile]
        assert profiles.load_profile(profile).model == model
        pick = find(new_id)
        assert pick is not None and pick.profile == profile
        assert find(old_id) == pick
        assert runs(pick) == (provider, model)
    assert old.read_text() == original


@pytest.mark.parametrize("model, provider, family, display", [
    ("claude-opus-5-7", "claude", "Claude", "Claude Opus 5.7"),
    pytest.param("gpt-6.2-unlisted", "codex", "GPT", "GPT‑6.2 Unlisted", marks=pytest.mark.variant(
        "a new GPT-6.2 suffix must retain the dotted version and never inherit another model's price")),
])
@pytest.mark.variant("an uncatalogued future version must keep its family and version with unknown cost")
def test_uncatalogued_model_keeps_its_family_version_and_unknown_cost(repo, model, provider, family, display):
    from brindle import autopilot, pricing
    from test_pricing import profile

    profile(repo, "future", provider=provider, model=model)
    shown = model_names.describe(profiles.load_profile("future", str(repo)))
    assert shown["display"] == display
    assert model_names.model_name(model).family == family
    assert pricing.price_for(model) is None
    assert autopilot.cost_tier("future", repo_root=str(repo)) == "unknown"


def test_gemini_worker_launch_selects_the_catalog_model(monkeypatch):
    from brindle.providers import Antigravity, LaunchContext

    monkeypatch.setenv("BRINDLE_AGY_BIN", "/bin/agy")
    p = profiles.load_profile("dev.gemini")
    argv = Antigravity().command(LaunchContext("worker", p, None))
    assert argv[argv.index("--model") + 1] == "gemini-4-argon"
    assert argv[argv.index("--effort") + 1] == "high"


@pytest.mark.parametrize("profile, provider, model, display, env", [
    ("review.gpt", "codex", "gpt-6.2-sol", "GPT‑6.2 Sol", {}),
    pytest.param("review.opencode", "opencode", "opencode/beam-free", "Beam Free", {}, marks=pytest.mark.variant(
        "OpenCode must prefer its merged configured model to the catalog fallback")),
    pytest.param("developer", "claude", "opus", "Claude Opus 5.6", {}, marks=pytest.mark.variant(
        "a configured Opus alias must reach Claude Code so older accounts can still run it")),
    pytest.param("developer", "claude", "sonnet", "Claude Sonnet 5.6", {}, marks=pytest.mark.variant(
        "a configured Sonnet alias must stay floating even when it matches the default model family")),
    pytest.param("developer", "claude", "claude-sonnet-5-5[1m]", "Claude Sonnet 5.5",
                 {"ANTHROPIC_MODEL": "sonnet[1m]", "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5"},
                 id="sonnet-context", marks=pytest.mark.variant("a family override must preserve the requested context")),
    pytest.param("developer", "claude", "claude-opus-5-5[1m]", "Claude Opus 5.5",
                 {"ANTHROPIC_MODEL": "opus[1m]", "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5[1m]"},
                 id="opus-context", marks=pytest.mark.variant("a context-qualified override must not double the suffix")),
])
@pytest.mark.variant("each provider must show the chosen model for an unpinned profile")
def test_unpinned_profile_shows_the_launched_model(db, repo, monkeypatch, codex_default_model, launches, detached,
                                                  profile, provider, model, display, env):
    from types import SimpleNamespace

    from brindle import agents, codex_hook, model_availability, policy, providers, spawn, view, workspaces
    from brindle.service.routing import RoutingPolicy

    class AppServer:
        def __init__(self, *args, **kwargs):
            pass

        def call(self, method, params):
            if method == "config/read":
                return {"config": {}, "layers": []}
            assert method == "model/list"
            return {"data": [{"model": "gpt-6.1-terra", "isDefault": True}]}

        def close(self):
            pass

    monkeypatch.setattr(codex_hook, "_AppServer", AppServer)
    monkeypatch.setattr(providers, "codex_default_model", codex_default_model)
    monkeypatch.setattr(agents, "_model_checker", model_availability.ModelAvailabilityChecker(
        discover=lambda request, limit: model_availability.Catalog(frozenset(), "codex", complete=False)))
    monkeypatch.setattr(agents, "_effective_window_env", lambda *args: env)
    monkeypatch.setattr(codex_hook, "launch_flags", lambda *args, **kwargs: [])
    monkeypatch.setattr(providers, "trust_codex_project", lambda *args: None)
    if provider == "opencode":
        read = spawn.read

        def configured(argv, *args, **kwargs):
            if argv[1:] == ["debug", "config", "--pure"]:
                return SimpleNamespace(stdout='{"model":"opencode/beam-free"}', returncode=0)
            return read(argv, *args, **kwargs)

        monkeypatch.setattr(spawn, "read", configured)
    if env:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
    elif provider == "claude":
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        settings = repo / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"model": model}))
    ws = workspaces.adopt_root(db, str(repo))
    agent = agents.spawn(db, ws, profile, mode="assign" if provider == "claude" else "review", background_setup=True)
    [argv] = launches
    assert flag(argv, "--model") == model
    assert policy._profile_fields(profile, ws.repo_root) == (provider, model)
    assert RoutingPolicy.load(ws.repo_root).runs(profile) == (provider, model)
    entry = view.agent_entry(db, agent, alive=False)
    assert (entry["model"], entry["model_display"]) == (model, display)


@pytest.mark.parametrize("model, provider, display", [
    pytest.param("claude-sonnet-5-5[1m]", "claude", "Claude Sonnet 5.5", marks=pytest.mark.variant(
        "a context-window suffix must preserve the Claude model's display name")),
    pytest.param("eu.anthropic.claude-opus-x-v1:0", "claude", "Claude Opus X", marks=pytest.mark.variant(
        "an uncatalogued Bedrock model must still lose its serving version")),
    pytest.param("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "native", "Claude Sonnet 4.5",
                 marks=pytest.mark.variant("Bedrock inference profile IDs include both a date and a serving version")),
    pytest.param("us.amazon.nova-pro-v1:0", "native", "Nova Pro",
                 marks=pytest.mark.variant("Bedrock strips the region and a non-Anthropic publisher")),
    pytest.param("meta.llama3-3-70b-instruct-v1:0", "native", "Llama3 3 70B Instruct",
                 marks=pytest.mark.variant("Bedrock publisher prefixes do not require a region")),
    pytest.param("publishers/google/models/gemini-3.8-flash-001", "native", "Gemini 3.8 Flash",
                 marks=pytest.mark.variant("Vertex publisher paths can qualify a versioned model")),
    pytest.param("publishers/anthropic/models/claude-sonnet-4-5@20250929", "native", "Claude Sonnet 4.5",
                 marks=pytest.mark.variant("Vertex supports publisher snapshots separated by an at sign")),
    pytest.param("azure/gpt-5.4-mini-2026-04-01", "native", "GPT‑5.4 Mini", marks=pytest.mark.variant(
        "an ISO-dated deployment should show the underlying model")),
    pytest.param("deepseek/deepseek-v3", "native", "DeepSeek V3", marks=pytest.mark.variant(
        "an OpenRouter vendor ID must retain the model's v3 version")),
    pytest.param("mistral-large-v2", "native", "Mistral Large V2", marks=pytest.mark.variant(
        "a plain model's version is part of its name")),
    pytest.param("mistral.mistral-large-2411", "native", "Mistral Large 2411", marks=pytest.mark.variant(
        "strip a Bedrock publisher without a serving suffix and retain the four-digit release")),
    pytest.param("llama-3.3-70b", "native", "Llama 3.3 70B", marks=pytest.mark.variant(
        "a dotted model version and size are part of its name")),
])
def test_full_model_ids_resolve_to_their_model(model, provider, display):
    assert model_names.model_name(model, provider).display == display


@pytest.mark.variant("a hosted native session needs its concrete model label before a reply supplies one")
def test_hosted_native_agent_shows_its_profile_model_before_any_reply(db, repo, monkeypatch):
    from brindle import config, view, workspaces
    from brindle.db import Agent
    from test_pricing import profile

    profile(repo, "hosted", provider="native", model="gpt-5.4-mini", base_url="https://api.openai.com/v1")
    monkeypatch.setattr(config, "user_settings", lambda: {"native_view": True})
    ws = workspaces.adopt_root(db, str(repo))
    agent = Agent("n1", ws.id, "hosted", "native", None, "handoff", "processing", "%1", None, 1.0)
    db.add_agent(agent)
    entry = view.agent_entry(db, agent, alive=True, read_screen=False)
    assert (entry["surface"], entry["local"]) == ("native", False)
    assert entry["model_display"] == "GPT‑5.4 Mini"


@pytest.mark.parametrize("base, display, successor", [
    ("gemini-4-argon", "Gemini 4 Argon", "gemini-4-neon"),
    ("gemini-4-hydrogen", "Gemini 4 Hydrogen", "gemini-helium"),
])
@pytest.mark.variant("effort must survive a model rename even when the successor drops its version")
def test_discovered_effort_variant_uses_canonical_price_and_reports_effort(base, display, successor):
    from brindle import model_catalog, pricing, worker_models
    from brindle.usage import Usage, usage_cost

    model = f"{base}-high"
    p = profiles.Profile(name="discovered", description="", provider="antigravity", prompt="", model=model)
    shown = model_names.describe(p)
    assert shown["display"] == display and shown["effort"] == "high"
    price = pricing.price_for(base)
    assert usage_cost(Usage(input_tokens=1_000_000, model=model)) == price.input
    assert worker_models.model_tiers(model) == worker_models.model_tiers(base)
    assert f"{successor}-high" in model_catalog.newer_versions(model)


@pytest.mark.parametrize("env, pane, daemon, picked, model", [
    ({"GEMINI_MODEL": "gemini-3-pro"}, None, None, "Gemini Helium (High)", "gemini-3-pro"),
    # Set only in tmux: the launch passes the pane's environment in.
    ({}, {"GEMINI_MODEL": "gemini-3-pro"}, None, "Gemini Helium (High)", "gemini-3-pro"),
    # Removed since the daemon started: only the daemon still has it.
    ({}, {}, "gemini-3-pro", "Gemini Helium (High)", "gemini-helium-high"),
    # agy runs another model without a word when --model names one it doesn't know.
    ({}, None, None, "Claude Sonnet 4.6 (Thinking)", None),
])
@pytest.mark.variant("the Gemini default must not replace a model the person set in the environment or in agy")
def test_gemini_default_keeps_the_persons_own_model(tmp_path, monkeypatch, env, pane, daemon, picked, model):
    from brindle import antigravity, providers

    for key in ("GEMINI_MODEL", "MODEL"):
        monkeypatch.delenv(key, raising=False)
    if daemon:
        monkeypatch.setenv("GEMINI_MODEL", daemon)
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"model": picked}))
    monkeypatch.setattr(antigravity, "settings_path", lambda: settings)
    p = profiles.Profile(name="unpinned", description="", provider="antigravity", prompt="", env=env)
    assert providers.default_launch_model(p, str(tmp_path), env=pane) == model


@pytest.mark.parametrize("name, reviewer", [
    ("review.gpt", True),
    ("reviewer-codex", True),
    ("dev.gpt", False),
])
@pytest.mark.variant("role detection must accept old and new reviewer ids and reject developer ids")
def test_reviewer_ids_are_recognised_in_both_spellings(name, reviewer):
    assert model_names.is_reviewer_id(name) is reviewer


@pytest.mark.variant("an org policy written before the rename must keep allowing the same profiles")
def test_an_org_allowlist_written_with_old_ids_still_allows_the_renamed_profiles():
    from brindle.pro.team_policy import Access

    assert Access(allowed_profiles=("developer-codex",)).allows_profile("dev.gpt", "codex", None)
    assert Access(allowed_profiles=("dev.gpt",)).allows_profile("developer-codex", "codex", None)
    assert not Access(allowed_profiles=("dev.claude-sonnet",)).allows_profile("dev.gpt", "codex", None)


@pytest.mark.parametrize("claim, shadowed, blocks", [
    pytest.param(True, False, True, marks=pytest.mark.variant(
        "a live claim saved under the old reviewer id holds the renamed reviewer's slot, so no second reviewer starts")),
    pytest.param(False, False, False, marks=pytest.mark.variant("with no legacy claim, the renamed slot is claimed as usual")),
    pytest.param(True, True, False, marks=pytest.mark.variant(
        "a custom profile under the old id is its own identity: its claim must not block the built-in")),
])
def test_a_legacy_claim_holds_the_renamed_review_slot(db, repo, claim, shadowed, blocks):
    from brindle import agents, workspaces

    ws = workspaces.adopt_root(db, str(repo))
    if shadowed:
        (repo / ".brindle" / "agents").mkdir(parents=True)
        (repo / ".brindle" / "agents" / "reviewer-codex.md").write_text(
            "---\nname: reviewer-codex\nprovider: claude\n---\nDo it.\n")
    if claim:
        db.claim_review(ws.id, "abc123", "reviewer-codex")   # claimed, its reviewer not yet started
    token, holder = agents._claim_review(db, ws, "abc123", "review.gpt")
    assert (token is None) is blocks


def test_handover_from_an_old_predecessor_id_is_found():
    from brindle import cascade
    from test_cascade import _table

    raw = _table(50)
    raw["handover"] = {"developer-heavy>developer-codex": {"p": 0.99, "runs": 10}}
    assert cascade.parse(raw).handover_p("developer-heavy", "dev.gpt") == 0.99


@pytest.mark.variant("an alias must never let a custom profile borrow a built-in's org permission")
def test_a_custom_profile_under_an_old_id_is_not_allowed_by_the_renamed_entry(tmp_path):
    from brindle.pro.team_policy import Access

    repo = tmp_path / "proj"
    (repo / ".brindle" / "agents").mkdir(parents=True)
    (repo / ".brindle" / "agents" / "developer-codex.md").write_text(
        "---\nname: developer-codex\nprovider: codex\n---\nDo it.\n")
    acc = Access(allowed_profiles=("developer-codex",), repo_root=str(repo))
    assert acc.allows_profile("developer-codex", "codex", None)
    assert not acc.allows_profile("dev.gpt", "codex", None)



def _row(*values, why):
    return pytest.param(*values, marks=pytest.mark.variant(why))


@pytest.mark.parametrize("provider, parent, state, fallback", [
    _row("claude", None, "ok", "opus", why="Claude's heavy path is taken at all"),
    _row("claude", "boss", "ok", "sonnet", why="a worker keeps the everyday fallback"),
    _row("claude", None, "capped", "sonnet", why="the heavy model at its limit on the pane's route is not chosen"),
    _row("claude", None, "refused", "sonnet", why="the org's allowlist excluding it is honored"),
    _row("claude", None, "configured", "claude-haiku-5-5", why="the person's own model is never replaced or judged"),
    ("codex", None, "ok", "gpt-6.2-astra"),
    _row("codex", None, "refused", "gpt-6.2-sol", why="the Codex path honors the check's answer"),
])
def test_unset_supervisor_falls_back_to_the_heavy_model_when_it_can_run(tmp_path, monkeypatch, codex_default_model,
                                                                      provider, parent, state, fallback):
    import json
    from types import SimpleNamespace
    from brindle import agents, codex_hook, company_login, provider_health, providers
    from brindle.db import Agent, Workspace
    from brindle.model_catalog import BUILTIN_ALIASES
    from brindle.service.routing import RoutingPolicy

    for key in ("ANTHROPIC_MODEL", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(key, raising=False)
    if state == "configured":
        (tmp_path / "settings.json").write_text(json.dumps({"model": fallback}))
    monkeypatch.setattr(providers, "claude_config_dir", lambda: str(tmp_path))
    monkeypatch.setattr(company_login, "claude_model", lambda *a, **k: None)
    monkeypatch.setattr(providers, "claude_launch_model", lambda alias, *a, **k: alias)
    monkeypatch.setattr(providers, "_codex_config", lambda home: {})
    monkeypatch.setattr(providers, "_codex_configured_model", lambda *a: None)
    monkeypatch.setattr(providers, "codex_default_model", codex_default_model)
    monkeypatch.setattr(codex_hook, "_AppServer", lambda *a, **k: (_ for _ in ()).throw(OSError("no codex")))
    # The pane's route differs from the profile's: the cap that counts is the pane's.
    monkeypatch.setattr(agents, "_effective_window_env", lambda *a, **k: {"ROUTE": "pane"})
    monkeypatch.setattr(agents, "_version_upgrade", lambda *a, **k: str)
    heavy = {BUILTIN_ALIASES.get("opus", "opus"), "opus", "gpt-6.2-astra"}
    monkeypatch.setattr(provider_health, "check", lambda provider, *, model=None, **kw: SimpleNamespace(
        ok=kw["env"] == {"ROUTE": "pane"} and not (state in ("capped", "configured") and model in heavy | {fallback})))
    monkeypatch.setattr(RoutingPolicy, "load", classmethod(lambda cls, *a, **k: SimpleNamespace(
        policy_refusal=lambda profile, provider, model: "not allowed" if state == "refused" and model in heavy else None)))
    ws = Workspace("w", str(tmp_path), "w", "worktree", "b", None, str(tmp_path), None, "t", 0.0)
    agent = Agent("a", ws.id, "supervisor", provider, parent, "interactive", "running", "", None, 0)
    p = profiles.Profile(name="supervisor", description="", provider=provider, prompt="", env={"ROUTE": "profile"})
    assert agents._with_default_model(p, ws, agent, None).model == BUILTIN_ALIASES.get(fallback, fallback)


@pytest.mark.parametrize("checkout", [
    pytest.param(False, marks=pytest.mark.variant("no checkout yet: the page reads routing_default_model")),
    pytest.param(True, marks=pytest.mark.variant("the session's checkout: workspace_models resolves it as a root launches")),
])
def test_the_agents_page_shows_the_model_an_unpinned_supervisor_launches(tmp_path, monkeypatch, checkout):
    from types import SimpleNamespace
    from brindle import agents, keystore, provider_health, providers
    from brindle.db import Workspace
    from brindle.model_catalog import default_model
    from brindle.service.routing import RoutingPolicy

    monkeypatch.setattr(providers, "claude_launch_model", lambda alias, *a, **k: alias)
    monkeypatch.setattr(providers, "claude_config_dir", lambda: str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    monkeypatch.setattr(agents, "_version_upgrade", lambda *a, **k: str)
    monkeypatch.setattr(agents, "_effective_window_env", lambda *a, **k: {})
    monkeypatch.setattr(keystore, "prompts_allowed", lambda: True)
    monkeypatch.setattr(provider_health, "check", lambda *a, **k: SimpleNamespace(ok=True))
    ws = Workspace("w", str(tmp_path), "w", "root", "", None, str(tmp_path), None, "", 0) if checkout else None
    policy = RoutingPolicy.load(str(tmp_path), workspace=ws)
    assert policy.shows("supervisor")[1] == default_model("claude", supervisor=True)
    # Worker routing judges what a worker on it runs: the everyday model.
    assert policy.runs("supervisor")[1] == default_model("claude")
    assert policy.runs("developer")[1] == default_model("claude")
