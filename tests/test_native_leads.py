"""New session's "In brindle" group: the models a session's lead can run on in
brindle's own loop (native.leads, GET /providers/native-leads)."""

from brindle import keystore
from brindle.native import leads


def test_lead_models_offer_keys_and_runnable_profiles_never_a_subscription(repo, monkeypatch):
    for names, *_ in leads.KEYS:
        for name in names:
            monkeypatch.delenv(name, raising=False)
    keystore.set_key("ANTHROPIC_API_KEY", "sk-ant-test-stored-1234")
    # A subscription token in the environment, and a profile that would send it: never offered.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-test-token")
    d = repo / ".brindle" / "agents"
    d.mkdir(parents=True)
    (d / "sub.md").write_text("---\nname: sub\nprovider: native\napi: anthropic\nbase_url: https://api.anthropic.com\n"
                              "model: claude-opus-5\napi_key_env: CLAUDE_CODE_OAUTH_TOKEN\n---\nhi\n")
    # A local model: offered only once the local server has it.
    (d / "mine.md").write_text("---\nname: mine\nprovider: native\napi: openai\nbase_url: http://127.0.0.1:8000/v1\n"
                               "model: tiny-coder\n---\nhi\n")
    pulled: set[str] = set()

    def offered() -> list[tuple[str, str, str | None]]:
        return [(lead.model, lead.pays, lead.profile)
                for lead in leads.lead_models(str(repo), local_has=lambda host, model: model in pulled)]

    # Nothing picked yet: a session leads on the key's medium model, not its priciest.
    assert leads.default_lead(leads.lead_models(str(repo), local_has=lambda *a: False)).model == "anthropic/claude-sonnet-5-5"
    assert offered() == [("anthropic/claude-opus-5-5", "Anthropic key", None),
                    ("anthropic/claude-sonnet-5-5", "Anthropic key", None),
                    ("anthropic/claude-haiku-5-5", "Anthropic key", None)]
    pulled.add("tiny-coder")
    assert ("tiny-coder", "This machine", "mine") in offered()
