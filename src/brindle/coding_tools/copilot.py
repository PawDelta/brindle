"""GitHub Copilot CLI for individual plans. Managed license terms remain unverified."""

from __future__ import annotations

import json
import os
import sys
from contextlib import suppress
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from brindle import private_file
from brindle.config import brindle_home

from ._shared import check_local_files, hook_command, read_object, write_settings
from .provider import ComplianceError, Terms, ToolSpec

if TYPE_CHECKING:
    from brindle.db import DB
    from brindle.providers import LaunchContext


TOKEN = "COPILOT_GITHUB_TOKEN"
PLUGIN = ".brindle-copilot"
INSTRUCTIONS_DIRS = "COPILOT_CUSTOM_INSTRUCTIONS_DIRS"
MASKS = {
    "GH_TOKEN": "", "GITHUB_TOKEN": "", "COPILOT_ALLOW_ALL": "false",
    "COPILOT_ASSISTED_APPROVAL": "false", "COPILOT_PLAN_THEN_AUTOPILOT": "false",
    "COPILOT_GH_HOST": "github.com",
}
HOOKS = {"sessionStart": "session-start", "userPromptSubmitted": "prompt-submit",
         "postToolUse": "tool-done", "notification": "notification", "agentStop": "stop"}


def instructions_file(agent_id: str) -> Path:
    """In brindle's own folder: Copilot separates the folders it is given with commas,
    which a worktree's path may hold."""
    return brindle_home().resolve() / "copilot-instructions" / agent_id / "AGENTS.md"


def forget_instructions(agent_id: str) -> None:
    path = instructions_file(agent_id)
    with suppress(OSError):
        path.unlink(missing_ok=True)
        path.parent.rmdir()


def launch_environment(auth: str | None, env: dict[str, str], deny: tuple[str, ...]
                       ) -> tuple[dict[str, str], tuple[str, ...], frozenset[str]]:
    blocked = (*deny, *MASKS)
    if auth != "individual_pat":
        blocked = (*blocked, TOKEN)
    return ({k: v for k, v in env.items() if k not in blocked}, blocked,
            frozenset({TOKEN}).difference(blocked))


def hook_main(db: DB, agent: str | None, event: str, text: str) -> dict | None:
    from brindle import agents
    from brindle.providers import DELIVERY_NOTE

    translated = HOOKS.get(event.removeprefix("copilot-"))
    if not agent or not translated or not (row := db.get_agent(agent)) or row.provider != "copilot":
        return
    try:
        payload = json.loads(text)
    except ValueError:
        return
    if not isinstance(payload, dict) or payload.get("agentId") or payload.get("agent_id"):
        return
    if translated == "notification":
        if payload.get("notification_type") != "permission_prompt":
            return
        payload["message"] = "Tool permission requested"
    if translated == "stop" and not isinstance(payload.get("stop_hook_active"), bool):
        return
    payload["session_id"] = payload.get("sessionId")
    payload["tool_name"] = payload.get("toolName")
    result = agents.handle_hook(db, agent, translated, payload)
    if translated == "session-start" and (workspace := db.get_workspace(row.workspace_id)):
        # 1.0.66 and later reportedly don't load the folder below at startup (github/copilot-cli#3987).
        try:
            instructions = instructions_file(agent).read_text(encoding="utf-8")
        except FileNotFoundError:      # launched by an older brindle, which kept only the profile's here
            old = read_object(Path(workspace.path) / PLUGIN / "instructions.json").get("prompt")
            instructions = "\n\n".join(filter(None, [old, DELIVERY_NOTE]))
        return {"additionalContext": instructions}
    if translated == "stop" and result and result.get("decision") == "block":
        return {"decision": "block", "reason": result["reason"]}
    return None


def _check_policy(root: Path, ctx: LaunchContext) -> None:
    env = ctx.coding_env or {}
    home = Path(env.get("USERPROFILE" if sys.platform == "win32" else "HOME") or Path.home())
    config = root / (env.get("COPILOT_HOME") or home / ".copilot")
    # providers.json can contain keys and takes precedence over environment auth.
    # Check only for its presence. Never open it or the login store (config.json).
    try:
        (config / "providers.json").lstat()
    except FileNotFoundError:
        pass
    else:
        raise ComplianceError("Copilot BYOK providers are incompatible with individual PAT authentication")
    if any(k.upper().startswith("COPILOT_PROVIDER") and v for k, v in env.items()):
        raise ComplianceError("Copilot BYOK environment conflicts with individual PAT authentication")
    if env.get("GH_HOST") not in (None, "", "github.com"):
        raise ComplianceError("Copilot requires an individual GitHub.com account")
    managed = {"darwin": Path("/Library/Application Support/GitHubCopilot"),
               "win32": Path(env.get("ProgramFiles") or r"C:\Program Files") / "GitHubCopilot"}
    policy = managed.get(sys.platform, Path("/etc/github-copilot")) / "managed-settings.json"
    if read_object(policy):
        raise ComplianceError("Managed Copilot policy cannot be verified for individual use")
    paths = [config / "settings.json"]
    for folder in (root / ".github/copilot", root / ".claude"):
        paths.extend([folder / "settings.json", folder / "settings.local.json"])
    for path in paths:
        settings = read_object(path)
        if (settings.get("disableAllHooks", False) is not False
                or settings.get("enabledPlugins", {}).get("brindle", True) is not True):
            raise ComplianceError("Copilot settings disable Brindle hooks")
        disabled = settings.get("disabledMcpServers", [])
        if not isinstance(disabled, list) or "brindle" in disabled:
            raise ComplianceError("Copilot MCP availability cannot be established")
        if settings.get("defaultPermissionMode") == "allow-all":
            raise ComplianceError("Copilot settings automatically approve tool use")


def _prepare(ctx: LaunchContext, method: str) -> tuple[dict[str, str], list[str]]:
    from brindle import git
    from brindle.providers import DELIVERY_NOTE, mcp_server_spec

    if ctx.coding_mode == "headless" or ctx.profile.headless:
        raise ComplianceError("Copilot requires a terminal for multi-turn delivery")
    if method != "individual_pat" or not (ctx.coding_env or {}).get(TOKEN):
        raise ComplianceError("Copilot requires an individual fine-grained PAT with Copilot Requests. "
                              "COPILOT_GITHUB_TOKEN is missing or blocked by policy.")
    try:
        root = Path(ctx.cwd).resolve()
        folder = root / PLUGIN
        with git.checkout_lock(root):
            _check_policy(root, ctx)
            manifest = folder / "plugin.json"
            config = folder / "hooks.json"
            legacy_instructions = folder / "instructions.json"
            generated = check_local_files(root, manifest, config, legacy_instructions)
            if folder.is_symlink() or folder.resolve() != folder:
                raise ComplianceError("Copilot needs a worktree-local plugin directory")
            folder.mkdir(exist_ok=True)
            # Plugins also auto-discover skills, MCP servers and alternate manifests.
            if any(p not in (manifest, config, legacy_instructions) or p.is_symlink() or not p.is_file()
                   for p in folder.iterdir()):
                raise ComplianceError("Unexpected content in Brindle's Copilot plugin")
            plugin = {"name": "brindle", "hooks": "hooks.json"}
            existing = manifest.exists()
            if (existing and read_object(manifest) != plugin) or (not existing and any(folder.iterdir())):
                raise ComplianceError("Brindle's Copilot plugin directory is already in use")
            for rel in generated:
                git.exclude_name(root, rel)
            # Copilot runs command in PowerShell on Windows. Invoke a quoted executable path.
            invoke = "& " if sys.platform == "win32" else ""
            hooks = {event: [{"type": "command", "command": invoke + hook_command(SPEC.name, event, ctx.agent_id)}]
                     for event in HOOKS}
            if not existing:
                write_settings(manifest, plugin)
            prompt = "\n\n".join(filter(None, [ctx.profile.prompt, DELIVERY_NOTE]))
            instructions = instructions_file(ctx.agent_id)
            private_file.make_dir(instructions.parent.parent)
            private_file.make_dir(instructions.parent)
            private_file.write_text(instructions, prompt)
            write_settings(config, {"version": 1, "hooks": hooks})
            legacy_instructions.unlink(missing_ok=True)
    except (OSError, TypeError, AttributeError, git.GitError):
        raise ComplianceError("Copilot policy or plugin could not be prepared") from None
    server = {**mcp_server_spec(ctx.agent_id), "type": "local", "tools": ["*"]}
    mcp = json.dumps({"mcpServers": {"brindle": server}})
    args = ["--mode=interactive", f"--plugin-dir={folder}", f"--additional-mcp-config={mcp}"]
    if ctx.profile.model:
        args.append(f"--model={ctx.profile.model}")
    if ctx.initial_prompt:
        args.append(f"--interactive={ctx.initial_prompt}")
    # https://docs.github.com/en/copilot/how-tos/copilot-cli/customize-copilot/add-custom-instructions
    # Copilot is unavailable locally, so persistence through compaction is unverified live.
    if "," in str(instructions):      # brindle's own folder: only the session-start hook delivers them
        return dict(MASKS), args
    directories = (ctx.coding_env or {}).get(INSTRUCTIONS_DIRS)
    return {**MASKS, INSTRUCTIONS_DIRS: ",".join(filter(None, [directories, str(instructions.parent)]))}, args


SPEC = ToolSpec(
    name="copilot",
    title="GitHub Copilot CLI",
    binary="copilot",
    install="npm install -g @github/copilot",
    terms=Terms(
        verdict="limits",
        allowed_auth=frozenset({"individual_pat"}),
        attended_only=frozenset(),
        source_url="https://docs.github.com/en/site-policy/github-terms/github-terms-for-additional-products-and-features",
        checked=date(2026, 12, 29),
    ),
    auth_env=(TOKEN,),
    environment=launch_environment,
    prepare=_prepare,
    hook_main=hook_main,
    minimum_version=(1, 0, 129),
    standard_paths=("/opt/homebrew/bin/copilot", "/usr/local/bin/copilot"),
    worktree_consent="BRINDLE_COPILOT_TRUST_WORKTREE",
    protected_profile_env=("COPILOT_*", "GH_*", "GITHUB_*", "HOME", "USERPROFILE", "PROGRAMFILES"),
)
