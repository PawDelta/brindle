"""Goose CLI with a worktree-local hook plugin and per-launch Brindle MCP.

Choose api_key, cloud or local and trust_worktree in coding-tools.json.
Set GOOSE_PROVIDER in the user's environment: anthropic or openai for API
keys, bedrock for AWS credentials, or ollama for local models. Configure the
model and credentials in Goose or its environment. Approve mode can require
the user to confirm MCP calls in the pane.

Goose 1.64.0 supports the provider, model and system flags, named stdio
extensions, and project plugins used here. Its SessionStart event supplies the
session ID, and Stop accepts a block decision. Approve mode disables subagents,
so GOOSE_SUBAGENT_PROVIDER does not select a backend in this mode.

The integration is tested with fakes. Goose can continue after an extension
startup failure or a failed Stop hook. Brindle leaves those turns unreported
unless it receives a report through MCP.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from brindle import git, secrets

from ._shared import check_local_files, hook_command, read_object, write_settings
from .provider import ComplianceError, Terms, ToolSpec

if TYPE_CHECKING:
    from brindle.db import DB
    from brindle.providers import LaunchContext

HOOKS = {"SessionStart": "session-start", "UserPromptSubmit": "prompt-submit", "Stop": "stop"}
HOOK_FILE = ".agents/plugins/brindle-goose/hooks/hooks.json"
HOOK_OWNER = "BRINDLE_GOOSE_HOOK_OWNER"
PROVIDERS = {"api_key": {"anthropic", "openai"}, "cloud": {"bedrock"}, "local": {"ollama"}}
API_KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
BEDROCK_ENV = frozenset(name for name in secrets.CLAUDE_CLOUD_CREDENTIALS if name.startswith("AWS_"))


def hook_main(db: DB, agent: str | None, event: str, text: str) -> dict | None:
    from brindle import agents

    if not agent or os.environ.get(HOOK_OWNER) != agent:
        return None
    trigger = event.removeprefix("goose-")
    translated = HOOKS.get(trigger)
    row = db.get_agent(agent)
    if not translated or row is None or row.provider != "goose":
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("event") != trigger:
        return None
    session = payload.get("session_id")
    if not isinstance(session, str) or not session.strip() or session == "-":
        return None
    if trigger != "SessionStart" and session != row.session_ref:
        return None
    if trigger in ("SessionStart", "UserPromptSubmit") and row.stop_blocked:
        db.update_agent(agent, stop_blocked=0)
    if trigger == "UserPromptSubmit":
        payload["prompt"] = payload.get("message", "")
    if trigger == "Stop":
        payload["stop_hook_active"] = bool(row.stop_blocked)
    result = agents.handle_hook(db, agent, translated, payload)
    if trigger == "Stop":
        blocked = bool(result and result.get("decision") == "block")
        db.update_agent(agent, stop_blocked=int(blocked))
        return result if blocked else {"decision": "allow"}
    return None


def _hook_settings(agent_id: str, launcher: str | None = None) -> dict:
    return {"hooks": {
        event: [{"hooks": [{"type": "command", "command": (
            hook_command("goose", event, agent_id) if launcher is None
            else f"{launcher} _hook goose-{event} --agent {agent_id}"
        )}]}]
        for event in HOOKS
    }}


def _owns_hook_settings(settings: dict) -> bool:
    try:
        command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
        launcher, marker, owner = command.rpartition(" _hook goose-Stop --agent ")
    except (AttributeError, IndexError, KeyError, TypeError):
        return False
    # Compare the entire file with the original launcher as opaque text. Only
    # the newly generated commands are written back to disk.
    return bool(marker and launcher and re.fullmatch(r"[\w-]+", owner)
                and settings == _hook_settings(owner, launcher))


def _prepare(ctx: LaunchContext, method: str) -> tuple[dict[str, str], list[str]]:
    from brindle.providers import DELIVERY_NOTE, mcp_server_spec

    if ctx.coding_mode == "headless" or ctx.profile.headless:
        raise ComplianceError("Goose needs a terminal for Brindle's multi-turn sessions")
    selected = (ctx.coding_env or {}).get("GOOSE_PROVIDER")
    if selected not in PROVIDERS[method]:
        raise ComplianceError("set GOOSE_PROVIDER to a supported provider for the selected Goose authentication")
    # Resumed sessions retain their previous permission mode and extensions.
    if ctx.resume:
        raise ComplianceError("Goose needs a fresh session to select Brindle's approval mode and MCP extension")
    server = mcp_server_spec(ctx.agent_id)
    if not server["command"] or "=" in server["command"]:
        raise ComplianceError("Goose cannot parse the Brindle MCP executable path")
    assignments = [f"{key}={value}" for key, value in server["env"].items()]
    extension = "brindle:" + shlex.join([*assignments, server["command"], *server["args"]])
    prompt = "\n\n".join(filter(None, [ctx.profile.prompt, DELIVERY_NOTE]))
    if ctx.initial_prompt:
        args = ["run", "--interactive", f"--text={ctx.initial_prompt}"]
    else:
        args = ["session"]
    args.extend([f"--provider={selected}", f"--system={prompt}", "--no-profile",
                 "--with-builtin=developer", "--with-extension", extension])
    if ctx.profile.model:
        args.append(f"--model={ctx.profile.model}")
    settings = _hook_settings(ctx.agent_id)
    try:
        root = Path(ctx.cwd).resolve()
        path = root / HOOK_FILE
        with git.checkout_lock(root):
            if path.is_symlink() or path.resolve() != path:
                raise ComplianceError("Goose requires a worktree-local Brindle hook plugin")
            check_local_files(root, path)
            if path.exists():
                existing = read_object(path)
                if existing != settings:
                    if not _owns_hook_settings(existing):
                        raise ComplianceError("Goose's Brindle hook plugin already has different settings")
                    write_settings(path, settings)
            else:
                git.exclude_name(root, HOOK_FILE)
                path.parent.mkdir(parents=True, exist_ok=True)
                write_settings(path, settings)
    except (OSError, RuntimeError):
        raise ComplianceError("Could not prepare the Goose worktree hook plugin") from None
    return {"GOOSE_MODE": "approve", HOOK_OWNER: ctx.agent_id}, args


def _environment(auth: str | None, env: dict[str, str], deny: tuple[str, ...]
                 ) -> tuple[dict[str, str], tuple[str, ...], frozenset[str]]:
    # The provider selector may arrive from tmux after this step. Launch checks
    # it against the chosen authentication using the effective pane environment.
    allowed = {"api_key": frozenset(API_KEYS), "cloud": BEDROCK_ENV}.get(auth, frozenset())
    blocked = frozenset(API_KEYS) - allowed
    return ({name: value for name, value in env.items() if name.upper() not in blocked},
            (*deny, *sorted(blocked)), allowed.difference(deny))


SPEC = ToolSpec(
    name="goose",
    binary="goose",
    title="Goose",
    install="curl -fsSL https://github.com/aaif-goose/goose/releases/download/stable/download_cli.sh | CONFIGURE=false bash",
    standard_paths=("~/.local/bin/goose", "/opt/homebrew/bin/goose", "/usr/local/bin/goose"),
    terms=Terms(verdict="yes", allowed_auth=frozenset(PROVIDERS), attended_only=frozenset(),
                source_url="https://github.com/aaif-goose/goose/blob/main/LICENSE", checked=date(2026, 12, 29)),
    auth_env=API_KEYS,
    minimum_version=(1, 64, 0),
    prepare=_prepare,
    hook_main=hook_main,
    environment=_environment,
    worktree_consent="BRINDLE_GOOSE_TRUST_WORKTREE",
    protected_profile_env=("GOOSE_*", "HOME", "USERPROFILE", "XDG_*", HOOK_OWNER),
)
