"""The native agent loop against a fake chat endpoint: both wire formats,
the core tools, permissions, queued messages, context folding, retries."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from portable import hold, py
from brindle.native import (Client, ClientError, Endpoint, LoopConfig, NativeAgent, Permissions,
                          Toolbox, core_tools)
from brindle.native.permissions import bash_matches, split_commands, uncovered_part


# -- a scripted endpoint ---------------------------------------------------------

class FakeEndpoint:
    """Serves scripted replies in order, recording every request body. A
    reply is a dict (sent as JSON with 200), an int status (an error), or a
    callable given the request that returns one of those."""

    def __init__(self):
        self.replies: list = []
        self.models: list[str] = ["tiny", "qwen3-coder:30b"]
        self.requests: list[dict] = []
        self.paths: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.requests.append(json.loads(self.rfile.read(n)))
                outer.paths.append(self.path)
                outer.headers = {k.lower(): v for k, v in self.headers.items()}
                reply = outer.replies.pop(0) if outer.replies else 500
                if callable(reply):
                    reply = reply(outer.requests[-1])
                if isinstance(reply, int):
                    self.send_response(reply)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": {"message": f"scripted {reply}"}}).encode())
                    return
                body = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                outer.paths.append(self.path)
                body = json.dumps({"data": [{"id": m} for m in outer.models]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # A short poll: close() (shutdown) waits up to one poll interval, 0.5s by default.
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr("brindle.native.runner.ollama_kind", lambda endpoint, *a: False)
    ep = FakeEndpoint()
    yield ep
    ep.close()


def openai_reply(text="", calls=(), finish=None, usage=(10, 5)):
    msg = {"role": "assistant", "content": text or None}
    if calls:
        msg["tool_calls"] = [{"id": cid, "type": "function",
                              "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}
                             for cid, name, args in calls]
    return {"model": "fake-1", "choices": [{"message": msg, "finish_reason": finish or ("tool_calls" if calls else "stop")}],
            "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1]}}


def anthropic_reply(text="", calls=(), stop=None, usage=(10, 5)):
    content = []
    if text:
        content.append({"type": "text", "text": text})
    for cid, name, args in calls:
        content.append({"type": "tool_use", "id": cid, "name": name, "input": args})
    return {"type": "message", "model": "fake-a", "content": content,
            "stop_reason": stop or ("tool_use" if calls else "end_turn"),
            "usage": {"input_tokens": usage[0], "output_tokens": usage[1]}}


def client(fake: FakeEndpoint, api="openai", **kw) -> Client:
    ep = Endpoint(fake.base_url + ("/v1" if api == "openai" else ""), "fake-model", api=api,
                  api_key="secret", retries=kw.pop("retries", 2), **kw)
    return Client(ep, sleep=lambda s: None)


def agent(fake: FakeEndpoint, tmp_path: Path, api="openai", mode="acceptEdits", allowed=None, **kw) -> NativeAgent:
    box = Toolbox().add(*core_tools(str(tmp_path), bash_timeout=5))
    return NativeAgent(client(fake, api), box, Permissions(mode, allowed or ["Bash(echo:*)", "Bash(git:*)"]),
                       "You are a test worker.", **kw)


# -- wire formats ------------------------------------------------------------------


def test_anthropic_round_trip_with_tool_results_merged(fake, tmp_path):
    (tmp_path / "a.txt").write_text("a\n")
    (tmp_path / "b.txt").write_text("b\n")
    fake.replies = [anthropic_reply("Reading both.", calls=[("t1", "Read", {"path": "a.txt"}),
                                                            ("t2", "Read", {"path": "b.txt"})]),
                    anthropic_reply("Done.")]
    a = agent(fake, tmp_path, api="anthropic")
    assert a.run("read both") == "Done."

    assert fake.paths == ["/v1/messages"] * 2
    assert fake.headers["x-api-key"] == "secret" and fake.headers["anthropic-version"] == "2023-06-01"
    first, second = fake.requests
    assert first["system"] == "You are a test worker."
    assert first["messages"] == [{"role": "user", "content": "read both"}]
    assert first["tools"][0]["name"] == "Read" and "input_schema" in first["tools"][0]
    assert "stream" not in first
    assistant = second["messages"][1]
    assert assistant["content"][0] == {"type": "text", "text": "Reading both."}
    assert assistant["content"][1]["type"] == "tool_use" and assistant["content"][1]["input"] == {"path": "a.txt"}
    results = second["messages"][2]
    assert results["role"] == "user" and [b["tool_use_id"] for b in results["content"]] == ["t1", "t2"]
    assert all(b["type"] == "tool_result" for b in results["content"])
    assert a.model == "fake-a"


def test_bad_tool_arguments_go_back_to_the_model_as_an_error(fake, tmp_path):
    fake.replies = [openai_reply(calls=[("c1", "Read", "{not json")]),
                    openai_reply(calls=[("c2", "Read", "[1, 2]")]),
                    openai_reply("gave up")]
    a = agent(fake, tmp_path)
    assert a.run("go") == "gave up"
    r1 = fake.requests[1]["messages"][-1]
    assert r1["role"] == "tool" and "not valid JSON" in r1["content"]
    r2 = fake.requests[2]["messages"][-1]
    assert "must be a JSON object" in r2["content"]
    # Both were recorded as errors in the conversation itself.
    assert [m["is_error"] for m in a.messages if m["role"] == "tool"] == [True, True]






def test_unknown_tool_is_an_error_not_a_crash(fake, tmp_path):
    fake.replies = [openai_reply(calls=[("c1", "Teleport", {})]), openai_reply("ok")]
    a = agent(fake, tmp_path)
    assert a.run("go") == "ok"
    assert "unknown tool 'Teleport'" in fake.requests[1]["messages"][-1]["content"]


@pytest.mark.variant("connection refusal must be converted to ClientError rather than leaking a transport exception")
def test_unreachable_endpoint_raises_client_error():
    ep = Endpoint("http://127.0.0.1:1", "m", retries=0, timeout=1)
    with pytest.raises(ClientError) as e:
        Client(ep, sleep=lambda s: None).complete(None, [{"role": "user", "content": "hi"}], [])
    assert "couldn't reach" in str(e.value)


def test_reply_cut_off_at_max_tokens_is_continued(fake, tmp_path):
    fake.replies = [openai_reply("first half", finish="length"), openai_reply("second half")]
    a = agent(fake, tmp_path)
    assert a.run("write a lot") == "second half"
    nudge = fake.requests[1]["messages"][-1]
    assert nudge["role"] == "user" and "cut off" in nudge["content"]


# -- the loop -----------------------------------------------------------------------


def test_ask_verdict_uses_the_ask_callback_and_reports_waiting(fake, tmp_path):
    fake.replies = [openai_reply(calls=[("c1", "Bash", {"command": "echo x > made"})]), openai_reply("ok")]
    seen, asked = [], []

    def ask(tool, args):
        asked.append((tool, args["command"]))
        return True

    a = agent(fake, tmp_path, mode="default", on_status=seen.append, ask=ask)
    a.run("go")
    assert asked == [("Bash", "echo x > made")]
    assert (tmp_path / "made").exists()
    assert seen == ["processing", "waiting", "processing", "idle"]


def test_ask_without_a_callback_is_a_refusal(fake, tmp_path):
    fake.replies = [openai_reply(calls=[("c1", "Write", {"path": "x", "content": "1"})]), openai_reply("ok")]
    a = agent(fake, tmp_path, mode="default")
    a.run("go")
    assert "not permitted" in fake.requests[1]["messages"][-1]["content"]
    assert not (tmp_path / "x").exists()


def test_max_steps_ends_a_runaway_loop(fake, tmp_path):
    fake.replies = [openai_reply(calls=[("c", "Bash", {"command": "echo x"})])] * 5
    a = agent(fake, tmp_path, config=LoopConfig(max_steps=3))
    a.run("loop forever")
    assert a.steps == 3 and len(fake.requests) == 3


@pytest.mark.variant("interrupting a tool batch must settle every pending call before the next turn")
def test_stop_mid_call_ends_the_turn_stopped_and_answers_every_call(tmp_path, monkeypatch):
    from brindle.native import events
    from brindle.native.loop import STOPPED
    from test_native_cloud import FakeOpener, as_json

    opener = FakeOpener(
        as_json(openai_reply(calls=[("c1", "Bash", {"command": "echo one"}), ("c2", "Bash", {"command": "echo two"})])),
        as_json(openai_reply("ok")),
    )
    monkeypatch.setattr("brindle.native.client._opener", opener)
    transcript = tmp_path / "t.jsonl"
    c = Client(Endpoint("https://model.example/v1", "fake-model"))
    box = Toolbox().add(*core_tools(str(tmp_path)))
    a = NativeAgent(c, box, Permissions("acceptEdits", ["Bash(echo:*)"]), "sys", transcript=transcript)

    def stopped(name, args):    # the runner's Stop arrives while the first call runs
        raise KeyboardInterrupt

    monkeypatch.setattr(a.toolbox, "call", stopped)
    with pytest.raises(KeyboardInterrupt):
        a.run("go")
    written = events.read(transcript)["events"]
    assert [(e["type"], e.get("reason") or e.get("kind")) for e in written[-2:]] == [("note", "stopped"), ("turn_end", "stopped")]
    # The next turn's request answers both calls, so the endpoint takes it.
    assert a.run("go on") == "ok"
    messages = json.loads(opener.requests[1].data)["messages"]
    answered = [(m["tool_call_id"], m["content"]) for m in messages if m["role"] == "tool"]
    assert answered == [("c1", STOPPED), ("c2", STOPPED)]


@pytest.mark.variant("after a refusal, usage must follow the fallback route and omit its credential")
def test_usage_events_name_the_endpoint_a_refusal_moved_the_request_to(tmp_path, monkeypatch):
    from brindle.native import events
    from test_native_cloud import FakeOpener, as_json

    opener = FakeOpener(as_json(openai_reply(finish="content_filter")), as_json(openai_reply("ok")))
    monkeypatch.setattr("brindle.native.client._opener", opener)
    c = Client(Endpoint("https://primary.example/v1", "fake-model"))
    # A custom endpoint whose path carries an opaque credential: only its origin is kept.
    origin = "https://fallback.example"
    c.fallback = lambda: Endpoint(origin + "/opaque-credential-7f3a/v1", "qwen3-coder:30b", api="openai")
    transcript = tmp_path / "t.jsonl"
    a = NativeAgent(c, Toolbox(), Permissions("acceptEdits", []), "sys", transcript=transcript)
    assert a.run("go") == "ok"
    went = [e["route"]["origin"] for e in events.read(transcript)["events"] if e["type"] == "usage"]
    assert went == [origin]
    assert "opaque-credential-7f3a" not in transcript.read_text()


@pytest.mark.parametrize("at, first", [
    # Just after "processing" is published: no turn was opened, so none is closed.
    pytest.param("status", [], marks=pytest.mark.variant("Stop after publishing processing must not close an unopened turn")),
    # Just after turn_start is written, before run() knows it: that turn is closed, stopped.
    pytest.param("turn_start", [("turn_start", "go"), ("turn_end", "stopped")],
                 marks=pytest.mark.variant("Stop before the in-memory update must close the start already on disk")),
    # Part way through writing turn_start: the fragment never counts, and never swallows the next record.
    pytest.param("partial", [], marks=pytest.mark.variant("an interrupted JSON fragment must not obscure the next turn")),
    # The whole record but its newline: still not written, so the same.
    pytest.param("unterminated", [],
                 marks=pytest.mark.variant("complete JSON without the final newline is still an uncommitted start")),
])
def test_stop_as_the_turn_opens_leaves_the_agent_idle_and_no_turn_half_written(tmp_path, monkeypatch, at, first):
    from brindle.native import events
    from test_native_cloud import FakeOpener, as_json

    opener = FakeOpener(as_json(openai_reply("ok")))
    monkeypatch.setattr("brindle.native.client._opener", opener)
    seen = []

    def on_status(status):
        seen.append(status)
        if at == "status" and seen == ["processing"]:
            raise KeyboardInterrupt

    transcript = tmp_path / "t.jsonl"
    c = Client(Endpoint("https://model.example/v1", "fake-model"))
    a = NativeAgent(c, Toolbox(), Permissions("acceptEdits", []), "sys", transcript=transcript, on_status=on_status)
    record = a.events.record

    def stop_once_started(type_, **fields):
        if at in ("partial", "unterminated") and type_ == "turn_start" and fields.get("content") == "go":
            a.events.seq += 1               # as the real write does, before its bytes go out
            whole = json.dumps({"v": 1, "type": "turn_start", "seq": a.events.seq, "ts": 1.0, "content": "go"})
            with transcript.open("a", encoding="utf-8") as f:
                f.write(whole if at == "unterminated" else whole[:30])
            raise KeyboardInterrupt
        entry = record(type_, **fields)
        if at == "turn_start" and type_ == "turn_start" and fields.get("content") == "go":
            raise KeyboardInterrupt
        return entry

    a.events.record = stop_once_started
    with pytest.raises(KeyboardInterrupt):
        a.run("go")
    assert seen == ["processing", "idle"]
    assert a.run("go on") == "ok"
    written = [(e["type"], e.get("content") or e.get("reason")) for e in events.read(transcript)["events"]
               if e["type"] in ("turn_start", "turn_end")]
    assert written == [*first, ("turn_start", "go on"), ("turn_end", "done")]
    # Only a prompt the log took stays in the conversation.
    messages = json.loads(opener.requests[0].data)["messages"]
    assert [m["content"] for m in messages if m["role"] == "user"] == [
        *(["go"] if first else []), "go on"]


# -- context ------------------------------------------------------------------------


# -- tools ----------------------------------------------------------------------------

@pytest.fixture
def box(tmp_path):
    return Toolbox().add(*core_tools(str(tmp_path), bash_timeout=2))


def test_read_pages_and_reports_missing_files(box, tmp_path):
    (tmp_path / "f.txt").write_text("\n".join(f"line {i}" for i in range(1, 11)))
    r = box.call("Read", {"path": "f.txt", "offset": 3, "limit": 2})
    assert r.content.splitlines() == ["     3\tline 3", "     4\tline 4", "[6 more lines; read with offset=5]"]
    assert box.call("Read", {"path": "nope"}).is_error
    assert box.call("Read", {"path": "f.txt", "offset": 99}).is_error
    (tmp_path / "bin").write_bytes(b"\xff\xfe\x00")
    assert "isn't a text file" in box.call("Read", {"path": "bin"}).content


def test_write_creates_parents_and_edit_replaces_exactly_once(box, tmp_path):
    r = box.call("Write", {"path": "pkg/mod.py", "content": "a = 1\nb = 2\na = 1\n"})
    assert not r.is_error and (tmp_path / "pkg/mod.py").read_text().startswith("a = 1")
    r = box.call("Edit", {"path": "pkg/mod.py", "old_string": "a = 1", "new_string": "a = 9"})
    assert r.is_error and "appears 2 times" in r.content
    r = box.call("Edit", {"path": "pkg/mod.py", "old_string": "a = 1", "new_string": "a = 9", "replace_all": True})
    assert not r.is_error and (tmp_path / "pkg/mod.py").read_text() == "a = 9\nb = 2\na = 9\n"
    r = box.call("Edit", {"path": "pkg/mod.py", "old_string": "    b = 2", "new_string": "b = 3"})
    assert r.is_error and "Closest line: 'b = 2'" in r.content
    r = box.call("Edit", {"path": "pkg/mod.py", "old_string": "b = 2", "new_string": "b = 3"})
    assert not r.is_error and "b = 3" in (tmp_path / "pkg/mod.py").read_text()
    assert "line 2" in r.content    # where it applied: the app numbers the diff from it
    assert box.call("Edit", {"path": "pkg/mod.py", "old_string": "", "new_string": "x"}).is_error


def test_write_refuses_to_replace_a_file_the_model_has_not_read(box, tmp_path):
    """A model that has lost the thread "creates" README.md over the real one
    (seen on qwen3-coder: 661 lines replaced by a 3-line stub). An existing
    file is only replaced whole once the model has looked at it, by Read or
    by an Edit of it; a file it wrote itself counts as seen too."""
    (tmp_path / "README.md").write_text("# real\n" * 100)
    r = box.call("Write", {"path": "README.md", "content": "# stub\n"})
    assert r.is_error and "haven't read it" in r.content
    assert (tmp_path / "README.md").read_text() == "# real\n" * 100
    box.call("Read", {"path": "README.md", "limit": 1})
    r = box.call("Write", {"path": "README.md", "content": "# rewritten\n"})
    assert not r.is_error and (tmp_path / "README.md").read_text() == "# rewritten\n"
    # Edit reads the file to match, so it counts as having seen it.
    (tmp_path / "other.txt").write_text("x = 1\n")
    box.call("Edit", {"path": "other.txt", "old_string": "x = 1", "new_string": "x = 2"})
    assert not box.call("Write", {"path": "other.txt", "content": "x = 3\n"}).is_error
    # A file the model created itself can be rewritten freely.
    box.call("Write", {"path": "new.txt", "content": "a\n"})
    assert not box.call("Write", {"path": "new.txt", "content": "b\n"}).is_error


def test_file_tools_stay_inside_the_working_directory(box, tmp_path):
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("secret")
    for args in ({"path": "../outside.txt"}, {"path": str(outside)}):
        r = box.call("Read", args)
        assert r.is_error and "outside the working directory" in r.content
    r = box.call("Write", {"path": "../escaped.txt", "content": "x"})
    assert r.is_error and not (tmp_path.parent / "escaped.txt").exists()


def test_glob_and_grep(box, tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("def alpha():\n    return 1\n")
    (tmp_path / "src/b.py").write_text("def beta():\n    return alpha()\n")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/c.py").write_text("alpha")
    assert box.call("Glob", {"pattern": "**/*.py"}).content.splitlines() == ["src/a.py", "src/b.py"]
    r = box.call("Grep", {"pattern": r"alpha\(\)", "path": "src"})
    assert r.content.splitlines() == ["src/a.py:1:def alpha():", "src/b.py:2:return alpha()"]
    assert box.call("Grep", {"pattern": "ALPHA", "glob": "*.py", "ignore_case": True}).content.count("\n") == 1
    assert box.call("Grep", {"pattern": "zzz"}).content == "no matches"
    assert box.call("Grep", {"pattern": "("}).is_error


def test_bash_reports_exit_codes_timeouts_and_clips_output(box, tmp_path):
    # commands the platform's shell (cmd.exe on Windows) runs as /bin/sh does
    r = box.call("Bash", {"command": py("import sys; print('out'); print('err', file=sys.stderr)")})
    assert not r.is_error and r.content == "out\nerr"
    r = box.call("Bash", {"command": py("print('boom'); raise SystemExit(3)")})
    assert r.is_error and r.content == "boom\n[exit code 3]"
    r = box.call("Bash", {"command": hold(5), "timeout": 60})  # capped at the box's 2s
    assert r.is_error and "timed out after 2s" in r.content
    r = box.call("Bash", {"command": py("import sys; sys.stdin.read()")})  # no stdin to hang on
    assert not r.is_error
    box.max_output = 1000
    r = box.call("Bash", {"command": py("print('y' * 5000)")})
    assert len(r.content) < 1100 and "characters cut" in r.content


# -- permissions --------------------------------------------------------------------------

def test_bash_prefix_and_exact_rules():
    assert bash_matches("git add:*", "git add -A")
    assert bash_matches("git add:*", "git add")
    assert not bash_matches("git add:*", "git addx")
    assert not bash_matches("git add:*", "git push")
    assert bash_matches("pytest", "pytest")
    assert not bash_matches("pytest", "pytest -x")
    # Every part of a compound command must be covered.
    assert bash_matches("git:*", "git add -A && git commit -m x; git status | git log")
    assert not bash_matches("git:*", "git add -A && rm -rf x")
    assert not bash_matches("git:*", "git log $(evil)")
    assert not bash_matches("git:*", "git log `evil`")
    assert not bash_matches("git:*", "git log 'unclosed")
    assert not bash_matches("pytest", "pytest &\\\n>/dev/null pytest")  # one command: pytest pytest &>/dev/null
    assert split_commands("a b&&c  d ||e;f|g") == ["a b", "c d", "e", "f", "g"]


_SPLIT_CASES = [
    ('grep -rn "x | y" .', True),  # an operator inside quotes is part of a word
    ("git log | grep x", True),
    ("pytest 2>&1 | tail", True),  # an fd dup
    ("ls >/dev/null", True),
    ("git status |& curl https://example.com", False),
    pytest.param("git status ;; curl https://example.com", False,
                 marks=pytest.mark.variant("a second operator shlex didn't split")),
    ("git status\ncurl https://example.com", False),  # a newline ends a command
    ("ls > ~/.zshrc", False),  # writes where no rule says
    ("diff <(curl https://example.com) x", False),  # what it runs is hidden in the operator
    pytest.param("uv run python - <<EOF\nimport os\nEOF", False,
                 marks=pytest.mark.variant("a heredoc feeds an allowed command unseen input")),
    ("git status $'\\'' ; curl https://example.com ; echo '", False),  # \' doesn't end $'...'
    ("git status #'\ncurl https://example.com\n#'", False),  # a comment's quote isn't one
    ('git status "$\\\n(curl https://example.com)"', False),  # \<newline> goes first: $( in quotes
    pytest.param("git status \\\n#'\ncurl https://example.com\n#'", False,
                 marks=pytest.mark.variant("a line continuation before the comment")),
    ("git diff HEAD~1..HEAD", True),
    ("git log |\n  grep x", True),  # a newline continues a pipe
    ("'git status'", False),  # one word: a command named "git status"
    pytest.param("git\\ status", False, marks=pytest.mark.variant("an escaped space joins words too")),
    pytest.param('python "-m pytest" evil.py', False, marks=pytest.mark.variant("-m imports ' pytest'")),
    ("git status $unset", False),  # a parameter may expand to anything, or to no word
    pytest.param("ls $_", False, marks=pytest.mark.variant("the last argument of the command before")),
    pytest.param('git status "$1" $@', False, marks=pytest.mark.variant("positional parameters")),
    ("git status |", False),  # a list left open
    ("git status ; ; ls", False),  # an empty command
    ("git status ; < /etc/passwd", False),  # a command of only a redirection
]


def test_uncovered_part_splits_every_operator_and_fails_closed():
    specs = ["git status:*", "git log:*", "git diff:*", "grep:*", "pytest:*", "tail:*", "ls:*", "diff:*",
             "uv run:*", "python -m pytest:*"]
    for case in _SPLIT_CASES:
        command, covered = getattr(case, "values", case)
        assert (uncovered_part(specs, command) is None) == covered, command


_CD_CASES = [
    ("cd a/b && pytest", True),
    ("cd a && cd .. && pytest", True),
    ("ls x && cd a/b && pytest", False),  # what ran first may have swapped a/b for a symlink out
    ("cd sub && pytest", False),  # a symlink, even one inside, can be retargeted before the cd runs
    ("cd new && pytest", False),  # nor created as one
    ("cd out && pytest", False),  # a symlink out of the worktree
    ("cd sub/../.. && pytest", False),  # bash's cd -L: sub/.. is the worktree, not a/b
    pytest.param("cd sub && cd ../.. && pytest", False, marks=pytest.mark.variant("$PWD keeps the symlink")),
    ("cd ~- && pytest", False),  # $OLDPWD
    pytest.param("cd ~1 && pytest", False, marks=pytest.mark.variant("the directory stack")),
    ("cd out* && pytest", False),  # the glob finds the symlink
    ('cd "" sub && pytest', False),
    ('"cd sub" && pytest', False),  # a command named "cd sub"
    ("cd a/b & cd ../.. && pytest", False),  # the first cd runs in the background
    ("cd a/b ; cd ../.. && pytest", False),  # the first cd may not have run
    ("cd a || cd a/b && cd ../.. && pytest", False),
    pytest.param("cd a | cd a/b && cd ../.. && pytest", False,
                 marks=pytest.mark.variant("a cd in a pipe changes a subshell")),
]


def test_uncovered_part_follows_cd_as_bash_does(tmp_path):
    ws = tmp_path / "ws"
    (ws / "a" / "b" / "c").mkdir(parents=True)
    (ws / "sub").symlink_to(ws / "a" / "b" / "c")
    (ws / "out").symlink_to(tmp_path)
    for case in _CD_CASES:
        command, covered = getattr(case, "values", case)
        assert (uncovered_part(["pytest:*", "ls:*"], command, cd_root=str(ws)) is None) == covered, command


def test_each_part_of_a_compound_command_may_match_a_different_rule():
    p = Permissions("acceptEdits", ["Bash(git add:*)", "Bash(git commit:*)", "Bash(pytest:*)"])
    assert p.decide("Bash", {"command": "git add -A && git commit -m 'fix add'"}) == "allow"
    assert p.decide("Bash", {"command": "git add -A && git push"}) == "ask"
    assert p.reason("Bash", {"command": "git add -A && git push"}) == \
        "`git push` isn't covered by the allowed commands (each part of a compound command must be)"
    assert p.reason("Bash", {"command": "rm -rf x"}) == "it isn't covered by the allowed commands"
    assert "substitution" in p.reason("Bash", {"command": "git add $(ls)"})
    assert p.reason("Edit", {"path": "x"}) == ""


def test_tool_calls_written_as_text_are_recovered(fake, tmp_path):
    (tmp_path / "a.txt").write_text("x\n")
    fake.replies = [
        openai_reply('Let me look.<tool_call>\n{"name": "Read", "arguments": {"path": "a.txt"}}\n</tool_call>'),
        openai_reply("Now the second.<tool_call>\n{\"name\": \"Bash\", \"arg"),  # cut off mid-call
        openai_reply(calls=[("c3", "Bash", {"command": "echo ok"})]),
        openai_reply("done<tool_call>"),  # a bare tag: asked again, once more
        openai_reply("really done"),
    ]
    a = agent(fake, tmp_path)
    assert a.run("go") == "really done"
    msgs = fake.requests[1]["messages"]
    assert msgs[-2]["tool_calls"][0]["function"]["name"] == "Read" and msgs[-2]["content"] == "Let me look."
    assert "1\tx" in msgs[-1]["content"]
    nudge = fake.requests[2]["messages"][-1]
    assert nudge["role"] == "user" and "didn't come through" in nudge["content"]
    assert fake.requests[2]["messages"][-2]["content"] == "Now the second."
    assert "didn't come through" in fake.requests[4]["messages"][-1]["content"]


def test_modes_and_rules():
    p = Permissions("acceptEdits", ["Bash(uv run:*)", "Bash(pytest)"])
    assert p.decide("Read", {"path": "x"}) == "allow"
    assert p.decide("Edit", {"path": "x"}) == "allow"
    assert p.decide("Bash", {"command": "uv run pytest -q"}) == "allow"
    assert p.decide("Bash", {"command": "pytest"}) == "allow"
    assert p.decide("Bash", {"command": "pytest -x"}) == "ask"
    assert p.decide("mcp__brindle__report_result", {}) == "allow"

    assert Permissions("dontAsk", []).decide("Write", {"path": "x"}) == "deny"
    assert Permissions("dont-ask", []).decide("Bash", {"command": "ls"}) == "deny"
    assert Permissions("plan", []).decide("Edit", {"path": "x"}) == "deny"
    assert Permissions(None, []).decide("Edit", {"path": "x"}) == "ask"
    assert Permissions("auto", []).decide("Edit", {"path": "x"}) == "allow"
    assert Permissions("auto", []).decide("Bash", {"command": "ls"}) == "ask"
    assert Permissions("bypassPermissions", []).decide("Bash", {"command": "anything"}) == "allow"

    p = Permissions("dontAsk", ["Edit(src/*)", "Write", "Bash"])
    assert p.decide("Edit", {"path": "src/a.py"}) == "allow"
    assert p.decide("Edit", {"path": "tests/a.py"}) == "deny"
    assert p.decide("Write", {"path": "anywhere"}) == "allow"
    assert p.decide("Bash", {"command": "rm -rf x"}) == "allow"  # a bare Bash rule allows everything
