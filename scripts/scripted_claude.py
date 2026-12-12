#!/usr/bin/env python3
"""A scripted stand-in for Claude Code: brindle launches it as the real CLI, and only the model is faked.

brindle starts it in a tmux pane with the argv it gives Claude Code (``ClaudeCode.command``): the hooks it
installs come in ``--settings``, the first prompt last. It draws Claude Code's input box (``❯`` and
``? for shortcuts``, what brindle waits for after a launch), then replays a script, a JSON file of
tests/fixtures/scripted_claude/, running each hook brindle installed as Claude Code would: the command,
with the event's JSON on stdin, its answer read from stdout. So a Bash call runs PreToolUse and then
PermissionRequest, whose hook registers a real hold with the daemon (brindle.daemon.holds) and waits for
the person's answer in the app; the asyncRewake waiters (brindle.wake) run in the background, and the
teammate note one hands over is printed as Claude Code shows it, one delivered line.

A script is ``{"steps": [...]}``, each step one of:

    {"say": "Warming the cache."}                     a line of the model's reply
    {"tool": "Bash", "input": {"command": "..."}}     a tool call: PreToolUse, PermissionRequest (unless
                                                      PreToolUse decided), the tool run, PostToolUse
    {"await": "mail"}                                 end the turn (Stop) and wait for a delivered note,
                                                      which starts the next turn
    {"await": "input"}                                end the turn and wait for a line typed into the pane
                                                      (UserPromptSubmit), which starts the next

After the last step the turn ends and it waits at its prompt for good. A Bash call that no hook decides
asks in the pane, Claude Code's own prompt, and takes a typed "1" (yes) or anything else (no). Claude
Code's own --allowedTools are not modelled: every Bash call asks. Of the CLI's other commands it answers
``--version``, and ``auth status`` as signed in, which brindle asks before a launch; any other does nothing.

A journey turns it on (scripts/team_chat_browser_journey.py) by naming a script for its spec in
app/e2e/real/journeys.json:

    "scripted_claude": {"app/e2e/real/permission-card.real.ts": "permission"}

Its run's owner daemon then listens on its socket too (the hook routes are there), in the run's folder,
with BRINDLE_CLAUDE_BIN set to a launcher of this program and that script; the spec starts a session
with ``POST {E2E_DRIVER}/claude-session`` (``{"prompt": ...}``), which answers ``{"agent": <id>}``.

    python scripts/scripted_claude.py --script tests/fixtures/scripted_claude/permission.json <claude argv>
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import uuid

# Claude Code's flags that take a value (``ClaudeCode.command``): anything else not a flag is the prompt.
VALUED = {"--settings", "--mcp-config", "--allowedTools", "--disallowedTools", "--setting-sources", "--effort",
          "--add-dir", "--append-system-prompt", "--append-system-prompt-file", "--model", "--permission-mode",
          "--session-id", "--resume", "--tools", "--script"}
HOOK_SECONDS = 600          # Claude Code's own default for a hook that names none
PRINTING = threading.Lock()


def show(text: str) -> None:
    with PRINTING:
        print(text, flush=True)


def parse(argv: list[str]) -> tuple[dict, str | None]:
    """The values of Claude Code's flags this needs, and the first prompt (or None)."""
    flags, prompt, i = {}, None, 0
    while i < len(argv):
        arg = argv[i]
        if arg in VALUED and i + 1 < len(argv):
            flags[arg] = argv[i + 1]
            i += 2
            continue
        if not arg.startswith("-"):
            prompt = arg
        i += 1
    return flags, prompt


class Claude:
    def __init__(self, flags: dict) -> None:
        self.hooks = (json.loads(flags.get("--settings") or "{}").get("hooks") or {})
        self.session = flags.get("--session-id") or flags.get("--resume") or str(uuid.uuid4())
        self.resumed = "--resume" in flags
        self.mode = flags.get("--permission-mode") or "default"
        self.mail: queue.Queue[str] = queue.Queue()

    def payload(self, event: str, **more) -> dict:
        return {"session_id": self.session, "transcript_path": "", "cwd": os.getcwd(), "hook_event_name": event,
                "permission_mode": self.mode, **more}

    def hook(self, event: str, tool: str | None = None, **more) -> list[dict]:
        """Run ``event``'s hooks: each command's JSON answer. An asyncRewake one starts in the background."""
        answers = []
        for group in self.hooks.get(event) or []:
            if tool and group.get("matcher") and not re.fullmatch(group["matcher"], tool):
                continue
            for h in group.get("hooks") or []:
                stdin = json.dumps(self.payload(event, **more))
                if h.get("asyncRewake"):
                    threading.Thread(target=self.wait_mail, args=(h["command"], stdin), daemon=True).start()
                    continue
                try:
                    done = subprocess.run(["/bin/sh", "-c", h["command"]], input=stdin, capture_output=True,
                                          text=True, timeout=h.get("timeout") or HOOK_SECONDS)
                except subprocess.TimeoutExpired:
                    continue
                try:
                    answers.append(json.loads(done.stdout))
                except ValueError:
                    pass
        return answers

    def wait_mail(self, command: str, stdin: str) -> None:
        """An asyncRewake hook: exit code 2 wakes the model with its stderr, which the pane shows."""
        proc = subprocess.Popen(["/bin/sh", "-c", command], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        _, err = proc.communicate(stdin)
        if proc.returncode == 2 and err.strip():
            show(f"⎿ {err.strip()}")
            self.mail.put(err.strip())

    def decided(self, answers: list[dict], key: str) -> str | None:
        """The first answer's decision: PreToolUse's permissionDecision, PermissionRequest's behavior."""
        for a in answers:
            out = a.get("hookSpecificOutput") or {}
            got = out.get("permissionDecision") if key == "pre" else (out.get("decision") or {}).get("behavior")
            if got in ("allow", "deny"):
                return got
        return None

    def tool(self, name: str, tool_input: dict) -> None:
        show(f"⏺ {name}({tool_input.get('command') or json.dumps(tool_input)})")
        answer = self.decided(self.hook("PreToolUse", name, tool_name=name, tool_input=tool_input), "pre")
        if answer is None:
            answer = self.decided(self.hook("PermissionRequest", name, tool_name=name, tool_input=tool_input,
                                            permission_suggestions=[]), "request")
        if answer is None:
            show(" Do you want to proceed?\n ❯ 1. Yes\n   2. No")
            answer = "allow" if sys.stdin.readline().strip() == "1" else "deny"
        if answer == "deny":
            show("  ⎿ Denied")
            return
        ran = subprocess.run(["/bin/sh", "-c", tool_input.get("command") or "true"], capture_output=True, text=True)
        output = (ran.stdout + ran.stderr).strip()
        show(f"  ⎿ {output or '(no output)'}")
        self.hook("PostToolUse", name, tool_name=name, tool_input=tool_input,
                  tool_response={"stdout": ran.stdout, "stderr": ran.stderr, "interrupted": False})

    def prompt(self, text: str) -> None:
        show(f"> {text}")
        self.hook("UserPromptSubmit", prompt=text)

    def stop(self) -> None:
        """The turn ends: Stop's hooks, its waiter among them, and the input box again."""
        self.hook("Stop", stop_hook_active=False)
        show("❯ \n? for shortcuts")

    def run(self, steps: list[dict], first: str | None) -> None:
        show("✻ Claude Code (scripted)\n❯ \n? for shortcuts")
        self.hook("SessionStart", source="resume" if self.resumed else "startup")
        self.prompt(first if first is not None else sys.stdin.readline().strip())
        for step in steps:
            if "say" in step:
                show(f"⏺ {step['say']}")
            elif "tool" in step:
                self.tool(step["tool"], step.get("input") or {})
            elif step.get("await") == "mail":
                self.stop()
                self.mail.get()
            elif step.get("await") == "input":
                self.stop()
                self.prompt(sys.stdin.readline().strip())
        self.stop()
        for line in sys.stdin:      # at its prompt for good: what is typed is shown, and goes nowhere
            show(f"> {line.strip()}")


def main(argv: list[str]) -> int:
    flags, first = parse(argv)
    if "--version" in argv:
        print("2.1.300 (Claude Code, scripted)")
        return 0
    command = argv[2:] if argv[:1] == ["--script"] else argv     # the launcher's own flag comes first
    if command and not command[0].startswith("-"):
        # A subcommand, not a session (brindle's launch starts with a flag): `auth status` is signed in,
        # as brindle's probes ask (providers.signed_out, company_identity); any other does nothing.
        if command[:2] == ["auth", "status"]:
            print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}))
        return 0
    with open(flags["--script"]) as f:
        steps = json.load(f)["steps"]
    subprocess.run(["stty", "-echo"], check=False, stderr=subprocess.DEVNULL)    # a paste isn't a draft
    Claude(flags).run(steps, first)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
