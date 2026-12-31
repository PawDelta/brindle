"""New session's "In brindle" group: the models a session's lead can run on in
brindle's own loop (native.leads, GET /providers/native-leads)."""

import pytest

from brindle import keystore, model_availability
from brindle.native import catalog, leads, serve


def _no_keys(monkeypatch):
    for provider in catalog.KEY_PROVIDERS.values():
        for name in provider.key_envs:
            monkeypatch.delenv(name, raising=False)


def _profile(repo, name: str, body: str) -> None:
    d = repo / ".brindle" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.md").write_text(f"---\nname: {name}\nprovider: native\n{body}---\nhi\n")


@pytest.mark.parametrize("grant", [
    pytest.param("native", marks=pytest.mark.variant("the legacy native grant covers known kinds only")),
    pytest.param("ollama", marks=pytest.mark.variant("the legacy Ollama grant requires a known own-server kind")),
    pytest.param(None, marks=pytest.mark.variant("an unrestricted listing still skips an unusable endpoint")),
])
def test_malformed_profile_does_not_hide_valid_native_profile(repo, monkeypatch, grant):
    from brindle import autopilot, config, profiles, quota, worker_models
    from brindle.native import runner
    from brindle.pro import team_policy as tp
    from brindle.service.routing import RoutingPolicy

    _no_keys(monkeypatch)
    root = str(repo)
    _profile(repo, "bad", 'base_url: "http://[::1"\nmodel: broken\n')
    _profile(repo, "good", "base_url: http://127.0.0.1:11434/v1\nmodel: usable\n")
    access = tp.Access(org_id="org_1" if grant else None,
                       allowed_providers=(grant,) if grant else None)
    monkeypatch.setattr(tp, "access", lambda root: access)
    monkeypatch.setattr(serve, "ollama_available", lambda: False)
    rows = leads.lead_models(root, catalog_data={}, local_has=lambda *args: True)
    assert "good" in {row.profile for row in rows}
    assert "bad" not in {row.profile for row in rows}
    monkeypatch.setattr(runner, "ollama_kind", lambda *args: False)
    monkeypatch.setattr(serve, "reachable", lambda server: True)
    cfg = config.RepoConfig(routing={"light": ["bad", "good"]})
    _, remaining, skipped, _ = autopilot.eligible(cfg, root, "light")
    assert remaining == ["good"] and len(skipped) == 1
    assert quota.native_down(root, profiles.load_profile("bad", root))
    gate = RoutingPolicy.load(root)
    for name in ("good", "bad"):
        profile = profiles.load_profile(name, root)
        pick = worker_models.Model(name, name, worker_models.LOCAL, "native", name, model=profile.model)
        assert worker_models.allowed(access, pick, root) is (name == "good")
        if grant:
            assert bool(gate.policy_refusal(profile, profile.provider, profile.model)) is (name == "bad")


@pytest.mark.variant("one malformed saved address can abort the scan and hide valid local servers")
def test_local_server_scan_skips_malformed_endpoint(repo):
    root = str(repo)
    _profile(repo, "bad", 'base_url: "http://[::1"\nmodel: broken\n')
    _profile(repo, "good", "base_url: http://127.0.0.1:11434/v1\nmodel: usable\n")
    assert any("good" in server.profiles for server in serve.local_servers(root))


def test_key_models_come_from_the_catalog_resolver_and_never_a_subscription(repo, monkeypatch):
    _no_keys(monkeypatch)
    keystore.set_key("ANTHROPIC_API_KEY", "sk-ant-test-stored-1234")
    # A subscription token in the environment, and a profile that would send it: never offered.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-test-token")
    _profile(repo, "sub", "api: anthropic\nbase_url: https://api.anthropic.com\nmodel: claude-opus-5\n"
                          "api_key_env: CLAUDE_CODE_OAUTH_TOKEN\n")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-1234")
    # Models.dev lists Opus and two Sonnets (the older one gives way to the newer); the newer
    # Haiku's entry can't be resolved to an endpoint, so the older one that can still leads;
    # Fable isn't listed at all. OpenRouter lists brindle's own pick, Qwen3 Coder, which the
    # price catalog doesn't know.
    ok = {"limit": {"context": 200000, "output": 32000}}
    data = {
        "anthropic": {"npm": "@ai-sdk/anthropic", "env": ["ANTHROPIC_API_KEY"], "models": {
            "claude-opus-5-5": ok, "claude-sonnet-4-5": ok, "claude-sonnet-5-5": ok,
            "claude-haiku-5-5": {"limit": "malformed"}, "claude-haiku-4-5": ok,
        }},
        "openrouter": {"npm": "@openrouter/ai-sdk-provider", "env": ["OPENROUTER_API_KEY"],
                       "models": {"qwen/qwen3-coder": ok}},
    }
    rows = leads.lead_models(str(repo), catalog_data=data, local_has=lambda *a: False)
    assert [(r.model, r.pays, r.profile) for r in rows] == [
        ("anthropic/claude-opus-5-5", "Anthropic key", None),
        ("anthropic/claude-sonnet-5-5", "Anthropic key", None),
        ("anthropic/claude-haiku-4-5", "Anthropic key", None),
        ("openrouter/qwen/qwen3-coder", "OpenRouter key", None),
    ]
    # Nothing picked yet: a session leads on the key's medium model, not its priciest.
    assert leads.default_lead(rows).model == "anthropic/claude-sonnet-5-5"
    from brindle.pro import team_policy

    policy = team_policy.Access(allowed_providers=("local-server",))
    monkeypatch.setattr(team_policy, "access", lambda root: policy)
    assert not leads.lead_models(str(repo), catalog_data=data, local_has=lambda *a: False)


@pytest.mark.variant("two reads of the published list in one request would mix versions when a new list arrives between them")
def test_a_model_list_that_changes_mid_request_is_read_once(repo, brindle_home, monkeypatch):
    from test_model_feed import keep, row

    _no_keys(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-1234")
    keep(brindle_home, row())
    resolve = catalog.resolve

    def resolve_as_the_list_changes(*args):
        keep(brindle_home)
        return resolve(*args)

    monkeypatch.setattr(catalog, "resolve", resolve_as_the_list_changes)
    ok = {"limit": {"context": 200000, "output": 32000}}
    data = {"anthropic": {"npm": "@ai-sdk/anthropic", "env": ["ANTHROPIC_API_KEY"],
                          "models": {"claude-opus-5-7": ok, "claude-opus-5-6": ok}}}
    rows = leads.lead_models(str(repo), catalog_data=data, local_has=lambda *a: False)
    assert [(r.model, r.label) for r in rows] == [("anthropic/claude-opus-5-7", "Claude Opus 5.7")]


def test_new_session_lists_every_supported_key_maker(repo, monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "test-mistral-key")
    data = {"mistral": {"name": "Mistral", "env": ["MISTRAL_API_KEY"],
                        "models": {"devstral-small-latest": {"tool_call": True}}}}

    def offered():
        rows = leads.lead_models(str(repo), catalog_data=data, local_has=lambda *a: False)
        return [(r.model, r.pays, r.profile) for r in rows]

    expected = [("mistral/devstral-small-latest", "Mistral key", None)]
    assert offered() == expected
    monkeypatch.delenv("MISTRAL_API_KEY")
    keystore.set_key("MISTRAL_API_KEY", "test-mistral-key")
    assert offered() == expected


def test_local_models_are_asked_the_way_their_server_answers(repo, monkeypatch):
    _no_keys(monkeypatch)
    # An LM Studio server: asked through model_availability's discovery, with its response faked.
    _profile(repo, "mine", "api: openai\nbase_url: http://127.0.0.1:1234/v1\nmodel: tiny-coder\n")
    asked: list[str] = []
    served = {"tiny-coder"}

    def get(url, headers, timeout):
        asked.append(url)
        return {"data": [{"id": m} for m in sorted(served)]}

    monkeypatch.setattr(leads, "_CHECKER", model_availability.ModelAvailabilityChecker(
        discover=lambda req, t: model_availability._native_catalog(req, t, get=get), ttl=0))
    # Ollama isn't installed: the built-in local profile was never set up, so its server isn't asked.
    monkeypatch.setattr(serve, "ollama_available", lambda: False)

    def offered():
        return [(r.model, r.pays, r.profile) for r in leads.lead_models(str(repo), catalog_data={})]

    assert offered() == [("tiny-coder", "This machine", "mine")]
    assert asked == ["http://127.0.0.1:1234/v1/models"]
    served.clear()
    assert offered() == []


def test_cloud_profiles_need_a_credential_the_runner_signs_with(repo, tmp_path, monkeypatch):
    _no_keys(monkeypatch)
    _profile(repo, "bed", "api: bedrock\nregion: us-east-1\nmodel: anthropic.claude-sonnet-5-5\n")
    # The runner refuses a cloud profile that names a key: it signs in with the machine's credentials.
    monkeypatch.setenv("BEDROCK_KEY", "test-value")
    _profile(repo, "bedkey", "api: bedrock\nregion: us-east-1\nmodel: anthropic.claude-opus-5-5\n"
                             "api_key_env: BEDROCK_KEY\n")
    # A plain (not SSO) AWS profile whose keys live in the shared credentials file.
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    config, creds = tmp_path / "aws-config", tmp_path / "aws-credentials"
    config.write_text("[profile dev]\nregion = us-east-1\n")
    creds.write_text("")
    monkeypatch.setenv("AWS_PROFILE", "dev")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(creds))

    def offered():
        return [(r.pays, r.profile) for r in leads.lead_models(str(repo), catalog_data={}, local_has=lambda *a: False)]

    assert offered() == []
    creds.write_text("[dev]\naws_access_key_id = test-id\naws_secret_access_key = test-secret\n")
    assert offered() == [("Bedrock", "bed")]


def test_bedrock_readiness_follows_the_stored_profile_without_minting(repo, tmp_path, monkeypatch):
    import hashlib
    import json

    from brindle import company_login
    from brindle.native import cloud

    _no_keys(monkeypatch)
    _profile(repo, "bed", "api: bedrock\nregion: us-east-1\nmodel: anthropic.claude-sonnet-5-5\n")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    # A broken shared credentials file: the SSO profile never reads it, so it doesn't hide it.
    broken = tmp_path / "aws-credentials"
    broken.write_text("not an ini file\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(broken))
    # `brindle login` stored the SSO profile; the daemon's environment doesn't name it.
    monkeypatch.setattr(company_login, "stored_env", lambda: {"AWS_PROFILE": "corp"})
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / "aws-config"
    config.write_text("[profile corp]\nsso_session = corp\nsso_account_id = 1\nsso_role_name = dev\n"
                      "[sso-session corp]\nsso_start_url = https://corp.example/start\nsso_region = us-east-1\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    cache = tmp_path / ".aws" / "sso" / "cache" / (hashlib.sha1(b"corp").hexdigest() + ".json")
    cache.parent.mkdir(parents=True)

    def no_network(*a, **k):
        raise AssertionError("listing must not mint AWS credentials")

    monkeypatch.setattr(cloud, "_fetch", no_network)

    def offered():
        return [(r.pays, r.profile) for r in leads.lead_models(str(repo), catalog_data={}, local_has=lambda *a: False)]

    cache.write_text(json.dumps({"accessToken": "token", "expiresAt": "2999-01-01T00:00:00Z"}))
    assert offered() == [("Bedrock", "bed")]
    # Expired, or a cache entry that isn't a sign-in (no readable expiry, not an object): no row, no error.
    for broken_cache in ({"accessToken": "token", "expiresAt": "2000-01-01T00:00:00Z"},
                         {"accessToken": "token"}, {"accessToken": "token", "expiresAt": "soon"}, None, []):
        cache.write_text(json.dumps(broken_cache))
        assert offered() == []
    # A number where the timestamp goes: infinite (1e999) or too large to be a time.
    for stamp in ("1e999", "1" + "0" * 400):
        cache.write_text('{"accessToken": "token", "expiresAt": ' + stamp + "}")
        assert offered() == []
    # A live sign-in, but the profile names no role: the runner couldn't sign with it.
    cache.write_text(json.dumps({"accessToken": "token", "expiresAt": "2999-01-01T00:00:00Z"}))
    config.write_text(config.read_text().replace("sso_role_name = dev\n", ""))
    assert offered() == []
