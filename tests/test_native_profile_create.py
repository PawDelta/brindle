import pytest

from brindle import config, profiles, providers
from brindle.native import runner
from brindle.pro import managed_models, team_policy
from brindle.service.routing import RoutingPolicy

from test_daemon_actions import _send


@pytest.mark.variant("an allowed explicit endpoint must survive serialization and resolve at launch")
def test_native_profile_create_preserves_the_authorized_endpoint(repo, monkeypatch):
    endpoint = "http://localhost:11434/v1"
    access = team_policy.Access(org_id="acme", allowed_providers=("native",))
    monkeypatch.setattr(team_policy, "access", lambda repo: access)
    monkeypatch.setattr(providers, "unusable", lambda provider: None)
    body = {"repo": str(repo), "name": "my-server", "provider": "native",
            "model": "qwen3-coder:30b", "base_url": endpoint}

    assert _send("POST", "/v1/profiles", body)[0] == 200

    saved = profiles.load_profile("my-server", str(repo))
    route = runner.endpoint_for(saved)
    assert (route.base_url, route.model) == (endpoint, body["model"])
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
