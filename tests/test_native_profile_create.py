import pytest

from brindle import config, profiles, providers
from brindle.native import catalog, runner
from brindle.pro import managed_models, team_policy
from brindle.service.routing import RoutingPolicy

from test_daemon_actions import _send


@pytest.mark.parametrize("endpoint", [
    pytest.param("http://localhost:65536/v1", marks=pytest.mark.variant(
        "an out-of-range port in a persisted endpoint must take precedence over a policy denial")),
    pytest.param("http://user:secret@localhost:11434/v1", marks=pytest.mark.variant(
        "userinfo must be rejected even when a managed endpoint would replace the persisted endpoint")),
    pytest.param("user:secret@localhost:11434/v1", marks=pytest.mark.variant(
        "a scheme-less address can hide credentials outside the parsed authority")),
    pytest.param("https://gateway.example/v1?api-key=secret", id="query-key", marks=pytest.mark.variant(
        "a query credential may not be persisted even when the managed route replaces it")),
    pytest.param("https://gateway.example/v1#secret", id="fragment", marks=pytest.mark.variant(
        "a fragment may carry a credential independently of the query")),
])
def test_native_profile_create_rejects_invalid_persisted_endpoint(repo, monkeypatch, endpoint):
    managed = managed_models.Managed("acme", team_policy.ProviderConfig(
        "openai-compatible", endpoint="https://gateway.example/v1", model_ids=("effective",)), False)
    policy = team_policy.OrgPolicy("acme", 1, allowed_models=("other",))
    monkeypatch.setattr(team_policy.ProPolicy, "policy", lambda self: policy)
    monkeypatch.setattr(managed_models, "current", lambda repo: managed)
    monkeypatch.setattr(providers, "unusable", lambda provider: None)
    body = {"repo": str(repo), "name": "my-server", "provider": "native",
            "model": "requested", "base_url": endpoint}

    status, out = _send("POST", "/v1/profiles", body)
    assert status == 400
    assert endpoint not in str(out)
    assert "secret" not in str(out)
    assert not (config.user_profiles_dir() / "my-server.md").exists()


@pytest.mark.parametrize("endpoint", [
    pytest.param("https://openrouter%2Eai/api/v1", id="encoded-host", marks=pytest.mark.variant(
        "the client rejects a percent-encoded hostname even without an org policy")),
    pytest.param("http://localhost/my models", id="space-in-path", marks=pytest.mark.variant(
        "a valid hostname does not make an unescaped space in the request path usable")),
    pytest.param("http://local host/v1", id="space-in-host", marks=pytest.mark.variant(
        "a valid request path does not make an unescaped space in the authority usable")),
    pytest.param("https://gateway.example/v1?api-version=2024-10-21", id="openai-query", marks=pytest.mark.variant(
        "OpenAI-compatible requests append the completion path directly to the base URL")),
])
def test_native_profile_create_rejects_unusable_endpoint(repo, monkeypatch, endpoint):
    monkeypatch.setattr(providers, "unusable", lambda provider: None)
    body = {"repo": str(repo), "name": "my-server", "provider": "native",
            "model": "qwen3-coder:30b", "base_url": endpoint}

    assert _send("POST", "/v1/profiles", body)[0] == 400
    assert not (config.user_profiles_dir() / "my-server.md").exists()


@pytest.mark.parametrize("endpoint, model, completion_url", [
    pytest.param("http://localhost:11434/v1", "qwen3-coder:30b",
                 "http://localhost:11434/v1/chat/completions", id="openai",
                 marks=pytest.mark.variant("an authorized OpenAI-compatible endpoint with an explicit port survives creation and constructs its completion URL")),
    pytest.param("https://example.openai.azure.com/openai?api-version=2024-10-21", "azure/gpt-4o",
                 "https://example.openai.azure.com/openai/deployments/gpt-4o/chat/completions?api-version=2024-10-21",
                 id="azure", marks=pytest.mark.variant("Azure resolves its API from the catalog and preserves its query")),
])
def test_native_profile_create_preserves_the_authorized_endpoint(repo, monkeypatch, endpoint, model, completion_url):
    monkeypatch.setenv("AZURE_API_KEY", "test-key")
    access = team_policy.Access(org_id="acme", allowed_providers=("native",))
    monkeypatch.setattr(team_policy, "access", lambda repo: access)
    monkeypatch.setattr(providers, "unusable", lambda provider: None)
    monkeypatch.setattr(catalog, "refresh_async", lambda: None)
    monkeypatch.setattr(catalog, "_read_cache", lambda: {"azure": {"models": {"gpt-4o": {}}}})
    body = {"repo": str(repo), "name": "my-server", "provider": "native",
            "model": model, "base_url": endpoint}

    assert _send("POST", "/v1/profiles", body)[0] == 200

    saved = profiles.load_profile("my-server", str(repo))
    route = runner.endpoint_for(saved)
    assert route.base_url == endpoint
    assert route.url() == completion_url
    assert RoutingPolicy.load(str(repo)).refusal(saved) is None


@pytest.mark.variant("creation must check the managed model rather than the requested model")
@pytest.mark.parametrize("grant, status", [("requested", 403), ("effective", 200)])
def test_native_profile_create_checks_the_effective_managed_model(repo, monkeypatch, grant, status):
    endpoint = "https://gateway.example/v1"
    managed = managed_models.Managed("acme", team_policy.ProviderConfig(
        "openai-compatible", endpoint=endpoint, model_ids=("effective",)), False)
    policy = team_policy.OrgPolicy("acme", 1, allowed_models=(grant,))
    monkeypatch.setattr(team_policy.ProPolicy, "policy", lambda self: policy)
    monkeypatch.setattr(managed_models, "current", lambda repo: managed)
    monkeypatch.setattr(providers, "unusable", lambda provider: None)
    body = {"repo": str(repo), "name": "my-server", "provider": "native",
            "model": "requested", "base_url": endpoint}

    response, _ = _send("POST", "/v1/profiles", body)
    exists = (config.user_profiles_dir() / "my-server.md").exists()
    assert (response, exists) == (status, status == 200)
    if status == 200:
        saved = profiles.load_profile("my-server", str(repo))
        assert saved.model == "requested"
        route = runner.endpoint_for(managed_models.apply_profile(managed, saved))
        assert (route.base_url, route.model) == (endpoint, "effective")
