"""The cloud routes of the native client: Bedrock (Converse, SigV4) and
Anthropic on Vertex AI. Requests go to a fake opener, never the network."""

from __future__ import annotations

import hashlib
import io
import json
import struct
import urllib.parse
import zlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from brindle import company_login
from brindle.native import cloud
from brindle.native.client import Client, ClientError, Endpoint, ToolCall, ToolSpec
from brindle.native.runner import endpoint_for
from brindle.profiles import load_profile

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc).timestamp()


class FakeResponse:
    def __init__(self, body: bytes, ctype: str):
        self._body = io.BytesIO(body)
        self.headers = {"Content-Type": ctype}

    def read(self, n: int = -1) -> bytes:
        return self._body.read(n)

    def __iter__(self):
        return iter(self._body.readlines())

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    """Stands in for client._opener(): answers each request with the next
    scripted (body, content type) and keeps the requests."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list = []

    def __call__(self):
        return self

    def open(self, req, timeout=None):
        self.requests.append(req)
        body, ctype = self.replies.pop(0)
        return FakeResponse(body, ctype)


@pytest.fixture
def opener(monkeypatch):
    fake = FakeOpener()
    monkeypatch.setattr("brindle.native.client._opener", fake)
    return fake


def frame(event: str, payload: dict, message_type: str = "event") -> bytes:
    """One application/vnd.amazon.eventstream message."""
    headers = b""
    kind = ":exception-type" if message_type == "exception" else ":event-type"
    for name, value in ((kind, event), (":message-type", message_type),
                        (":content-type", "application/json")):
        n, v = name.encode(), value.encode()
        headers += bytes([len(n)]) + n + bytes([7]) + struct.pack(">H", len(v)) + v
    body = json.dumps(payload).encode()
    prelude = struct.pack(">II", 12 + len(headers) + len(body) + 4, len(headers))
    prelude += struct.pack(">I", zlib.crc32(prelude))
    message = prelude + headers + body
    return message + struct.pack(">I", zlib.crc32(message))


# A conversation with a tool round trip, the tool having failed.
SYSTEM = "You are a test worker."
MESSAGES = [
    {"role": "user", "content": "list the files"},
    {"role": "assistant", "content": "Looking.",
     "tool_calls": [ToolCall("tu0", "Bash", {"command": "ls"})]},
    {"role": "tool", "tool_call_id": "tu0", "name": "Bash", "content": "no such dir", "is_error": True},
]
TOOLS = [ToolSpec("Bash", "Run a command", {"type": "object", "additionalProperties": False,
                                             "properties": {"command": {"type": "string"}}})]


def bedrock_client(model: str = "anthropic.claude-x-v1:0") -> Client:
    ep = Endpoint("", model, api="bedrock", region="us-west-2", retries=0)
    auth = cloud.BedrockAuth("us-west-2", credentials=lambda: cloud.AwsCredentials("AKIDTEST", "secret", "sess"),
                             clock=lambda: NOW)
    return Client(ep, auth=auth)


def test_sigv4_matches_the_aws_test_suite():
    # AWS's published SigV4 test suite, case "get-vanilla" (documentation example keys).
    creds = cloud.AwsCredentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
    when = datetime(2015, 8, 30, 12, 36, tzinfo=timezone.utc).timestamp()
    got = cloud.sigv4_headers("GET", "https://example.amazonaws.com/", {}, b"", "us-east-1", "service",
                              creds, when)
    assert got["Authorization"] == (
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/service/aws4_request, "
        "SignedHeaders=host;x-amz-date, "
        "Signature=5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31")
    # Every service but S3 signs the already encoded path encoded once more.
    assert cloud.canonical_uri("/model/a.b%3A0/converse") == "/model/a.b%253A0/converse"


def test_bedrock_streams_a_signed_converse_request(opener):
    opener.replies = [(b"".join([
        frame("messageStart", {"role": "assistant"}),
        frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Try "}}),
        frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "again."}}),
        frame("contentBlockStop", {"contentBlockIndex": 0}),
        frame("contentBlockStart", {"contentBlockIndex": 1,
                                    "start": {"toolUse": {"toolUseId": "tu1", "name": "Bash"}}}),
        frame("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"toolUse": {"input": '{"command": '}}}),
        frame("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"toolUse": {"input": '"ls -a"}'}}}),
        frame("contentBlockStop", {"contentBlockIndex": 1}),
        frame("messageStop", {"stopReason": "tool_use"}),
        frame("metadata", {"usage": {"inputTokens": 40, "outputTokens": 9, "cacheReadInputTokens": 30}}),
    ]), "application/vnd.amazon.eventstream")]
    seen: list[str] = []
    reply = bedrock_client().complete(SYSTEM, MESSAGES, TOOLS, on_text=seen.append)

    req = opener.requests[0]
    assert req.full_url == "https://bedrock-runtime.us-west-2.amazonaws.com/model/anthropic.claude-x-v1%3A0/converse-stream"
    auth = req.get_header("Authorization")
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIDTEST/20261203/us-west-2/bedrock/aws4_request, ")
    assert "x-amz-security-token" in auth and req.get_header("X-amz-security-token") == "sess"
    assert req.get_header("X-api-key") is None
    body = json.loads(req.data)
    assert "stream" not in body and "model" not in body
    assert body["system"] == [{"text": SYSTEM}]
    assert body["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"] == TOOLS[0].parameters
    assert body["messages"][1]["content"] == [
        {"text": "Looking."}, {"toolUse": {"toolUseId": "tu0", "name": "Bash", "input": {"command": "ls"}}}]
    assert body["messages"][2] == {"role": "user", "content": [
        {"toolResult": {"toolUseId": "tu0", "content": [{"text": "no such dir"}], "status": "error"}}]}

    assert seen == ["Try ", "again."]
    assert reply.text == "Try again." and reply.stop_reason == "tool_calls"
    assert [(c.id, c.name, c.arguments) for c in reply.tool_calls] == [("tu1", "Bash", {"command": "ls -a"})]
    assert (reply.usage.input_tokens, reply.usage.output_tokens, reply.usage.cache_read_tokens) == (40, 9, 30)


@pytest.mark.parametrize("model, result", [
    ("anthropic.claude-x-v1:0", {"content": [{"text": "no such dir"}], "status": "error"}),
    # Llama doesn't take Converse's tool status: the failure is said in the text.
    ("us.meta.llama3-3-70b-instruct-v1:0", {"content": [{"text": "Error: no such dir"}]}),
])
def test_bedrock_parses_a_recorded_converse_reply(opener, model, result):
    recorded = {"output": {"message": {"role": "assistant", "content": [
        {"text": "Done."}, {"toolUse": {"toolUseId": "tooluse_x", "name": "Bash", "input": {"command": "pwd"}}}]}},
        "stopReason": "tool_use", "usage": {"inputTokens": 120, "outputTokens": 33, "totalTokens": 153},
        "metrics": {"latencyMs": 812}}
    opener.replies = [(json.dumps(recorded).encode(), "application/json")]
    reply = bedrock_client(model).complete(SYSTEM, MESSAGES, TOOLS)
    req = opener.requests[0]
    assert req.full_url.endswith(f"/model/{urllib.parse.quote(model, safe='')}/converse")
    assert json.loads(req.data)["messages"][2]["content"] == [{"toolResult": {"toolUseId": "tu0", **result}}]
    assert reply.text == "Done." and reply.stop_reason == "tool_calls"
    assert reply.tool_calls[0].arguments == {"command": "pwd"}
    assert (reply.usage.input_tokens, reply.usage.output_tokens) == (120, 33)
    assert reply.model == model


def sse(chunks: list[dict]) -> bytes:
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode()


def test_vertex_gemini_calls_a_function_and_sends_its_signature_back(opener):
    opener.replies = [
        (sse([{"candidates": [{"content": {"role": "model", "parts": [{"text": "Checking "}]}}]},
              {"candidates": [{"content": {"role": "model", "parts": [
                  {"text": "the tree."},
                  {"functionCall": {"name": "Bash", "args": {"command": "ls"}}, "thoughtSignature": "sig-1"}]},
                  "finishReason": "STOP"}],
               "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 12, "cachedContentTokenCount": 20},
               "modelVersion": "gemini-3-pro"}]), "text/event-stream"),
        (json.dumps({"candidates": [{"content": {"role": "model", "parts": [{"text": "Two files."}]},
                                     "finishReason": "STOP"}]}).encode(), "application/json"),
    ]
    ep = Endpoint("", "gemini-3-pro", api="vertex", region="global", project="my-proj", retries=0)
    client = Client(ep, auth=cloud.VertexAuth(token=lambda: ("ya29.test-token", None)))
    seen: list[str] = []
    reply = client.complete(SYSTEM, MESSAGES[:1], TOOLS, on_text=seen.append)

    req = opener.requests[0]
    assert req.full_url == ("https://aiplatform.googleapis.com/v1/projects/my-proj/locations/global/"
                            "publishers/google/models/gemini-3-pro:streamGenerateContent?alt=sse")
    assert req.get_header("Authorization") == "Bearer ya29.test-token"
    body = json.loads(req.data)
    assert "stream" not in body and body["systemInstruction"] == {"parts": [{"text": SYSTEM}]}
    assert body["tools"][0]["functionDeclarations"][0]["parameters"] == {
        "type": "object", "properties": {"command": {"type": "string"}}}
    assert seen == ["Checking ", "the tree."] and reply.text == "Checking the tree."
    assert reply.stop_reason == "tool_calls" and reply.model == "gemini-3-pro"
    [call] = reply.tool_calls
    assert (call.name, call.arguments, call.signature) == ("Bash", {"command": "ls"}, "sig-1")
    assert (reply.usage.input_tokens, reply.usage.output_tokens, reply.usage.cache_read_tokens) == (50, 12, 20)

    history = MESSAGES[:1] + [{"role": "assistant", "content": reply.text, "tool_calls": reply.tool_calls},
                              {"role": "tool", "tool_call_id": call.id, "name": "Bash", "content": "a b"}]
    assert client.complete(SYSTEM, history, TOOLS).text == "Two files."
    contents = json.loads(opener.requests[1].data)["contents"]
    assert opener.requests[1].full_url.endswith("/gemini-3-pro:generateContent")
    assert contents[1] == {"role": "model", "parts": [
        {"text": "Checking the tree."},
        {"functionCall": {"name": "Bash", "args": {"command": "ls"}}, "thoughtSignature": "sig-1"}]}
    assert contents[2] == {"role": "user", "parts": [
        {"functionResponse": {"name": "Bash", "response": {"content": "a b"}}}]}


def test_vertex_partner_model_uses_the_openai_endpoint(opener):
    recorded = {"model": "meta/llama-4-maverick-17b-128e-instruct-maas", "choices": [{"index": 0, "message": {
        "role": "assistant", "content": None, "tool_calls": [{"id": "call_1", "type": "function", "function": {
            "name": "Bash", "arguments": "{\"command\": \"pwd\"}"}}]}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 80, "completion_tokens": 14}}
    opener.replies = [(json.dumps(recorded).encode(), "application/json")]
    ep = Endpoint("", "meta/llama-4-maverick-17b-128e-instruct-maas", api="vertex", region="us-east5",
                  project="my-proj", retries=0)
    reply = Client(ep, auth=cloud.VertexAuth(token=lambda: ("ya29.test-token", None))).complete(SYSTEM, MESSAGES, TOOLS)
    req = opener.requests[0]
    assert req.full_url == ("https://us-east5-aiplatform.googleapis.com/v1/projects/my-proj/locations/us-east5/"
                            "endpoints/openapi/chat/completions")
    assert req.get_header("Authorization") == "Bearer ya29.test-token"
    assert json.loads(req.data)["model"] == "meta/llama-4-maverick-17b-128e-instruct-maas"
    assert reply.stop_reason == "tool_calls" and reply.tool_calls[0].arguments == {"command": "pwd"}


def vertex_sse() -> bytes:
    events = [
        {"type": "message_start", "message": {"model": "claude-x", "usage": {"input_tokens": 12, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "All "}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done."}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


@pytest.mark.parametrize("region, host", [("us-east5", "us-east5-aiplatform.googleapis.com"),
                                          ("global", "aiplatform.googleapis.com")])
def test_vertex_streams_with_a_google_token(opener, region, host):
    opener.replies = [(vertex_sse(), "text/event-stream")]
    ep = Endpoint("", "claude-x@20260101", api="vertex", region=region, project="my-proj", retries=0)
    client = Client(ep, auth=cloud.VertexAuth(token=lambda: ("ya29.test-token", None)))
    seen: list[str] = []
    reply = client.complete(SYSTEM, MESSAGES, TOOLS, on_text=seen.append)

    req = opener.requests[0]
    assert req.full_url == (f"https://{host}/v1/projects/my-proj/locations/{region}/publishers/anthropic/"
                            "models/claude-x%4020260101:streamRawPredict")
    assert req.get_header("Authorization") == "Bearer ya29.test-token"
    body = json.loads(req.data)
    assert body["anthropic_version"] == cloud.VERTEX_ANTHROPIC_VERSION and "model" not in body
    assert body["stream"] is True and body["system"] == SYSTEM
    assert body["messages"][2]["content"][0]["is_error"] is True
    assert seen == ["All ", "done."] and reply.text == "All done." and reply.stop_reason == "stop"


@pytest.mark.parametrize("api", ["bedrock", "vertex"])
def test_credentials_never_go_to_another_host(opener, api):
    def leaked():
        raise AssertionError("credential fetched for a foreign host")

    ep = Endpoint("https://bedrock-runtime.evil.example.com", "claude-x", api=api,
                  region="us-east-1" if api == "bedrock" else "us-east5", project="p", retries=0)
    auth = cloud.BedrockAuth("us-east-1", credentials=leaked) if api == "bedrock" else cloud.VertexAuth(token=leaked)
    with pytest.raises(ClientError, match="refusing to send"):
        Client(ep, auth=auth).complete(SYSTEM, MESSAGES, TOOLS)
    assert opener.requests == []


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_PROFILE", "AWS_DEFAULT_PROFILE",
                 "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "GOOGLE_APPLICATION_CREDENTIALS",
                 "CLOUDSDK_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(company_login, "stored_env", lambda: {})
    return tmp_path


def test_aws_sso_profile_from_brindle_login(home, opener, monkeypatch):
    aws = SimpleNamespace(sso_start_url="https://acme.awsapps.com/start", sso_region="eu-west-1",
                          account_id="123456789012", role_name="BedrockUser", region="eu-west-1")
    company_login.write_aws_profile(home / ".aws" / "config", "brindle-acme", aws)
    monkeypatch.setenv("AWS_PROFILE", "brindle-acme")
    cache = home / ".aws" / "sso" / "cache"
    cache.mkdir(parents=True)
    (cache / (hashlib.sha1(aws.sso_start_url.encode()).hexdigest() + ".json")).write_text(
        json.dumps({"accessToken": "sso-token", "expiresAt": "2026-12-03T18:00:00Z"}))
    opener.replies = [(json.dumps({"roleCredentials": {
        "accessKeyId": "ASIATEST", "secretAccessKey": "s", "sessionToken": "t",
        "expiration": int((NOW + 3600) * 1000)}}).encode(), "application/json")]

    creds = cloud.aws_credentials(now=NOW)
    req = opener.requests[0]
    parts = urllib.parse.urlsplit(req.full_url)
    assert parts.hostname == "portal.sso.eu-west-1.amazonaws.com"
    assert urllib.parse.parse_qs(parts.query) == {"account_id": ["123456789012"], "role_name": ["BedrockUser"]}
    assert req.get_header("X-amz-sso_bearer_token") == "sso-token"
    assert (creds.access_key, creds.session_token, creds.expires) == ("ASIATEST", "t", NOW + 3600)


def test_google_adc_refreshes_an_authorized_user(home, opener):
    adc = home / ".config" / "gcloud" / "application_default_credentials.json"
    adc.parent.mkdir(parents=True)
    adc.write_text(json.dumps({"type": "authorized_user", "client_id": "cid", "client_secret": "cs",
                               "refresh_token": "rt"}))
    opener.replies = [(json.dumps({"access_token": "ya29.fresh", "expires_in": 3599}).encode(),
                       "application/json")]
    assert cloud.google_access_token(now=NOW) == ("ya29.fresh", NOW + 3599)
    req = opener.requests[0]
    assert req.full_url == cloud.GOOGLE_TOKEN_URL
    assert urllib.parse.parse_qs(req.data.decode())["grant_type"] == ["refresh_token"]


def test_a_native_profile_names_a_cloud_route(tmp_path):
    d = tmp_path / ".brindle" / "agents"
    d.mkdir(parents=True)
    arn = "arn:aws:bedrock:eu-central-1:123456789012:inference-profile/eu.anthropic.claude-x"
    (d / "bed.md").write_text(f"---\nname: bed\nprovider: native\napi: bedrock\nregion: eu-central-1\n"
                              f"model: {arn}\n---\nYou work.\n")
    ep = endpoint_for(load_profile("bed", str(tmp_path)))
    assert (ep.api, ep.region, ep.model) == ("bedrock", "eu-central-1", arn)
    assert ep.url().startswith("https://bedrock-runtime.eu-central-1.amazonaws.com/model/arn%3Aaws%3Abedrock")
