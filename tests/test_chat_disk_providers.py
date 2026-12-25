import json
import re
import shutil
from pathlib import Path
from urllib.request import url2pathname

import pytest

from brindle import antigravity, chat_cache, config, opencode, providers, spawn, workspaces
from brindle.db import Agent
from brindle.profiles import load_profile


LONG_MESSAGES = [prefix + "x" * 300 for prefix in (
    "git commit -m ", "git commit -sm ", "git -c commit.gpgsign=false commit -m ",
    "python3 -c ",                  # one argument longer than a file name can be
)] + ["python3 -c " + "part/" * 900]      # and one longer than a whole path can be, in short parts
PADDED_ALIAS = "cat " + "./" * 2100 + "alias.txt"      # too long as written, and still the storage file


def launch(db, repo, provider, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    config.set_local(ws.repo_root, "permission_policy", "off")
    config.set_local(ws.repo_root, "agy_approvals", "prompt")
    db.add_agent(Agent("a1", ws.id, "supervisor", provider, None, "interactive", "processing", "@1", None, 1))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "a1")
    ctx = providers.LaunchContext("a1", load_profile("supervisor"), None, cwd=ws.path, mode="interactive")
    cached = chat_cache.files_dir("org", "conv") / "private.txt"
    cached.parent.mkdir(parents=True)
    cached.touch()
    (repo / "alias.txt").hardlink_to(cached)
    (repo / "message.txt").hardlink_to(cached)
    (repo / "sub").mkdir()
    return providers.PROVIDERS[provider].command(ctx)


def test_opencode_storage_hook(db, repo, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node executes the installed OpenCode plugin")
    monkeypatch.delenv("BRINDLE_OPENCODE_POLICY", raising=False)
    monkeypatch.delenv(opencode.UNASKED_ENV, raising=False)
    argv = launch(db, repo, "opencode", monkeypatch)
    settings = json.loads(argv[1].split("=", 1)[1])
    for arg in argv[1:]:
        if "=" not in arg:
            break
        monkeypatch.setenv(*arg.split("=", 1))
    plugin = Path(url2pathname(settings["plugin"][0].removeprefix("file://"))).read_text()
    source = plugin.replace('import { spawn } from "node:child_process"', 'const spawn = globalThis.fakeSpawn')
    calls = [
        ("read", {"filePath": "alias.txt"}),
        ("apply_patch", {"patchText": f"*** Begin Patch\n*** Add File: {config.db_path()}-journal\n+x\n*** End Patch"}),
        ("bash", {"command": f"cat {config.db_path().name}-wal", "workdir": str(config.db_path().parent)}),
        ("bash", {"command": "bash -c 'cat ../alias.txt'", "workdir": "sub"}),
        ("bash", {"command": "git commit -m update -- alias.txt"}),
        ("bash", {"command": "git commit -tmessage.txt"}),
        ("bash", {"command": PADDED_ALIAS}),
        *(("bash", {"command": command}) for command in LONG_MESSAGES),
        ("read", {"filePath": "ordinary.txt"}),
        ("bash", {"command": "git push --force origin main"}),
    ]
    # Run the installed plugin with the actual hook answers, replacing only the child process.
    answers = [opencode.hook_main(db, "a1", "opencode-pre-tool", json.dumps({"tool": tool, "args": args}))
               for tool, args in calls]
    program = """
import { EventEmitter } from "node:events"
let input = ""; for await (const chunk of process.stdin) input += chunk
const {source, calls, answers} = JSON.parse(input)
globalThis.fakeSpawn = () => {
  const p = new EventEmitter(); p.stdout = new EventEmitter()
  p.stdin = {end(body) {
    const {tool, args} = JSON.parse(body)
    const i = calls.findIndex(call => JSON.stringify(call) === JSON.stringify([tool, args]))
    p.stdout.emit("data", answers[i] || ""); p.emit("close", 0)
  }}
  return p
}
const {Brindle} = await import("data:text/javascript;base64," + Buffer.from(source).toString("base64"))
const hooks = await Brindle({})
const results = await Promise.allSettled(calls.map(([tool, args]) => hooks["tool.execute.before"]({tool}, {args})))
console.log(JSON.stringify(results.map(r => r.status === "rejected")))
"""
    result = spawn.read([node, "--input-type=module", "-e", program],
                        input=json.dumps(dict(source=source, calls=calls, answers=answers)))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [True] * 7 + [False] * (len(LONG_MESSAGES) + 2)
    db.add_agent(Agent("worker", db.get_agent("a1").workspace_id, "developer", "opencode",
                       "a1", "assign", "processing", "@2", None, 2))
    ask = {"permission": "bash", "metadata": {"command": "cat alias.txt"}}
    answer = opencode.hook_main(db, "worker", "opencode-permission-ask", json.dumps(ask))
    assert json.loads(answer)["decision"] == "deny"


def test_prompting_agy_storage_hook(db, repo, monkeypatch):
    monkeypatch.setattr(antigravity, "tool_names", lambda: ["report_result"])
    argv = launch(db, repo, "antigravity", monkeypatch)
    assert antigravity.SKIP_FLAG not in argv
    hooks = json.loads((repo / ".agents" / "hooks.json").read_text())["brindle"]

    def decision(name, **args):
        route = next(h for h in hooks["PreToolUse"] if re.fullmatch(h["matcher"], name))
        assert antigravity.EVENTS["PreToolUse"] in route["hooks"][0]["command"]
        body = json.dumps({"workspacePaths": [str(repo)], "toolCall": {"name": name, "args": args}})
        return json.loads(antigravity.pre_tool_main(body, db_factory=lambda: db))["decision"]

    assert decision("view_file", AbsolutePath=str(repo / "alias.txt")) == "deny"
    assert decision("write_to_file", TargetFile=str(config.db_path()) + "-wal") == "deny"
    assert decision("run_command", CommandLine="cat alias.txt") == "deny"
    commands = ["bash -c 'cat alias.txt'", "git commit -F alias.txt", "git -C sub commit -sF../alias.txt",
                "git commit -stmessage.txt", PADDED_ALIAS]
    assert [decision("run_command", CommandLine=c) for c in commands] == ["deny"] * len(commands)
    script = f"open('{config.db_path()}').read()"
    assert decision("run_command", CommandLine=f'python -c "{script}"') == "deny"
    # With the policy off every other call is agy's own business, as with no hook ("ask" would prompt).
    others = [*LONG_MESSAGES, "git push --force origin main", "npm test"]
    assert [decision("run_command", CommandLine=c) for c in others] == ["allow"] * len(others)
    assert decision("view_file", AbsolutePath=str(repo / "ordinary.txt")) == "allow"

    # So too for the person's own agy in this checkout, which still can't reach chat storage...
    monkeypatch.delenv("BRINDLE_AGENT_ID")
    monkeypatch.setattr(antigravity, "agent_from_parent", lambda: None)
    assert decision("run_command", CommandLine="npm test") == "allow"
    assert decision("run_command", CommandLine="cat alias.txt") == "deny"
    # ...until there is none: without Team chat nothing is denied.
    (chat_cache.files_dir("org", "conv") / "private.txt").unlink()
    assert decision("run_command", CommandLine=f"cat {config.db_path()}") == "allow"
    monkeypatch.setenv("BRINDLE_AGENT_ID", "a1")
    assert decision("write_to_file", TargetFile=str(config.db_path()) + "-wal") == "allow"
    # The next launch then puts no hook on agy's tool calls at all.
    antigravity.install(str(repo))
    assert "PreToolUse" not in json.loads((repo / ".agents" / "hooks.json").read_text())["brindle"]
