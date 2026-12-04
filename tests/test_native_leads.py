"""New session's "In brindle" group: the models a session's lead can run on in
brindle's own loop (native.leads, GET /providers/native-leads)."""

from brindle import keystore, model_availability
from brindle.native import leads, serve


def _no_keys(monkeypatch):
    for names, *_ in leads.KEYS:
        for name in names:
            monkeypatch.delenv(name, raising=False)


def _profile(repo, name: str, body: str) -> None:
    d = repo / ".brindle" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.md").write_text(f"---\nname: {name}\nprovider: native\n{body}---\nhi\n")


def test_key_models_come_from_the_catalog_resolver_and_never_a_subscription(repo, monkeypatch):
    _no_keys(monkeypatch)
    keystore.set_key("ANTHROPIC_API_KEY", "sk-ant-test-stored-1234")
    # A subscription token in the environment, and a profile that would send it: never offered.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-test-token")
    _profile(repo, "sub", "api: anthropic\nbase_url: https://api.anthropic.com\nmodel: claude-opus-5\n"
                          "api_key_env: CLAUDE_CODE_OAUTH_TOKEN\n")
    # Models.dev lists Opus and two Sonnets (the older one gives way to the newer); Haiku's entry
    # can't be resolved to an endpoint; Fable isn't listed at all.
    data = {"anthropic": {"npm": "@ai-sdk/anthropic", "env": ["ANTHROPIC_API_KEY"], "models": {
        "claude-opus-5-5": {"limit": {"context": 200000, "output": 32000}},
        "claude-sonnet-4-5": {"limit": {"context": 200000, "output": 32000}},
        "claude-sonnet-5-5": {"limit": {"context": 200000, "output": 32000}},
        "claude-haiku-5-5": {"limit": "malformed"},
    }}}
    rows = leads.lead_models(str(repo), catalog_data=data, local_has=lambda *a: False)
    assert [(r.model, r.pays, r.profile) for r in rows] == [
        ("anthropic/claude-opus-5-5", "Anthropic key", None),
        ("anthropic/claude-sonnet-5-5", "Anthropic key", None),
    ]
    # Nothing picked yet: a session leads on the key's medium model, not its priciest.
    assert leads.default_lead(rows).model == "anthropic/claude-sonnet-5-5"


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


def test_cloud_profiles_need_a_good_sign_in_and_the_runner_s_own_checks(repo, monkeypatch):
    _no_keys(monkeypatch)
    _profile(repo, "bed", "api: bedrock\nregion: us-east-1\nmodel: anthropic.claude-sonnet-5-5\n")
    # The runner refuses a cloud profile that names a key: it signs in with the machine's credentials.
    monkeypatch.setenv("BEDROCK_KEY", "test-value")
    _profile(repo, "bedkey", "api: bedrock\nregion: us-east-1\nmodel: anthropic.claude-opus-5-5\n"
                             "api_key_env: BEDROCK_KEY\n")
    signed_in: set[str] = set()

    def offered():
        return [(r.pays, r.profile) for r in leads.lead_models(
            str(repo), catalog_data={}, local_has=lambda *a: False, cloud_ready=lambda api: api in signed_in)]

    assert offered() == []
    signed_in.add("bedrock")
    assert offered() == [("Bedrock", "bed")]
