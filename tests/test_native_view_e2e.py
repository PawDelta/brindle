"""Follow a native turn from provider wire traffic through the daemon."""

from __future__ import annotations

import json
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import pytest
from starlette.testclient import TestClient

from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace
from brindle.native import Client, Endpoint, NativeAgent, Permissions, Toolbox, core_tools
from brindle.native import client as native_client
from brindle.native import cloud
from portable import py
from test_native_cloud import eventstream, frame, sse

TOKEN = "t" * 43
SECRET = "sk-ant-api03-" + "Ab1Cd2Ef3Gh4" * 3
MODEL_DEADLINE = 2
PROMPT = "Read app.py, try a failing check, then update the greeting."
FINAL = "The greeting has been updated."


def openai_stream(text, call):
    delta = {"content": text}
    if call:
        call_id, name, args = call
        delta["tool_calls"] = [{"index": 0, "id": call_id, "type": "function",
                                "function": {"name": name, "arguments": json.dumps(args)}}]
    return sse([{"choices": [{"delta": delta, "finish_reason": "tool_calls" if call else "stop"}],
                 "usage": {"prompt_tokens": 10, "completion_tokens": 5}}])


def anthropic_stream(text, call):
    chunks = [
        {"type": "message_start", "message": {"model": "claude-fixture", "usage": {"input_tokens": 10}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": text}},
    ]
    if call:
        call_id, name, args = call
        chunks.append({"type": "content_block_start", "index": 1,
                       "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": args}})
    chunks.append({"type": "message_delta", "delta": {"stop_reason": "tool_use" if call else "end_turn"},
                   "usage": {"output_tokens": 5}})
    return sse(chunks)


def converse_stream(text, call):
    frames = [frame("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": text}})]
    if call:
        call_id, name, args = call
        frames.extend([
            frame("contentBlockStart", {"contentBlockIndex": 1,
                                        "start": {"toolUse": {"toolUseId": call_id, "name": name}}}),
            frame("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"toolUse": {"input": json.dumps(args)}}}),
        ])
    return eventstream(*frames, frame("messageStop", {"stopReason": "tool_use" if call else "end_turn"}),
                       frame("metadata", {"usage": {"inputTokens": 10, "outputTokens": 5}}))


def gemini_stream(text, call):
    parts = [{"text": text}]
    if call:
        _, name, args = call
        parts.append({"functionCall": {"name": name, "args": args}})
    return sse([{"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": "STOP"}],
                 "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5}}])


@pytest.fixture(scope="module")
def model_server():
    script = deque()
    probes = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            # The local compatibility server answers the genuine Ollama probe.
            probes.append(self.path)
            self.send_error(404)

        def do_POST(self):
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            if not script:
                self.send_error(500, "Unexpected completion request")
                return
            path, header, expected, text, call, encode = script.popleft()
            if self.path != path or expected not in payload:
                self.send_error(400, "Unexpected model route or conversation state")
                return
            credential = self.headers.get(header, "").removeprefix("Bearer ")
            if credential != SECRET:
                self.send_error(401, "Missing fixture credential")
                return
            body, content_type = encode(text.replace("{key}", credential), call)
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", script, probes
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.variant("Each provider has an independent request route, credentials, or reply decoder")
@pytest.mark.parametrize("api,base,model,path,header,encode", [
    pytest.param("openai", "https://openai.example/v1", "fixture", "/v1/chat/completions",
                 "Authorization", openai_stream, id="openai-compatible"),
    pytest.param("anthropic", "https://anthropic.example", "claude-fixture", "/v1/messages",
                 "x-api-key", anthropic_stream, id="anthropic"),
    pytest.param("bedrock", "", "anthropic.claude-fixture", "/model/anthropic.claude-fixture/converse-stream",
                 "x-amz-security-token", converse_stream, id="bedrock-converse"),
    pytest.param("vertex", "", "gemini-fixture",
                 "/v1/projects/fixture-project/locations/global/publishers/google/models/"
                 "gemini-fixture:streamGenerateContent?alt=sse", "Authorization", gemini_stream, id="vertex-gemini"),
    pytest.param("azure", "https://fixture.openai.azure.com/openai/deployments/fixture?api-version=2024-06-01",
                 "fixture", "/openai/deployments/fixture/chat/completions?api-version=2024-06-01",
                 "api-key", openai_stream, id="azure-openai"),
    pytest.param("openai", None, "local-fixture", "/v1/chat/completions",
                 "Authorization", openai_stream, id="local-openai-compatible"),
])
def test_native_turn_follows_through_daemon(model_server, repo, db, tmp_path, monkeypatch,
                                            api, base, model, path, header, encode):
    origin, script, probes = model_server
    # Redirect only the transport. Endpoint selection and cloud signing still use the provider URL.
    opener = build_opener(ProxyHandler({}))

    class LoopbackModel:
        def open(self, request, **kwargs):
            url = urlsplit(request.full_url)
            target = origin + url._replace(scheme="", netloc="").geturl()
            return opener.open(Request(target, data=request.data, headers=dict(request.header_items()),
                                       method=request.get_method()), **kwargs)

    monkeypatch.setattr(native_client, "_opener", LoopbackModel)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    region = "us-west-2" if api == "bedrock" else "global"
    auth = None
    if api == "bedrock":
        auth = cloud.BedrockAuth(region, credentials=lambda: cloud.AwsCredentials("AKIDFIXTURE", SECRET, SECRET),
                                 clock=lambda: 1796292000)
    elif api == "vertex":
        auth = cloud.VertexAuth(token=lambda: (SECRET, None))
    endpoint = Endpoint(origin + "/v1" if base is None else base, model, api=api, api_key=SECRET,
                        region=region, project="fixture-project", retries=0, timeout=MODEL_DEADLINE)

    script.clear()
    probes.clear()
    failing_check = py("print('check failed'); raise SystemExit(7)")
    for expected, text, call in [
        (PROMPT, "Reading the greeting. ", ("read", "Read", {"path": "app.py"})),
        ("print('hi')", "Trying the check. ", ("bash", "Bash", {"command": failing_check})),
        ("[exit code 7]", "The check failed. API_KEY={key}\n", ("edit", "Edit", {
            "path": "app.py", "old_string": "print('hi')", "new_string": "print('hello')"})),
        # Permission and backoff steps belong here, before the final reply.
        ("edited app.py", FINAL + "\n", None),
    ]:
        script.append((path, header, expected.encode(), text, call, encode))

    transcript = tmp_path / "native.jsonl"
    db.add_workspace(Workspace("ws", str(repo), "ws", "worktree", "main", "main", str(repo), None, "ws", 1))
    db.add_agent(Agent("n1", "ws", "dev", "native", None, "handoff", "idle", "", None, 1.0,
                       transcript_path=str(transcript)))

    def follow(socket):
        socket.send_text(TOKEN)
        while True:
            message = socket.receive_json()
            if message["type"] == "agent_events":
                return message
            # The route sends its initial liveness frame after offering the transcript backlog.
            assert message["type"] != "liveness", "Follow route skipped the available transcript"

    with TestClient(build_app(TOKEN)) as daemon:
        live = []

        def on_text(_delta):
            # The loop has written this delta and hasn't recorded its assistant event yet.
            with daemon.websocket_connect("/v1/events?agent=n1") as socket:
                live.append(follow(socket))

        agent = NativeAgent(Client(endpoint, auth=auth), Toolbox().add(*core_tools(str(repo))),
                            Permissions("bypassPermissions", []), "You are a test worker.",
                            transcript=transcript, on_text=on_text)
        assert agent.run(PROMPT).strip() == FINAL
        assert not script
        assert probes == (["/api/version"] if base is None else [])

        with daemon.websocket_connect("/v1/events?agent=n1") as socket:
            replay = follow(socket)
        diff = daemon.get("/v1/workspaces/ws/diff", headers={"Authorization": f"Bearer {TOKEN}"})
        assert diff.status_code == 200

    assert [{delta["after"] for delta in stream["deltas"]} for stream in live] == [{1}, {5}, {9}, {13}]
    streamed_check = "".join(delta["text"] for delta in live[2]["deltas"])
    assert "The check failed." in streamed_check
    assert "[redacted]" in streamed_check
    assert SECRET not in json.dumps([*live, replay])
    assert replay["deltas"] == []
    events = replay["events"]
    tool_step = ["assistant", "usage", "tool_call", "tool_result"]
    assert [event["type"] for event in events] == ["turn_start", *tool_step * 3, "assistant", "usage", "turn_end"]
    assert events[0]["content"] == PROMPT
    assert events[-3]["content"].strip() == FINAL
    assert events[-2]["total"] == {"input_tokens": 40, "output_tokens": 20, "cache_read_tokens": 0}
    assert (events[-1]["reason"], events[-1]["steps"]) == ("done", 4)
    calls = [event for event in events if event["type"] == "tool_call"]
    results = [event for event in events if event["type"] == "tool_result"]
    assert [event["name"] for event in calls] == ["Read", "Bash", "Edit"]
    assert [event["tool_call_id"] for event in results] == [event["id"] for event in calls]
    assert [event["is_error"] for event in results] == [False, True, False]
    assert "print('hi')" in results[0]["content"]
    assert "check failed" in results[1]["content"]
    assert "[redacted]" in events[9]["content"]
    assert (repo / "app.py").read_text() == "print('hello')\n"
    patch = diff.json()["diff"].splitlines()
    assert {"--- a/app.py", "+++ b/app.py", "-print('hi')", "+print('hello')"}.issubset(patch)
