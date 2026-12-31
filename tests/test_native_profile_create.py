import pytest

from brindle import config, profiles, providers
from brindle.native import runner
from brindle.pro import managed_models, team_policy
from brindle.service.routing import RoutingPolicy

from test_daemon_actions import _send


@pytest.mark.variant("an allowed explicit endpoint must survive serialization and resolve at launch")
def test_native_profile_create_preserves_the_authorized_endpoint(repo, monkeypatch):
    endpoint = "http://localhost:11434/v1"
    access = team_policy.Access(org_id="acme", allowed_providers=(team_policy.OWN_SERVER,))
    monkeypatch.setattr(team_policy, "access", lambda repo: access)
    monkeypatch.setattr(providers, "unusable", lambda provider: None)
    body = {"repo": str(repo), "name": "my-server", "provider": "native",
            "model": "qwen3-coder:30b", "base_url": endpoint}

    assert _send("POST", "/v1/profiles", body)[0] == 200

    saved = profiles.load_profile("my-server", str(repo))
    route = runner.endpoint_for(saved)
    assert (route.base_url, route.model) == (endpoint, body["model"])
    assert RoutingPolicy.load(str(repo)).refusal(saved) is None


@pytest.mark.variant("a managed endpoint can change an allowed request into a forbidden hosted route")
def test_native_profile_create_refuses_the_effective_managed_endpoint(repo, monkeypatch):
    managed = managed_models.Managed("acme", team_policy.ProviderConfig(
        "openai-compatible", endpoint="https://gateway.example/v1"), False)
    access = team_policy.Access(org_id="acme", allowed_providers=(team_policy.OWN_SERVER,), managed=managed)
    monkeypatch.setattr(team_policy, "access", lambda repo: access)
    monkeypatch.setattr(providers, "unusable", lambda provider: None)
    body = {"repo": str(repo), "name": "my-server", "provider": "native",
            "model": "qwen3-coder:30b", "base_url": "http://localhost:11434/v1"}

    assert _send("POST", "/v1/profiles", body)[0] == 403
    assert not (config.user_profiles_dir() / "my-server.md").exists()
