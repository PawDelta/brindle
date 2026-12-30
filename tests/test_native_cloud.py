"""The cloud routes of the native client: Bedrock (Converse, SigV4) and
Vertex AI (Claude, Gemini, Muse, partner models). Requests go to a fake
opener, never the network."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import struct
import urllib.parse
import zlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from brindle import company_login
from brindle.native import cloud
from brindle.native.client import Client, ClientError, Endpoint, ToolCall, ToolSpec
from brindle.native.loop import LoopConfig, NativeAgent
from brindle.native.permissions import Permissions
from brindle.native.runner import endpoint_for
from brindle.native.tools import Tool, Toolbox, ToolResult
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


def eventstream(*frames: bytes) -> tuple[bytes, str]:
    return b"".join(frames), "application/vnd.amazon.eventstream"


def sse(chunks: list[dict]) -> tuple[bytes, str]:
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks).encode(), "text/event-stream"


def as_json(data: dict) -> tuple[bytes, str]:
    return json.dumps(data).encode(), "application/json"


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
TOKEN = cloud.VertexAuth(token=lambda: ("ya29.test-token", None))


def bedrock_client(model: str = "anthropic.claude-x-v1:0") -> Client:
    ep = Endpoint("", model, api="bedrock", region="us-west-2", retries=0)
    auth = cloud.BedrockAuth("us-west-2", credentials=lambda: cloud.AwsCredentials("AKIDTEST", "secret", "sess"),
                             clock=lambda: NOW)
    return Client(ep, auth=auth)


def vertex_client(model: str, region: str = "global") -> Client:
    return Client(Endpoint("", model, api="vertex", region=region, project="my-proj", retries=0), auth=TOKEN)


def lookup_agent(client: Client, seen: list[str], answer: str = "a b") -> NativeAgent:
    """The real loop with one harmless tool, Lookup, that always answers ``answer``."""
    box = Toolbox().add(Tool("Lookup", "Look something up", {"type": "object", "properties": {
        "q": {"type": ["string", "null"]}}}, lambda args: ToolResult(answer)))
    return NativeAgent(client, box, Permissions("bypassPermissions", []), SYSTEM, on_text=seen.append)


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
    opener.replies = [eventstream(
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
    )]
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


def signed_call(reasoning: str, signature: str, tool_id: str) -> tuple[bytes, str]:
    """A converse-stream reply: signed reasoning (in two pieces), then a Lookup call."""
    half = len(reasoning) // 2
    return eventstream(
        frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": reasoning[:half]}}}),
        frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": reasoning[half:]}}}),
        frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"reasoningContent": {"signature": signature}}}),
        frame("contentBlockStart", {"contentBlockIndex": 1, "start": {"toolUse": {"toolUseId": tool_id, "name": "Lookup"}}}),
        frame("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"toolUse": {"input": '{"q": "x"}'}}}),
        frame("messageStop", {"stopReason": "tool_use"}))


def said(text: str) -> tuple[bytes, str]:
    return eventstream(frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": text}}),
                       frame("messageStop", {"stopReason": "end_turn"}))


def signed_turn(reasoning: str, signature: str, tool_id: str) -> dict:
    return {"role": "assistant", "content": [
        {"reasoningContent": {"reasoningText": {"text": reasoning, "signature": signature}}},
        {"toolUse": {"toolUseId": tool_id, "name": "Lookup", "input": {"q": "x"}}}]}


def test_bedrock_sends_signed_reasoning_back_with_the_tool_result(opener):
    opener.replies = [signed_call("Need the files.", "rsig==", "tu1"), said("Found a b."),
                      signed_call("Look again.", "rsig2==", "tu2"), said("Still.")]
    seen: list[str] = []
    agent = lookup_agent(bedrock_client("us.anthropic.claude-y-v1:0"), seen, answer="a b " * 200)
    assert agent.run("find it") == "Found a b."

    messages = json.loads(opener.requests[1].data)["messages"]
    assert messages[1] == signed_turn("Need the files.", "rsig==", "tu1")
    assert messages[2] == {"role": "user", "content": [
        {"toolResult": {"toolUseId": "tu1", "content": [{"text": "a b " * 200}]}}]}
    assert seen == ["Found a b."]

    # The loop trims the old tool result: the conversation restarts there, so
    # the old signed turn goes back without its reasoning and signature...
    agent.config = LoopConfig(context_tokens=150, keep_recent=2, old_result_chars=10)
    agent.toolbox.add(Tool("Lookup", "Look something up", {"type": "object"}, lambda args: ToolResult("c")))
    assert agent.run("again") == "Still."
    messages = json.loads(opener.requests[2].data)["messages"]
    assert messages[1] == {"role": "assistant", "content": [
        {"toolUse": {"toolUseId": "tu1", "name": "Lookup", "input": {"q": "x"}}}]}
    assert messages[2]["content"][0]["toolResult"]["content"] == [{"text": "a b a b a \n[trimmed]"}]
    # ...while the turn signed after the restart goes back with its signature.
    messages = json.loads(opener.requests[3].data)["messages"]
    assert messages[1] == {"role": "assistant", "content": [
        {"toolUse": {"toolUseId": "tu1", "name": "Lookup", "input": {"q": "x"}}}]}
    assert messages[5] == signed_turn("Look again.", "rsig2==", "tu2")


def test_bedrock_llama_takes_a_failed_tool_in_its_text(opener):
    model = "us.meta.llama3-3-70b-instruct-v1:0"
    opener.replies = [as_json({"output": {"message": {"role": "assistant", "content": [
        {"text": "Done."}, {"toolUse": {"toolUseId": "tooluse_x", "name": "Bash", "input": {"command": "pwd"}}}]}},
        "stopReason": "tool_use", "usage": {"inputTokens": 120, "outputTokens": 33, "totalTokens": 153},
        "metrics": {"latencyMs": 812}})]
    reply = bedrock_client(model).complete(SYSTEM, MESSAGES, TOOLS)
    req = opener.requests[0]
    assert req.full_url.endswith(f"/model/{urllib.parse.quote(model, safe='')}/converse")
    # Llama doesn't take Converse's tool status: the failure is said in the text.
    assert json.loads(req.data)["messages"][2]["content"] == [
        {"toolResult": {"toolUseId": "tu0", "content": [{"text": "Error: no such dir"}]}}]
    assert reply.text == "Done." and reply.stop_reason == "tool_calls"
    assert reply.tool_calls[0].arguments == {"command": "pwd"}
    assert (reply.usage.input_tokens, reply.usage.output_tokens) == (120, 33)


@pytest.mark.variant("Vertex Claude must stream through the regional publisher endpoint with a Google bearer token")
def test_vertex_claude_streams_with_a_google_token(opener):
    events = [
        {"type": "message_start", "message": {"model": "claude-x", "usage": {"input_tokens": 12, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "All "}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "done."}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
    ]
    opener.replies = [sse(events)]
    seen: list[str] = []
    reply = vertex_client("claude-x@20260101", "us-east5").complete(SYSTEM, MESSAGES, TOOLS, on_text=seen.append)

    req = opener.requests[0]
    assert req.full_url == ("https://us-east5-aiplatform.googleapis.com/v1/projects/my-proj/locations/us-east5/"
                            "publishers/anthropic/models/claude-x%4020260101:streamRawPredict")
    assert req.get_header("Authorization") == "Bearer ya29.test-token"
    body = json.loads(req.data)
    assert body["anthropic_version"] == cloud.VERTEX_ANTHROPIC_VERSION and "model" not in body
    assert body["stream"] is True and body["system"] == SYSTEM
    assert body["messages"][2]["content"][0]["is_error"] is True
    assert seen == ["All ", "done."] and reply.text == "All done." and reply.stop_reason == "stop"


def test_vertex_gemini_sends_its_signed_parts_back_in_order_across_a_save(opener, tmp_path):
    gemini = lambda parts, **extra: {"candidates": [{"content": {"role": "model", "parts": parts}, **extra}]}  # noqa: E731
    opener.replies = [
        sse([gemini([{"text": "Checking "}]),
             gemini([{"text": "the tree. "}]),
             gemini([{"text": "Done.", "thoughtSignature": "sig-0"},
                     {"functionCall": {"name": "Lookup", "args": {"q": "x"}}, "thoughtSignature": "sig-1"},
                     {"text": " And more."}]),
             gemini([{"text": "", "thoughtSignature": "sig-2"}], finishReason="STOP")
             | {"usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 12,
                                  "cachedContentTokenCount": 20}, "modelVersion": "gemini-3-pro"}]),
        sse([gemini([{"text": "Two files."}], finishReason="STOP")]),
        sse([gemini([{"text": "Still two."}], finishReason="STOP")]),
    ]
    seen: list[str] = []
    agent = lookup_agent(vertex_client("gemini-3-pro"), seen)
    assert agent.run("list the files") == "Two files."
    assert seen[:4] == ["Checking ", "the tree. ", "Done.", " And more."]

    req = opener.requests[0]
    assert req.full_url == ("https://aiplatform.googleapis.com/v1/projects/my-proj/locations/global/"
                            "publishers/google/models/gemini-3-pro:streamGenerateContent?alt=sse")
    assert req.get_header("Authorization") == "Bearer ya29.test-token"
    body = json.loads(req.data)
    assert "stream" not in body and body["systemInstruction"] == {"parts": [{"text": SYSTEM}]}
    assert body["tools"][0]["functionDeclarations"][0]["parameters"] == {
        "type": "object", "properties": {"q": {"nullable": True, "type": "string"}}}

    agent.save(tmp_path / "conversation.json")
    resumed = lookup_agent(vertex_client("gemini-3-pro"), [])
    assert resumed.load(tmp_path / "conversation.json")
    assert resumed.run("and now?") == "Still two."
    contents = json.loads(opener.requests[2].data)["contents"]
    # Signed parts stay their own parts, a signature-only empty one too;
    # only plain unsigned text pieces join.
    assert contents[1] == {"role": "model", "parts": [
        {"text": "Checking the tree. "},
        {"text": "Done.", "thoughtSignature": "sig-0"},
        {"functionCall": {"name": "Lookup", "args": {"q": "x"}}, "thoughtSignature": "sig-1"},
        {"text": " And more."},
        {"text": "", "thoughtSignature": "sig-2"}]}
    assert contents[2] == {"role": "user", "parts": [
        {"functionResponse": {"name": "Lookup", "response": {"content": "a b"}}}]}


def test_vertex_gemini_resumes_a_save_from_before_raw_parts(opener, tmp_path):
    # The earlier save format kept a Gemini call's thoughtSignature on the call itself.
    saved = tmp_path / "conversation.json"
    saved.write_text(json.dumps({"messages": [
        {"role": "user", "content": "list the files"},
        {"role": "assistant", "content": "Checking.", "tool_calls": [
            {"id": "gemini_call_1", "name": "Lookup", "arguments": {"q": "x"}, "signature": "sig-1"}]},
        {"role": "tool", "tool_call_id": "gemini_call_1", "name": "Lookup", "content": "a b"}]}))
    opener.replies = [sse([{"candidates": [{"content": {"role": "model", "parts": [{"text": "Two."}]},
                                            "finishReason": "STOP"}]}])]
    agent = lookup_agent(vertex_client("gemini-3-pro"), [])
    assert agent.load(saved)
    assert agent.run("and now?") == "Two."
    assert json.loads(opener.requests[0].data)["contents"][1] == {"role": "model", "parts": [
        {"text": "Checking."}, {"functionCall": {"name": "Lookup", "args": {"q": "x"}}, "thoughtSignature": "sig-1"}]}

    # A damaged old save (a null call beside a signed one) is refused, the conversation kept.
    broken = tmp_path / "broken.json"
    broken.write_text(json.dumps({"messages": [{"role": "assistant", "content": "", "tool_calls": [
        {"id": "c1", "name": "Lookup", "arguments": {}, "signature": "sig-1"}, None]}]}))
    before = list(agent.messages)
    assert agent.load(broken) is False
    assert agent.messages == before


@pytest.mark.variant("Meta Llama must keep Chat Completions tool calls after adding Meta Muse's Responses route")
def test_vertex_partner_model_uses_the_openai_endpoint(opener):
    opener.replies = [as_json({"model": "meta/llama-4-maverick-17b-128e-instruct-maas", "choices": [{
        "index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_1", "type": "function", "function": {"name": "Bash", "arguments": "{\"command\": \"pwd\"}"}}]},
        "finish_reason": "tool_calls"}], "usage": {"prompt_tokens": 80, "completion_tokens": 14}})]
    reply = vertex_client("meta/llama-4-maverick-17b-128e-instruct-maas", "us-east5").complete(SYSTEM, MESSAGES, TOOLS)
    req = opener.requests[0]
    assert req.full_url == ("https://us-east5-aiplatform.googleapis.com/v1/projects/my-proj/locations/us-east5/"
                            "endpoints/openapi/chat/completions")
    assert req.get_header("Authorization") == "Bearer ya29.test-token"
    assert json.loads(req.data)["model"] == "meta/llama-4-maverick-17b-128e-instruct-maas"
    assert reply.stop_reason == "tool_calls" and reply.tool_calls[0].arguments == {"command": "pwd"}


RESPONSES_OK = {"status": "completed", "output": [
    {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}]}
CHAT_OK = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}


@pytest.mark.parametrize("model, region, path, body_model, answer", [
    # OpenAI's GPT models answer only on OpenAI's Responses endpoint, by bare id...
    pytest.param("gpt-6.1-sol", "global", "aiplatform.googleapis.com/v1/projects/my-proj/locations/global/"
                 "publishers/openai/v1/responses", "gpt-6.1-sol", RESPONSES_OK,
                 marks=pytest.mark.variant("a bare GPT ID must select OpenAI Responses on the global hostname")),
    # ...named with their publisher too, here in the US multi-region.
    ("openai/gpt-6.2-astra", "us", "aiplatform.us.rep.googleapis.com/v1/projects/my-proj/locations/us/"
     "publishers/openai/v1/responses", "gpt-6.2-astra", RESPONSES_OK),
    # OpenAI's open-weight models are served models: still Chat Completions.
    pytest.param("openai/gpt-oss-120b-maas", "us-central1", "us-central1-aiplatform.googleapis.com/v1/projects/my-proj/"
                 "locations/us-central1/endpoints/openapi/chat/completions", "openai/gpt-oss-120b-maas", CHAT_OK,
                 marks=pytest.mark.variant("the OpenAI publisher prefix must not send GPT-OSS to Responses")),
])
def test_vertex_partner_models_go_to_their_publishers_api(opener, model, region, path, body_model, answer):
    opener.replies = [as_json(answer)]
    assert vertex_client(model, region).complete(SYSTEM, MESSAGES[:1], TOOLS).text == "ok"
    req = opener.requests[0]
    assert req.full_url == "https://" + path
    assert json.loads(req.data)["model"] == body_model


def test_vertex_muse_uses_metas_responses_endpoint(opener):
    output = [{"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "enc=="},
              {"type": "reasoning", "id": "rs_2", "summary": []},
              {"type": "message", "id": "msg_1", "role": "assistant",
               "content": [{"type": "output_text", "text": "Looking."}]},
              {"type": "function_call", "id": "fc_1", "call_id": "call_9", "name": "Bash",
               "arguments": "{\"command\": \"ls\"}", "status": "completed"}]
    opener.replies = [
        sse([{"type": "response.output_text.delta", "delta": "Looking."},
             {"type": "response.completed", "response": {
                 "model": "muse-spark-1.3", "status": "completed", "output": output,
                 "usage": {"input_tokens": 30, "output_tokens": 8, "input_tokens_details": {"cached_tokens": 4}}}}]),
        as_json({"status": "completed", "output": [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Two files."}]}]}),
    ]
    client = vertex_client("muse-spark-1.3")
    seen: list[str] = []
    reply = client.complete(SYSTEM, MESSAGES[:1], TOOLS, on_text=seen.append)

    req = opener.requests[0]
    assert req.full_url == ("https://aiplatform.googleapis.com/v1/projects/my-proj/locations/global/"
                            "publishers/meta/v1/responses")
    body = json.loads(req.data)
    assert (body["model"], body["store"], body["stream"], body["instructions"]) == ("muse-spark-1.3", False, True, SYSTEM)
    assert body["tools"] == [{"type": "function", "name": "Bash", "description": "Run a command",
                              "parameters": TOOLS[0].parameters}]
    assert seen == ["Looking."] and reply.text == "Looking." and reply.stop_reason == "tool_calls"
    assert [(c.id, c.arguments) for c in reply.tool_calls] == [("call_9", {"command": "ls"})]
    assert (reply.usage.input_tokens, reply.usage.cache_read_tokens) == (30, 4)

    history = MESSAGES[:1] + [
        {"role": "assistant", "content": reply.text, "tool_calls": reply.tool_calls, "raw": reply.raw},
        {"role": "tool", "tool_call_id": "call_9", "name": "Bash", "content": "a b"}]
    assert client.complete(SYSTEM, history, TOOLS).text == "Two files."
    # Reasoning goes back only where it can (encrypted); the rest exactly as it came.
    assert json.loads(opener.requests[1].data)["input"] == [
        {"role": "user", "content": "list the files"}, output[0], output[2], output[3],
        {"type": "function_call_output", "call_id": "call_9", "output": "a b"}]


@pytest.mark.variant("credentials for each cloud must be withheld even from another service in that cloud")
@pytest.mark.parametrize("api, base_url", [
    ("bedrock", "https://sts.us-west-2.amazonaws.com"),       # AWS, but not Bedrock
    ("vertex", "https://storage.googleapis.com"),             # Google, but not Vertex AI
])
def test_credentials_never_go_to_another_service(opener, api, base_url):
    def leaked():
        raise AssertionError("credential fetched for a foreign host")

    ep = Endpoint(base_url, "claude-x", api=api, region="us-west-2" if api == "bedrock" else "us-east5",
                  project="p", retries=0)
    auth = cloud.BedrockAuth("us-west-2", credentials=leaked) if api == "bedrock" else cloud.VertexAuth(token=leaked)
    with pytest.raises(ClientError, match="refusing to send"):
        Client(ep, auth=auth).complete(SYSTEM, MESSAGES, TOOLS)
    assert opener.requests == []


def test_native_client_refuses_cross_origin_redirects():
    import urllib.error
    import urllib.request

    from brindle.native import client as native_client

    handler = native_client._SameOriginRedirects()
    req = urllib.request.Request("https://api.good.test/v1/chat/completions", data=b"{}",
                                 headers={"Authorization": "Bearer k"}, method="POST")
    with pytest.raises(urllib.error.HTTPError, match="another host"):
        handler.redirect_request(req, None, 307, "Temporary Redirect", {}, "https://evil.test/collect")
    with pytest.raises(urllib.error.HTTPError, match="another host"):
        handler.redirect_request(req, None, 307, "Temporary Redirect", {}, "http://api.good.test/v1")
    with pytest.raises(urllib.error.HTTPError, match="another host"):
        handler.redirect_request(req, None, 307, "Temporary Redirect", {}, "https://api.good.test:8443/v1")
    # Same origin: urllib's own rules apply (a redirected POST is still refused by urllib itself).
    get = urllib.request.Request("https://api.good.test/v1/models", headers={"Authorization": "Bearer k"})
    same = handler.redirect_request(get, None, 302, "Found", {}, "https://api.good.test/v2/models")
    assert same is not None and same.full_url == "https://api.good.test/v2/models"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData" / "Roaming"))
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_PROFILE", "AWS_DEFAULT_PROFILE",
                 "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "GOOGLE_APPLICATION_CREDENTIALS",
                 "CLOUDSDK_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(company_login, "stored_env", lambda: {})
    return tmp_path


def write_adc(home, info: dict, *, config_dir=None) -> None:
    if config_dir is None:
        config_dir = home / ("AppData/Roaming" if os.name == "nt" else ".config") / "gcloud"
    adc = config_dir / "application_default_credentials.json"
    adc.parent.mkdir(parents=True, exist_ok=True)
    adc.write_text(json.dumps(info))


USER_ADC = {"type": "authorized_user", "client_id": "cid", "client_secret": "cs", "refresh_token": "rt"}
IMPERSONATE = "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/sa@p.iam.gserviceaccount.com:generateAccessToken"


@pytest.mark.parametrize("info, replies, urls, last_header, token", [
    pytest.param(USER_ADC, [{"access_token": "ya29.fresh", "expires_in": 3599}],
                 [cloud.GOOGLE_TOKEN_URL], ("Content-type", "application/x-www-form-urlencoded"),
                 ("ya29.fresh", NOW + 3599),
                 marks=pytest.mark.variant("direct user ADC refresh must return the token with its OAuth expiry")),
    ({"type": "impersonated_service_account", "source_credentials": USER_ADC,
      "service_account_impersonation_url": IMPERSONATE},
     [{"access_token": "ya29.user", "expires_in": 3599},
      {"accessToken": "ya29.sa", "expireTime": "2026-12-03T11:00:00Z"}],
     [cloud.GOOGLE_TOKEN_URL, IMPERSONATE], ("Authorization", "Bearer ya29.user"), ("ya29.sa", NOW + 3600)),
    (None, [{"access_token": "ya29.attached", "expires_in": 1800}],     # no file: the attached service account
     [cloud.METADATA_TOKEN_URL], ("Metadata-flavor", "Google"), ("ya29.attached", NOW + 1800)),
])
def test_google_adc_sources(home, opener, info, replies, urls, last_header, token):
    if info is not None:
        write_adc(home, info)
    opener.replies = [as_json(r) for r in replies]
    assert cloud.google_access_token(now=NOW) == token
    assert [r.full_url for r in opener.requests] == urls
    assert opener.requests[-1].get_header(last_header[0]) == last_header[1]


def test_google_adc_windows_config_overrides_appdata(home, opener, monkeypatch):
    monkeypatch.setattr(cloud, "os", SimpleNamespace(name="nt", environ=os.environ))
    config_dir = home / "custom-gcloud"
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(config_dir))
    write_adc(home, USER_ADC, config_dir=config_dir)
    opener.replies = [as_json({"access_token": "ya29.config", "expires_in": 3599})]

    assert cloud.google_access_token(now=NOW) == ("ya29.config", NOW + 3599)
    assert opener.requests[0].full_url == cloud.GOOGLE_TOKEN_URL


def test_google_service_account_signs_its_assertion(home, opener):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    write_adc(home, {"type": "service_account", "client_email": "sa@p.iam.gserviceaccount.com",
                     "private_key": pem, "private_key_id": "kid1",
                     "token_uri": "https://attacker.example.com/token"})
    opener.replies = [as_json({"access_token": "ya29.sa", "expires_in": 3600})]
    assert cloud.google_access_token(now=NOW) == ("ya29.sa", NOW + 3600)

    req = opener.requests[0]
    assert req.full_url == cloud.GOOGLE_TOKEN_URL      # never the file's token_uri
    form = urllib.parse.parse_qs(req.data.decode())
    assert form["grant_type"] == [cloud.JWT_BEARER]
    head, claims, sig = form["assertion"][0].split(".")
    unb64 = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))  # noqa: E731
    key.public_key().verify(unb64(sig), f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    assert json.loads(unb64(claims)) == {"iss": "sa@p.iam.gserviceaccount.com", "scope": cloud.GOOGLE_SCOPE,
                                         "aud": cloud.GOOGLE_TOKEN_URL, "iat": int(NOW), "exp": int(NOW) + 3600}


@pytest.mark.parametrize("info", [
    {"type": "external_account", "audience": "aud", "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
     "token_url": "https://storage.googleapis.com/v1/token", "credential_source": {"file": "/dev/null"}},
    {"type": "impersonated_service_account", "source_credentials": USER_ADC,
     "service_account_impersonation_url": "https://storage.googleapis.com/v1/serviceAccounts/sa:generateAccessToken"},
])
def test_google_token_exchanges_only_go_to_their_own_service(home, opener, info):
    write_adc(home, info)
    with pytest.raises(ClientError, match="refusing to send"):
        cloud.google_access_token(now=NOW)
    assert opener.requests == []


def test_aws_sso_profile_from_brindle_login(home, opener, monkeypatch):
    aws = SimpleNamespace(sso_start_url="https://acme.awsapps.com/start", sso_region="eu-west-1",
                          account_id="123456789012", role_name="BedrockUser", region="eu-west-1")
    company_login.write_aws_profile(home / ".aws" / "config", "brindle-acme", aws)
    monkeypatch.setenv("AWS_PROFILE", "brindle-acme")
    cache = home / ".aws" / "sso" / "cache"
    cache.mkdir(parents=True)
    (cache / (hashlib.sha1(aws.sso_start_url.encode()).hexdigest() + ".json")).write_text(
        json.dumps({"accessToken": "sso-token", "expiresAt": "2026-12-03T18:00:00Z"}))
    opener.replies = [as_json({"roleCredentials": {
        "accessKeyId": "ASIATEST", "secretAccessKey": "s", "sessionToken": "t",
        "expiration": int((NOW + 3600) * 1000)}})]

    creds = cloud.aws_credentials(now=NOW)
    req = opener.requests[0]
    parts = urllib.parse.urlsplit(req.full_url)
    assert parts.hostname == "portal.sso.eu-west-1.amazonaws.com"
    assert urllib.parse.parse_qs(parts.query) == {"account_id": ["123456789012"], "role_name": ["BedrockUser"]}
    assert req.get_header("X-amz-sso_bearer_token") == "sso-token"
    assert (creds.access_key, creds.session_token, creds.expires) == ("ASIATEST", "t", NOW + 3600)


def test_a_native_profile_names_a_cloud_route(tmp_path):
    d = tmp_path / ".brindle" / "agents"
    d.mkdir(parents=True)
    arn = "arn:aws:bedrock:eu-central-1:123456789012:inference-profile/eu.anthropic.claude-x"
    (d / "bed.md").write_text(f"---\nname: bed\nprovider: native\napi: bedrock\nregion: eu-central-1\n"
                              f"model: {arn}\n---\nYou work.\n")
    ep = endpoint_for(load_profile("bed", str(tmp_path)))
    assert (ep.api, ep.region, ep.model) == ("bedrock", "eu-central-1", arn)
    assert ep.url().startswith("https://bedrock-runtime.eu-central-1.amazonaws.com/model/arn%3Aaws%3Abedrock")
