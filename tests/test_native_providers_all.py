"""Models.dev API-key providers in the native client, with no live requests."""

import io
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from brindle.native import catalog, client
from brindle.native.client import Client, Endpoint, ToolSpec
from brindle.native.runner import endpoint_for
from brindle.profiles import load_profile


@pytest.fixture
def provider_table(monkeypatch):
    for name in ("GOOGLE_API_KEY", "GOOGLE_GENERATIVE_AI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    def make(provider, model, env, **kwargs):
        table = {provider: {"env": env, "models": {model: {}}, **kwargs}}
        monkeypatch.setattr(catalog, "_read_cache", lambda: table)
        monkeypatch.setattr(catalog, "refresh_async", lambda: None)
        return table

    return make


@pytest.mark.variant("each provider has an independent catalog ID and API host")
@pytest.mark.parametrize("provider,base_url,key_env", [
    ("google", "https://generativelanguage.googleapis.com/v1beta/openai", "GOOGLE_GENERATIVE_AI_API_KEY"),
    ("mistral", "https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    ("xai", "https://api.x.ai/v1", "XAI_API_KEY"),
    ("groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    ("cerebras", "https://api.cerebras.ai/v1", "CEREBRAS_API_KEY"),
    ("togetherai", "https://api.together.ai/v1", "TOGETHER_API_KEY"),
    ("fireworks-ai", "https://api.fireworks.ai/inference/v1", "FIREWORKS_API_KEY"),
    ("deepseek", "https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    ("deepinfra", "https://api.deepinfra.com/v1/openai", "DEEPINFRA_API_KEY"),
    ("cohere", "https://api.cohere.ai/compatibility/v1", "COHERE_API_KEY"),
    ("openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    ("salad-cloud", "https://ai.salad.cloud/v1", "SALAD_CLOUD_API_KEY"),
    ("venice", "https://api.venice.ai/api/v1", "VENICE_API_KEY"),
    ("vercel", "https://ai-gateway.vercel.sh/v1", "AI_GATEWAY_API_KEY"),
])
def test_resolves_provider_without_a_catalog_url(provider_table, provider, base_url, key_env):
    model, npm = "example", f"@ai-sdk/{provider}"
    if provider == "salad-cloud":
        model, npm = "qwen3.6-35b-a3b", "@saladtechnologies-oss/ai-sdk-provider"
    provider_table(provider, model, [key_env], npm=npm)
    resolved = catalog.resolve(f"{provider}/{model}")
    assert (resolved.base_url, resolved.api, resolved.api_key_env) == (base_url, "openai", key_env)


@pytest.mark.variant("a configured Gemini key alias must work with Google's catalog URL lacking the OpenAI suffix")
def test_google_uses_configured_key_and_compatible_url(provider_table, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fixture-key")
    provider_table("google", "gemini-example", ["GOOGLE_GENERATIVE_AI_API_KEY"],
                   api="https://generativelanguage.googleapis.com/v1beta")
    resolved = catalog.resolve("google/gemini-example")
    assert resolved.base_url == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert resolved.api_key_env == "GEMINI_API_KEY"


def test_azure_reports_missing_resource(provider_table, monkeypatch):
    monkeypatch.delenv("AZURE_RESOURCE_NAME", raising=False)
    provider_table("azure", "gpt-4o", ["AZURE_RESOURCE_NAME", "AZURE_API_KEY"], npm="@ai-sdk/azure")
    with pytest.raises(catalog.CatalogError, match="AZURE_RESOURCE_NAME.*base_url"):
        catalog.resolve("azure/gpt-4o")


@pytest.mark.parametrize("cold_cache", [
    pytest.param(False, id="private-deployment"),
    pytest.param(True, id="cold-cache",
                 marks=pytest.mark.variant("a private deployment with an explicit key must not require a catalog fetch")),
])
def test_explicit_azure_deployment_works_without_catalog_entry(tmp_path, monkeypatch, provider_table, cold_cache):
    monkeypatch.setenv("TEAM_AZURE_KEY", "fixture-key")
    provider_table("azure", "gpt-4o", ["AZURE_RESOURCE_NAME", "AZURE_API_KEY"], npm="@ai-sdk/azure")
    if cold_cache:
        monkeypatch.setattr(catalog, "_read_cache", lambda: None)
        monkeypatch.setattr(catalog, "load", lambda: pytest.fail("explicit Azure profile fetched the catalog"))
    agents = tmp_path / ".brindle" / "agents"
    agents.mkdir(parents=True)
    (agents / "azure-test.md").write_text(
        "---\nprovider: native\nmodel: azure/team-gpt\napi: azure\napi_key_env: TEAM_AZURE_KEY\n"
        "base_url: https://fixture-resource.openai.azure.com/openai/deployments/team-gpt?api-version=2024-06-01\n"
        "---\nAzure worker\n")

    endpoint = endpoint_for(load_profile("azure-test", str(tmp_path)))
    assert urlsplit(endpoint.url()).path == "/openai/deployments/team-gpt/chat/completions"
    assert Client(endpoint)._headers().get("api-key") == "fixture-key"


@pytest.mark.parametrize("model,version,limit_field,cold_cache,explicit", [
    pytest.param("gpt-4o", "2024-06-01", "max_tokens", False, False,
                 marks=pytest.mark.variant("a standard Azure deployment must keep max_tokens on its older API version")),
    pytest.param("o3", "2025-04-01-preview", "max_completion_tokens", True, False,
                 marks=pytest.mark.variant("a cold catalog must still resolve an inferred Azure reasoning route")),
    pytest.param("o3", "2025-04-01-preview", "max_completion_tokens", True, True, id="explicit-cold-o3",
                 marks=pytest.mark.variant("an explicit Azure reasoning route needs the reasoning limit without fetching the catalog")),
])
def test_azure_deployment_request(
        tmp_path, monkeypatch, provider_table, model, version, limit_field, cold_cache, explicit):
    monkeypatch.setenv("AZURE_RESOURCE_NAME", "fixture-resource")
    monkeypatch.setenv("AZURE_API_KEY", "fixture-key")
    table = provider_table("azure", model, ["AZURE_RESOURCE_NAME", "AZURE_API_KEY"], npm="@ai-sdk/azure")
    agents = tmp_path / ".brindle" / "agents"
    agents.mkdir(parents=True)
    profile_file = agents / "azure-test.md"
    profile_file.write_text(f"---\nprovider: native\nmodel: azure/{model}\n---\nAzure worker\n")
    profile = load_profile("azure-test", str(tmp_path))
    assert (profile.base_url, profile.api, profile.api_key_env) == (
        "https://fixture-resource.openai.azure.com", "azure", "AZURE_API_KEY")
    default_url = urlsplit(endpoint_for(profile).url())
    assert default_url.path == f"/openai/deployments/{model}/chat/completions"
    assert parse_qs(default_url.query).get("api-version")

    api_settings = "api: azure\napi_key_env: AZURE_API_KEY\n" if explicit else ""
    profile_file.write_text(
        f"---\nprovider: native\nmodel: azure/{model}\n"
        f"base_url: https://another-resource.openai.azure.com/openai/deployments/team-gpt?api-version={version}\n"
        f"{api_settings}"
        "---\nAzure worker\n")
    if cold_cache:
        monkeypatch.setattr(catalog, "_read_cache", lambda: None)
        monkeypatch.setattr(catalog, "load", lambda: table)
    if explicit:
        monkeypatch.setattr(catalog, "load", lambda: pytest.fail("explicit Azure profile fetched the catalog"))
    endpoint = endpoint_for(load_profile("azure-test", str(tmp_path)))
    requests = []

    class AzureOpener:
        def open(self, request, **kwargs):
            requests.append(request)
            body = {"choices": [{"message": {"tool_calls": [{
                "id": "call_a", "function": {"name": "lookup", "arguments": '{"city":"Paris"}'},
            }]}, "finish_reason": "tool_calls"}]}
            return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(client, "_opener", AzureOpener)
    tool = ToolSpec("lookup", "Look up a city", {"type": "object"})
    reply = Client(endpoint).complete(None, [{"role": "user", "content": "Look up Paris"}], [tool])

    request, = requests
    url = urlsplit(request.full_url)
    assert url.netloc == "another-resource.openai.azure.com"
    assert url.path == "/openai/deployments/team-gpt/chat/completions"
    assert parse_qs(url.query) == {"api-version": [version]}
    assert request.get_header("Api-key") == "fixture-key"
    assert request.get_header("Authorization") is None
    payload = json.loads(request.data)
    assert payload["model"] == "team-gpt"
    assert {"max_tokens", "max_completion_tokens"}.intersection(payload) == {limit_field}
    assert payload[limit_field] == endpoint.max_tokens
    assert payload["tools"][0]["function"]["name"] == "lookup"
    assert [(c.name, c.arguments) for c in reply.tool_calls] == [("lookup", {"city": "Paris"})]


@pytest.mark.parametrize("provider,base_url,message_fields,call_fields", [
    ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
     {"extra_content": {"google": {"thought_signature": "message-signature"}}},
     {"extra_content": {"google": {"thought_signature": "call-signature"}}}),
    ("deepseek", "https://api.deepseek.com", {"reasoning_content": "reasoning for the lookup"}, {}),
])
def test_openai_compatible_tool_history_preserves_provider_fields(
        provider, base_url, message_fields, call_fields):
    call = {"id": "call_a", "type": "function",
            "function": {"name": "lookup", "arguments": '{"city":"Paris"}'}, **call_fields}
    delta = {"tool_calls": [call], **message_fields}

    class Stream(io.BytesIO):
        headers = {"Content-Type": "text/event-stream"}

    native = Client(Endpoint(base_url, f"{provider}-example"))
    stream = Stream(("data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n").encode())
    reply = native._parse_openai(native._read_stream(stream, False, lambda _: None))
    assert [(c.name, c.arguments) for c in reply.tool_calls] == [("lookup", {"city": "Paris"})]
    history = [
        {"role": "assistant", "content": reply.text, "tool_calls": reply.tool_calls, "raw": reply.raw},
        {"role": "tool", "tool_call_id": "call_a", "content": "found"},
    ]
    assistant, result = native._openai_request(None, history, [])["messages"]
    for name, value in message_fields.items():
        assert assistant[name] == value
    for name, value in call_fields.items():
        assert assistant["tool_calls"][0][name] == value
    assert result["tool_call_id"] == assistant["tool_calls"][0]["id"]
