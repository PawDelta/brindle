"""On the Windows VM: run the signed-in Claude Code as a brindle agent, without a pane.

Usage (from the repo root there): python scripts\\winvm_claude_launch.py [-- <prompt>]

It builds the argv brindle launches a worker with (ClaudeCode.command), adds -p and the
event stream, and runs it as a pane would (pane_run), in a throwaway repo and brindle home.
Prints the command line's length, each hook Claude Code ran with its exit status, each tool
call with its result, and brindle's own permission decisions. It uses the account's quota
for a few short turns. What it leaves out is psmux and the interactive screen.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROMPT = ("Run each of these with your PowerShell tool (your Bash tool if you have no PowerShell tool), one call "
          "each, exactly as written, and never try another way when one is denied: "
          "1) Get-Content README.md  2) Get-Content (Join-Path . README.md)  3) git status. "
          "Then say for each whether it ran or was denied.")


def show(line: str) -> None:
    try:
        event = json.loads(line)
    except ValueError:
        print("?", line[:400])
        return
    kind, sub = event.get("type"), event.get("subtype")
    if kind == "system" and str(sub).startswith("hook"):
        print("HOOK", sub, event.get("hook_name"), "exit", event.get("exit_code"), str(event.get("stderr") or "")[:400])
    elif kind == "system" and sub == "init":
        print("INIT", event.get("claude_code_version"), event.get("model"), event.get("permissionMode"),
              [t for t in event.get("tools", []) if t in ("Bash", "PowerShell")], event.get("mcp_servers"))
    elif kind in ("assistant", "user"):
        content = event.get("message", {}).get("content")
        for part in content if isinstance(content, list) else []:
            if part.get("type") in ("text", "tool_use", "tool_result"):
                print(part["type"].upper(), json.dumps({k: v for k, v in part.items() if k not in ("type", "id")})[:500])
    elif kind == "result":
        print("RESULT", sub, event.get("is_error"), str(event.get("result"))[:800])


def main() -> int:
    prompt = " ".join(sys.argv[2:]) if sys.argv[1:2] == ["--"] else PROMPT
    base = Path(tempfile.mkdtemp(prefix="brindle-launch-"))
    repo = base / "repo"
    (repo / ".brindle").mkdir(parents=True)
    os.environ["BRINDLE_HOME"] = str(base / "home")
    os.environ["BRINDLE_NO_ACTIVE_PING"] = "1"
    os.environ.pop("BRINDLE_AGENT_ID", None)
    try:
        (repo / "README.md").write_text("the readme\n", encoding="utf-8")
        (repo / ".brindle" / "config.json").write_text(
            json.dumps({"permission_policy": "on", "check_concurrency": 2}), encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(repo)], check=True)

        from brindle import permissions, providers
        from brindle.db import DB, Agent, Workspace
        from brindle.profiles import load_profile

        permissions.apply_preset("standard")
        db = DB()
        db.add_workspace(Workspace("w-1", str(repo), "main", "main", "main", None, str(repo), None, "brindle-x",
                                   time.time()))
        db.add_agent(Agent("w1", "w-1", "developer", "claude", None, "assign", "starting", "", None, time.time()))
        profile = load_profile("developer", str(repo))
        profile.model = "haiku"
        argv = providers.ClaudeCode().command(providers.LaunchContext("w1", profile, prompt, cwd=str(repo),
                                                                      mode="assign"))
        print("command line:", len(subprocess.list2cmdline(argv)), "of 32767 characters;", argv[0])
        print("status line:", json.loads(argv[argv.index("--settings") + 1]).get("statusLine"))
        argv[1:1] = ["-p", "--output-format", "stream-json", "--verbose", "--include-hook-events"]
        pane = [*providers.brindle_invocation(), "_run-agent", "-", "--", *argv]
        done = subprocess.run(pane, cwd=repo, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                              errors="replace")
        for line in done.stdout.splitlines():
            show(line)
        print("exit", done.returncode, done.stderr[-1500:])
        print("agent status:", db.get_agent("w1").status, "session:", db.get_agent("w1").session_ref)
        for row in db.conn.execute("SELECT kind, summary, outcome, reason FROM permission_asks"):
            print("DECISION", tuple(row))
        for row in db.conn.execute("SELECT kind, cause, outcome, count FROM permission_decision_counts"):
            print("POLICY", tuple(row))
        db.conn.close()     # Windows deletes no open file
        config = Path.home() / ".claude.json"
        projects = json.loads(config.read_text(encoding="utf-8")).get("projects") or {} if config.exists() else {}
        print("project key:", [k for k in projects if base.name in k])
        return done.returncode
    finally:
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
