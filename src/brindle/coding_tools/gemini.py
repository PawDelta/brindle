"""Gemini CLI terms recorded from the vendor's published documentation."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tomllib
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from brindle import private_file

from ._shared import check_local_files, hook_command, read_object, write_settings, write_trust
from .provider import ComplianceError, Terms, ToolSpec

if TYPE_CHECKING:
    from brindle.db import DB
    from brindle.providers import LaunchContext

CONSENT = "BRINDLE_GEMINI_TRUST_WORKTREE"
HOOKS = {"SessionStart": "session-start", "BeforeAgent": "prompt-submit", "AfterAgent": "stop",
         "AfterTool": "tool-done", "Notification": "notification"}
INSTRUCTIONS = ".gemini/brindle-instructions.txt"
INHERITED = ".gemini/brindle-context.json"      # the filenames brindle copied from the person's settings
AUTH_TYPES = {"api_key": "gemini-api-key", "cloud": "vertex-ai"}
SHELL_AND_EDIT_TOOLS = {"run_shell_command", "ShellTool", "replace", "write_file", "*"}
ENV_PLACEHOLDER = re.compile(r"\$(?:\w+|\{[^}]+\})", re.ASCII)
AUTH_ENV = {
    "api_key": ("GEMINI_API_KEY",),
    "cloud": ("GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
              "GOOGLE_CLOUD_PROJECT_ID", "GOOGLE_CLOUD_LOCATION", "GOOGLE_GENAI_USE_VERTEXAI"),
}
DISABLED_SELECTORS = {
    "GOOGLE_GENAI_USE_GCA": "false", "GEMINI_DEFAULT_AUTH_TYPE": "", "GEMINI_CLI_AUTH_OVERRIDE": "",
    "GEMINI_CLI_TRUST_WORKSPACE": "", "GEMINI_FOLDER_TRUST": "",
    "GEMINI_CLI_USE_COMPUTE_ADC": "false", "CLOUD_SHELL": "false",
    "GOOGLE_GEMINI_BASE_URL": "", "GOOGLE_VERTEX_BASE_URL": "", "GEMINI_CLI_CUSTOM_HEADERS": "",
}


def _auth_masks(auth: str | None) -> dict[str, str]:
    allowed = AUTH_ENV.get(auth, ())
    masks = {key: "" for names in AUTH_ENV.values() for key in names if key not in allowed}
    if "GOOGLE_GENAI_USE_VERTEXAI" in masks:
        masks["GOOGLE_GENAI_USE_VERTEXAI"] = "false"
    return {**masks, **DISABLED_SELECTORS, CONSENT: ""}


def launch_environment(auth: str | None, env: dict[str, str], deny: tuple[str, ...]
                       ) -> tuple[dict[str, str], tuple[str, ...], frozenset[str]]:
    """Apply the same method selection to the pane and its credential record."""
    allowed = AUTH_ENV.get(auth, ())
    blocked = _auth_masks(auth)
    env = {key: value for key, value in env.items() if key not in blocked}
    if auth == "cloud" and "GOOGLE_GENAI_USE_VERTEXAI" not in deny:
        env["GOOGLE_GENAI_USE_VERTEXAI"] = "true"
    return env, (*deny, *sorted(blocked)), frozenset(allowed).difference(deny)


def _system_directory() -> Path:
    return Path({"darwin": "/Library/Application Support/GeminiCli",
                 "win32": r"C:\ProgramData\gemini-cli"}.get(sys.platform, "/etc/gemini-cli"))


def _system_paths(env: Mapping[str, str], root: Path) -> tuple[Path, Path]:
    path = Path(env.get("GEMINI_CLI_SYSTEM_SETTINGS_PATH") or _system_directory() / "settings.json")
    defaults = Path(env.get("GEMINI_CLI_SYSTEM_DEFAULTS_PATH") or path.with_name("system-defaults.json"))
    return root / path, root / defaults


def _check_integration_policy(settings: dict) -> None:
    mode = settings.get("general", {}).get("defaultApprovalMode", "default")
    if mode in ("auto_edit", "yolo") or (isinstance(mode, str) and ENV_PLACEHOLDER.search(mode)):
        raise ComplianceError("remove general.defaultApprovalMode from Gemini settings to keep tool approval prompts")
    tools = settings.get("tools", {})
    # Gemini's policy engine treats both allowed and core entries as allow rules.
    for key, entries in (("tools.allowed", tools.get("allowed")), ("tools.core", tools.get("core")),
                         ("allowedTools", settings.get("allowedTools")), ("coreTools", settings.get("coreTools"))):
        if any(entry.partition("(")[0] in SHELL_AND_EDIT_TOOLS or ENV_PLACEHOLDER.search(entry)
               for entry in entries or ()):
            raise ComplianceError(f"remove shell and edit preapprovals from {key} in Gemini settings")
    hooks = settings.get("hooksConfig", {})
    mcp = settings.get("mcp", {})
    allowed = mcp.get("allowed")
    if (hooks.get("enabled") is False or set(hooks.get("disabled", ())).intersection(
            f"brindle-{event}" for event in HOOKS)
            or (allowed is not None and "brindle" not in allowed)
            or "brindle" in mcp.get("excluded", ())):
        raise ComplianceError("Gemini settings disable Brindle hooks or MCP")


def _policy_path(root: Path, home: Path, entry: str) -> Path:
    """The file or folder Gemini loads for ``entry``, as its resolvePath expands it from ``home``."""
    variable = "%userprofile%"
    if entry.lower().startswith(variable):
        entry = f"{home}{entry[len(variable):]}"
    elif entry == "~" or entry.startswith("~/") or (sys.platform == "win32" and entry.startswith("~\\")):
        entry = f"{home}{entry[1:]}"
    return root / os.path.normpath(entry)


def _check_toml_policy(path: Path) -> None:
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode):
        with os.scandir(path) as entries:
            files = [Path(entry.path) for entry in entries
                     if entry.name.endswith(".toml") and entry.is_file(follow_symlinks=False)]
    else:
        files = [path] if stat.S_ISREG(mode) and path.name.endswith(".toml") else []
    for file in files:
        try:
            with os.fdopen(private_file.open_no_link(file.resolve(), os.O_RDONLY), "rb") as source:
                rules = tomllib.load(source).get("rule", [])
            for rule in rules:
                names = rule.get("toolName", "*")
                if isinstance(names, str):
                    names = [names]
                # With mcpName, the rule matches only that server's tools, never a built-in one.
                if (rule.get("decision") == "allow" and rule.get("interactive") is not False and not rule.get("mcpName")
                        and SHELL_AND_EDIT_TOOLS.intersection(names)):
                    raise ComplianceError(f"remove the shell or edit allow rule from Gemini policy {file}")
        except ComplianceError:
            raise
        except (OSError, AttributeError, TypeError, ValueError):
            raise ComplianceError(f"Gemini policy could not be checked: {file}") from None


def _hook(event: str, agent_id: str) -> list[dict]:
    command = hook_command(SPEC.name, event, agent_id)
    return [{"hooks": [{"name": f"brindle-{event}", "type": "command", "command": command}]}]


def hook_main(db: DB, agent: str | None, event: str, text: str) -> dict | None:
    from brindle import agents

    translated = HOOKS.get(event.removeprefix("gemini-"))
    if not agent or translated is None:
        return
    try:
        payload = json.loads(text)
    except ValueError:
        return
    if not isinstance(payload, dict):
        return
    row = db.get_agent(agent)
    if row is None or row.provider != "gemini":
        return
    if event == "gemini-Notification":
        if payload.get("notification_type") != "ToolPermission":
            return
        payload["message"] = "Tool permission requested"
    result = agents.handle_hook(db, agent, translated, payload)
    if event == "gemini-AfterAgent" and result and result.get("decision") == "block":
        return {"decision": "deny", "reason": result["reason"]}
    if event == "gemini-SessionStart" and (workspace := db.get_workspace(row.workspace_id)):
        # Beside the project context below, which a pane launched by an older brindle doesn't have.
        try:
            path = Path(workspace.path) / INSTRUCTIONS
            with os.fdopen(private_file.open_no_link(path, os.O_RDONLY), encoding="utf-8") as file:
                instructions = file.read()
        except OSError:
            return None
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": instructions}}
    return None


def _prepare(ctx: LaunchContext, method: str) -> tuple[dict[str, str], list[str]]:
    from brindle import git
    from brindle.providers import DELIVERY_NOTE, mcp_server_spec

    env = ctx.coding_env or {}
    if ctx.coding_mode == "headless" or ctx.profile.headless:
        raise ComplianceError("Gemini needs a terminal for Brindle's multi-turn sessions")
    if env.get("GEMINI_CLI_TRUSTED_FOLDERS_PATH"):
        raise ComplianceError("Gemini already has a custom trust policy path")
    root = Path(ctx.cwd).resolve()
    selected = AUTH_TYPES[method]
    if method == "api_key" and not env.get("GEMINI_API_KEY"):
        raise ComplianceError("set GEMINI_API_KEY for Gemini API key authentication")
    if method == "cloud" and not (env.get("GOOGLE_API_KEY") or (
            (env.get("GOOGLE_CLOUD_PROJECT") or env.get("GOOGLE_CLOUD_PROJECT_ID"))
            and env.get("GOOGLE_CLOUD_LOCATION"))):
        raise ComplianceError("configure Vertex AI API key or project and location in the Gemini pane environment")
    try:
        system_path, defaults_path = _system_paths(env, root)
        system = read_object(system_path)
        auth = system.get("security", {}).get("auth", {})
        if (any(auth.get(key, selected) != selected for key in ("selectedType", "enforcedType"))
                or auth.get("useExternal") or system.get("enforcedAuthType", selected) != selected
                or system.get("selectedAuthType", selected) != selected
                or system.get("general", {}).get("maxAttempts", 1) != 1):
            raise ComplianceError("Gemini system settings conflict with the Brindle launch policy")
        folder = root / ".gemini"
        if folder.is_symlink() or folder.resolve() != folder:
            raise ComplianceError("Gemini needs a worktree-local .gemini directory")
        shell_home = Path(env.get("USERPROFILE" if sys.platform == "win32" else "HOME") or Path.home())
        home = root / (env.get("GEMINI_CLI_HOME") or shell_home) / ".gemini"
        if home.resolve() == folder:
            raise ComplianceError("Gemini's user settings must be outside the agent worktree settings directory")
        defaults = read_object(defaults_path)
        user = read_object(home / "settings.json")
        for settings in (system, defaults, user):
            _check_integration_policy(settings)
            if "brindle" in settings.get("mcpServers", {}):
                raise ComplianceError("Gemini already has a Brindle MCP server outside the worktree")
        trust = read_object(home / "trustedFolders.json")
        if any(level not in {"TRUST_FOLDER", "TRUST_PARENT"} and Path(path).resolve() in (root, *root.parents)
               for path, level in trust.items()):
            raise ComplianceError("Gemini trust policy blocks this worktree")
        with git.checkout_lock(root):
            instructions = "\n\n".join(filter(None, [ctx.profile.prompt, DELIVERY_NOTE]))
            context_names = user.get("context", {}).get(
                "fileName", defaults.get("context", {}).get("fileName", "GEMINI.md"))
            trust_file = _write_settings(root, folder, selected, ctx.agent_id, mcp_server_spec(ctx.agent_id),
                                         instructions, context_names, home, (system, defaults, user))
    except (OSError, TypeError, AttributeError, ValueError, git.GitError) as exc:
        if isinstance(exc, ComplianceError):
            raise
        raise ComplianceError("Gemini worktree settings could not be prepared") from None
    args = []
    if ctx.profile.model:
        args.append(f"--model={ctx.profile.model}")
    if ctx.initial_prompt:
        args.append(f"--prompt-interactive={ctx.initial_prompt}")
    # Gemini v0.74.1 only fills absent process.env properties from dotenv.
    # Mask the unused choices and optional credentials without putting any key in argv.
    overrides = _auth_masks(method)
    for key in (*AUTH_ENV[method], "GEMINI_CLI_SYSTEM_SETTINGS_PATH",
                "GEMINI_CLI_SYSTEM_DEFAULTS_PATH", "GEMINI_CLI_HOME"):
        if not env.get(key):
            overrides.setdefault(key, "")
    overrides["GEMINI_CLI_TRUSTED_FOLDERS_PATH"] = str(trust_file)
    return overrides, args


def _write_settings(root: Path, folder: Path, selected: str, agent_id: str, server: dict,
                    instructions: str, context_names: str | list[str], home: Path,
                    other_settings: tuple[dict, ...]) -> Path:
    from brindle import git

    path = folder / "settings.json"
    trust_file = folder / "brindle-trust.json"
    generated = check_local_files(root, path, trust_file, root / INSTRUCTIONS, root / INHERITED)
    settings = read_object(path)
    _check_integration_policy(settings)
    # The system policy directory is independent of the system settings override.
    # Check workspace policies too for CLI releases that enable workspace loading.
    layers = (*other_settings, settings)
    policy_dirs = [_system_directory() / "policies", folder / "policies"]
    # Gemini joins every layer's policyPaths, and any entry replaces the user policy directory.
    if not any(layer.get("policyPaths") for layer in layers):
        policy_dirs.append(home / "policies")
    for policy_dir in policy_dirs:
        _check_toml_policy(policy_dir)
    for layer in layers:
        for key in ("policyPaths", "adminPolicyPaths"):
            for entry in layer.get(key) or ():
                if ENV_PLACEHOLDER.search(entry):
                    raise ComplianceError(f"remove environment placeholders from Gemini {key}")
                _check_toml_policy(_policy_path(root, home.parent, entry))
    workspace_auth = settings.setdefault("security", {}).setdefault("auth", {})
    servers = settings.setdefault("mcpServers", {})
    own_trust = {str(root): "TRUST_FOLDER"}
    instructions_path = root / INSTRUCTIONS
    if ((workspace_auth or "brindle" in servers or instructions_path.exists())
            and read_object(trust_file) != own_trust):
        raise ComplianceError("Gemini worktree already contains authentication or Brindle MCP settings")
    workspace_auth.update(selectedType=selected, enforcedType=selected, useExternal=False)
    settings.setdefault("general", {})["maxAttempts"] = 1
    servers["brindle"] = server
    context = settings.setdefault("context", {})
    # A list brindle wrote from the person's own settings follows them; the worktree's own stays.
    before = context.get("fileName")
    inherited = before is None or before in read_object(root / INHERITED).get("fileNames", [])
    names = context_names if inherited else before
    if isinstance(names, str):
        names = [names]
    # Gemini rebuilds project context when it starts a chat with compressed history.
    # System settings can override this list: then only the SessionStart hook delivers them.
    context["fileName"] = list(dict.fromkeys([*names, INSTRUCTIONS]))
    hooks = settings.setdefault("hooks", {})
    for event in HOOKS:
        name = f"brindle-{event}"
        groups = []
        for group in hooks.get(event, []):
            keep = [hook for hook in group["hooks"] if hook.get("name") != name]
            if keep:
                groups.append({**group, "hooks": keep})
        hooks[event] = [*groups, *_hook(event, agent_id)]
    for rel in generated:
        git.exclude_name(root, rel)
    folder.mkdir(exist_ok=True)
    write_trust(trust_file, own_trust)
    private_file.write_text(instructions_path, instructions)
    # Both lists: a launch stopped before the next line leaves the one from before in place.
    write_settings(root / INHERITED, {"fileNames": [context["fileName"], before]} if inherited else {})
    write_settings(path, settings)
    return trust_file


SPEC = GEMINI = ToolSpec(
    name="gemini",
    binary="gemini",
    install="npm install -g @google/gemini-cli",
    terms=Terms(
        verdict="limits",
        allowed_auth=frozenset({"api_key", "cloud"}),
        attended_only=frozenset(),
        source_url="https://github.com/google-gemini/gemini-cli/blob/main/docs/resources/tos-privacy.md",
        checked=date(2026, 12, 29),
    ),
    auth_env=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    personal_keys=("GOOGLE_API_KEY",),
    prepare=_prepare,
    hook_main=hook_main,
    title="Gemini CLI",
    standard_paths=("/opt/homebrew/bin/gemini", "/usr/local/bin/gemini"),
    minimum_version=(0, 74, 1),
    environment=launch_environment,
    worktree_consent=CONSENT,
    protected_profile_env=("GEMINI_CLI_*", "GEMINI_FOLDER_TRUST", "GEMINI_DEFAULT_AUTH_TYPE", "HOME", "USERPROFILE"),
)
