"""Kiro CLI V3 with a private, worktree-scoped custom agent.

Choose auth "login" and trust_worktree true in coding-tools.json. Kiro handles
personal and organization sign-in. Stored logins take precedence over API
keys, so we cannot enforce key selection. Kiro may use individual subscribers'
content for service improvement (https://kiro.dev/docs/getting-started/authentication/).

--trust-workspace also loads the repository's committed .kiro configuration.
Only Brindle MCP calls are preapproved here. Kiro documents the startup
guarantee of --require-mcp-startup for non-interactive runs only. Its
interactive behavior is undocumented.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from brindle import git

from ._shared import check_local_files, hook_command, read_object, write_settings
from .provider import ComplianceError, Terms, ToolSpec

if TYPE_CHECKING:
    from brindle.db import DB
    from brindle.providers import LaunchContext

HOOKS = {"SessionStart": "session-start", "UserPromptSubmit": "prompt-submit",
         "PermissionRequest": "notification", "PostToolUse": "tool-done", "Stop": "stop"}


def _environment(auth: str | None, env: dict[str, str], deny: tuple[str, ...]
                 ) -> tuple[dict[str, str], tuple[str, ...], frozenset[str]]:
    # A profile's api_key_env otherwise exempts this key from pane scrubbing.
    return ({k: v for k, v in env.items() if k.upper() != "KIRO_API_KEY"},
            (*deny, "KIRO_API_KEY"), frozenset())


def _profile_path(root: Path, name: str) -> Path:
    folder = root / ".kiro" / "agents"
    path = folder / f"{name}.json"
    if (folder.resolve() != folder or folder.is_symlink() or folder.parent.is_symlink()
            or path.is_symlink() or path.with_suffix(".md").exists()):
        raise ComplianceError("Kiro requires a dedicated worktree-local agent profile")
    check_local_files(root, path)
    return path


def _hook(trigger: str, agent: str) -> dict:
    command = hook_command("kiro", trigger, agent)
    return {"name": f"brindle-{trigger}", "trigger": trigger,
            "action": {"type": "command", "command": command}}


def _profile(agent: str, prompt: str) -> dict:
    from brindle.providers import mcp_server_spec

    profile = {"prompt": prompt, "tools": ["@builtin", "@brindle"], "includeMcpJson": False,
               "permissions": {"rules": [{"capability": "mcp", "match": ["brindle/*"], "effect": "allow"}]},
               "mcpServers": {"brindle": mcp_server_spec(agent)},
               "hooks": [_hook(trigger, agent) for trigger in HOOKS]}
    # A changed profile gets its own file until the worktree is removed.
    digest = hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()[:20]
    profile["name"] = f"brindle-{digest}"
    return profile


def hook_main(db: DB, agent: str | None, event: str, text: str) -> dict | None:
    from brindle import agents

    row = db.get_agent(agent) if agent else None
    if row is None or row.provider != "kiro":
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    session = payload.get("session_id")
    if session and row.session_ref and session != row.session_ref and event != "kiro-SessionStart":
        return None
    translated = HOOKS.get(event.removeprefix("kiro-"))
    if translated is None:
        return None
    if translated == "notification":
        payload["message"] = "Tool permission requested"
    # https://kiro.dev/docs/hooks/types.md lines 80-116 (Agent Stop, CLI):
    # exit 0 with decision "block" starts another turn with the supplied reason.
    # Kiro omits stop_hook_active, so remember the follow-up to cap repeats.
    if translated in ("session-start", "prompt-submit") and row.stop_blocked:
        db.update_agent(agent, stop_blocked=0)
    if translated == "stop":
        payload["stop_hook_active"] = bool(row.stop_blocked or payload.get("stop_hook_active"))
    result = agents.handle_hook(db, agent, translated, payload)
    if translated == "stop":
        db.update_agent(agent, stop_blocked=int(bool(result and result.get("decision") == "block")))
    return result


def _prepare(ctx: LaunchContext, method: str) -> tuple[dict[str, str], list[str]]:
    from brindle.providers import DELIVERY_NOTE

    if ctx.coding_mode == "headless" or ctx.profile.headless:
        raise ComplianceError("Kiro needs a terminal for Brindle's multi-turn sessions")
    if (ctx.coding_env or {}).get("KIRO_API_KEY"):
        raise ComplianceError("Kiro requires native sign-in without an API key")
    prompt = "\n\n".join(filter(None, [DELIVERY_NOTE, ctx.profile.prompt]))
    profile = _profile(ctx.agent_id, prompt)
    name = profile["name"]
    try:
        root = Path(ctx.cwd).resolve()
        with git.checkout_lock(root):
            path = _profile_path(root, name)
            if path.exists() and read_object(path) != profile:
                raise ComplianceError("Kiro agent profile already exists with different settings")
            git.exclude_name(root, ".kiro/agents/brindle-*.json")
            path.parent.mkdir(parents=True, exist_ok=True)
            write_settings(path, profile)
    except (OSError, RuntimeError):
        raise ComplianceError("Could not prepare Kiro worktree settings") from None
    args = ["chat", "--v3", "--trust-workspace", "--require-mcp-startup", "--agent", name]
    if ctx.profile.model:
        args.append(f"--model={ctx.profile.model}")
    if ctx.initial_prompt:
        args.extend(["--", ctx.initial_prompt])
    return {}, args


SPEC = ToolSpec(
    name="kiro",
    binary="kiro-cli",
    title="Kiro CLI",
    standard_paths=("~/.local/bin/kiro-cli", "/opt/homebrew/bin/kiro-cli", "/usr/local/bin/kiro-cli"),
    install=("powershell -Command \"irm 'https://cli.kiro.dev/install.ps1' | iex\"" if sys.platform == "win32"
             else "curl -fsSL https://cli.kiro.dev/install | bash"),
    terms=Terms(verdict="limits", allowed_auth=frozenset({"login"}), attended_only=frozenset(),
                source_url="https://kiro.dev/faq/", checked=date(2026, 12, 29)),
    minimum_version=(3, 12, 0),  # SessionStart without a matcher runs only in the main session.
    prepare=_prepare,
    hook_main=hook_main,
    environment=_environment,
    worktree_consent="BRINDLE_KIRO_TRUST_WORKTREE",
    protected_profile_env=("KIRO_*", "HOME", "USERPROFILE"),
)
