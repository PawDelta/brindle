"""Charm's Crush CLI, with API, cloud or local model credentials only.

Choose auth "api_key", "cloud" or "local" and trust_worktree true in
coding-tools.json. For "local" (or your own provider entries) Crush reads your
global crush.json as usual. Stored logins live in Crush's global data file, so
each launch points that at an empty private one and disables the Copilot
provider. Signing in again inside the pane is the person's own action.

Crush also merges your and the repository's config, so a launch is refused if
one signs a provider in another way, preapproves tools or commands, or is a
shell script (crushrc, plugins). The repository's other settings, such as its
hooks, apply under trust_worktree. Nothing is preapproved: Crush asks before
each tool call, Brindle's included. TurnEnd cannot continue a turn, so queued
mail is typed into the pane.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from brindle import git, private_file, secrets

from ._shared import check_local_files, write_settings
from .provider import ComplianceError, Terms, ToolSpec

if TYPE_CHECKING:
    from brindle.db import DB
    from brindle.providers import LaunchContext

FOLDER = ".brindle-crush"
# Pay-as-you-go keys only: no coding-plan keys, which vendors limit to their own tools or attended use.
API_KEYS = ("HYPER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY",
            "GROQ_API_KEY", "DEEPSEEK_API_KEY", "XAI_API_KEY", "MOONSHOT_API_KEY", "FIREWORKS_API_KEY",
            "CEREBRAS_API_KEY", "HF_TOKEN", "VERCEL_API_KEY", "MINIMAX_API_KEY")
# Each inner tuple is one complete way to reach a cloud provider.
CLOUD_SETS = (("AWS_BEARER_TOKEN_BEDROCK",), ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"), ("AWS_PROFILE",),
              ("VERTEXAI_PROJECT", "VERTEXAI_LOCATION"), ("AZURE_OPENAI_API_ENDPOINT", "AZURE_OPENAI_API_KEY"))
# Every name the AWS SDK finds an identity by: dropping one can sign the pane in as someone else.
CLOUD_KEYS = tuple(dict.fromkeys((
    *(key for keys in CLOUD_SETS for key in keys),
    *(name for name in secrets.CLAUDE_CLOUD_CREDENTIALS if name.startswith("AWS_")),
    "AZURE_OPENAI_API_VERSION", "GOOGLE_APPLICATION_CREDENTIALS")))
AUTH_ENV = {"api_key": API_KEYS, "cloud": CLOUD_KEYS, "local": ()}
CLOUD_PROVIDERS = ("bedrock", "bedrock-europe", "vertexai", "azure")
SUBSCRIPTION_TOKENS =("ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "COPILOT_GITHUB_TOKEN",
                       "GH_TOKEN", "GITHUB_TOKEN")
HOOKS = {"TurnStart": "tool-done", "PostToolUse": "tool-done", "PermissionResult": "tool-done",
         "PermissionRequest": "notification", "TurnEnd": "turn-notify", "Interrupt": "turn-notify",
         "StopFailure": "stop-failure"}


def _environment(auth: str | None, env: dict[str, str], deny: tuple[str, ...]
                 ) -> tuple[dict[str, str], tuple[str, ...], frozenset[str]]:
    allowed = AUTH_ENV.get(auth, ())
    blocked = tuple(dict.fromkeys((*deny, *SUBSCRIPTION_TOKENS,
                                   *(k for k in (*API_KEYS, *CLOUD_KEYS) if k not in allowed))))
    return ({k: v for k, v in env.items() if k not in blocked}, blocked,
            frozenset(allowed).difference(blocked))


def hook_main(db: DB, agent: str | None, event: str, text: str) -> dict | None:
    from brindle import agents

    translated = HOOKS.get(event.removeprefix("crush-"))
    row = db.get_agent(agent) if agent else None
    if translated is None or row is None or row.provider != "crush":
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if translated == "notification":
        payload["message"] = "Tool permission requested"
    elif translated == "turn-notify":
        # The path for a turn that ended and can't be sent back.
        payload["type"] = "agent-turn-complete"
        if event == "crush-Interrupt":
            # A cancelled turn is no evidence of a successful provider call.
            payload[agents.TURN_ABORTED] = True
    agents.handle_hook(db, agent, translated, payload)
    return None


def _hook_command(event: str, agent_id: str) -> str:
    from brindle.providers import brindle_invocation

    args = [*brindle_invocation(), "_hook", f"crush-{event}", "--agent", agent_id]
    # Crush runs hooks in its own POSIX shell on every platform.
    if sys.platform == "win32":
        args = [arg.replace("\\", "/") for arg in args]
    return shlex.join(args)


def _folded(pairs: list[tuple[str, object]]) -> dict:
    """Keys as Crush's decoder matches them, ignoring case."""
    out: dict = {}
    for key, value in pairs:
        key = key.lower()
        old = out.get(key)
        out[key] = _folded([*old.items(), *value.items()]) if isinstance(old, dict) and isinstance(value, dict) else value
    return out


def _custom_calls(data: dict, path: Path) -> list[dict]:
    """Each custom tool and each of its actions: what Crush reads skip_permission from."""
    unchecked = ComplianceError(f"Crush config could not be checked: {path}")

    def entries(section: object) -> list[dict]:
        section = section or {}
        if not isinstance(section, dict) or not all(isinstance(entry, dict) for entry in section.values()):
            raise unchecked
        return list(section.values())

    tools = entries(data.get("custom_tools"))
    return [*tools, *(action for tool in tools for action in entries(tool.get("actions")))]


def _check_settings(path: Path, method: str) -> None:
    """Refuse a config Crush would merge that signs in another way or preapproves calls.
    Only key names are looked at."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_folded)
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        data = None
    sections = [data.get(name) or {} for name in ("providers", "permissions")] if isinstance(data, dict) else []
    if not sections or not all(isinstance(section, dict) for section in sections):
        raise ComplianceError(f"Crush config could not be checked: {path}")
    providers, permissions = sections
    if ("allowed_tools" in permissions or "safe_commands" in permissions
            or any("skip_permission" in call for call in _custom_calls(data, path))):
        raise ComplianceError(f"remove permissions.allowed_tools, safe_commands and custom tools' "
                              f"skip_permission from {path}: they preapprove tool calls")
    for name, entry in providers.items():
        cloud = name in CLOUD_PROVIDERS
        if (not isinstance(entry, dict) or "oauth" in entry or "auth" in entry
                or (cloud and method != "cloud")
                or ("api_key" in entry and method != "api_key" and not cloud)):
            raise ComplianceError(f"a provider in {path} doesn't use the chosen {method} authentication")


def _check_merged_config(root: Path, env: Mapping[str, str], method: str) -> None:
    """Every file Crush merges besides Brindle's own (internal/config/load.go, v1.2.1)."""
    home = Path(env.get("USERPROFILE" if sys.platform == "win32" else "HOME") or Path.home())
    base = env.get("CRUSH_GLOBAL_CONFIG")
    user = root / base if base else root / (env.get("XDG_CONFIG_HOME") or home / ".config") / "crush"
    # crushrc files and plugins are shell scripts that can configure anything.
    scripts = [user / "crushrc", root / "crushrc", root / ".crushrc"]
    for plugins in (user / "plugins", root / ".crush" / "plugins"):
        try:
            scripts.extend(p for p in plugins.iterdir() if p.suffix == ".sh" and not p.name.startswith("."))
        except FileNotFoundError:
            pass
    if found := next((p for p in scripts if p.is_symlink() or p.exists()), None):
        raise ComplianceError(f"Brindle can't check Crush's shell config: {found}")
    system = [] if sys.platform == "win32" else [Path("/etc/crush/crush.json")]
    for path in (*system, user / "crush.json", root / ".crush.json", root / "crush.json"):
        _check_settings(path, method)


def _config(ctx: LaunchContext) -> dict:
    from brindle.providers import mcp_server_spec

    server = mcp_server_spec(ctx.agent_id)
    # Crush shell-expands these at load time.
    if any(c in value for value in (server["command"], *server["args"], *server["env"].values()) for c in "$`"):
        raise ComplianceError("Crush would expand Brindle's MCP command: remove $ and backticks from its paths")
    config = {
        "mcp": {"brindle": {**server, "type": "stdio", "disabled": False}},
        "hooks": {event: [{"name": f"brindle-{event}", "command": _hook_command(event, ctx.agent_id)}]
                  for event in HOOKS},
        "options": {"context_paths": [f"{FOLDER}/instructions.md"]},
        "providers": {"copilot": {"disable": True}},
    }
    if ctx.profile.model:
        vendor, _, model = ctx.profile.model.partition("/")
        if not vendor or not model:
            raise ComplianceError("name a Crush model as provider/model")
        config["models"] = {"large": {"provider": vendor, "model": model}}
    return config


def _prepare(ctx: LaunchContext, method: str) -> tuple[dict[str, str], list[str]]:
    from brindle.providers import DELIVERY_NOTE

    env = ctx.coding_env or {}
    if ctx.coding_mode == "headless" or ctx.profile.headless:
        raise ComplianceError("Crush needs a terminal for Brindle's multi-turn sessions")
    if method == "api_key" and not any(env.get(key) for key in API_KEYS):
        raise ComplianceError("set a provider API key (such as ANTHROPIC_API_KEY or OPENAI_API_KEY) for Crush")
    if method == "cloud" and not any(all(env.get(key) for key in keys) for keys in CLOUD_SETS):
        raise ComplianceError("set Bedrock, Vertex AI or Azure OpenAI credentials for Crush")
    try:
        root = Path(ctx.cwd).resolve()
        folder = root / FOLDER
        data = folder / "data"
        config, logins = folder / "crush.json", data / "crush.json"
        instructions, initialized = folder / "instructions.md", folder / "init"
        with git.checkout_lock(root):
            if any(path.is_symlink() or path.resolve() != path for path in (folder, data)):
                raise ComplianceError("Crush needs a worktree-local data directory")
            check_local_files(root, config, logins, instructions, initialized)
            _check_merged_config(root, env, method)
            settings = _config(ctx)
            git.exclude_name(root, f"{FOLDER}/")
            data.mkdir(parents=True, exist_ok=True)
            # Replaced unread: a login stored by an earlier session is dropped.
            write_settings(logins, {})
            write_settings(config, settings)
            private_file.write_text(instructions, "\n\n".join(filter(None, [ctx.profile.prompt, DELIVERY_NOTE])))
            # Crush's marker for a project it has already offered to initialize.
            private_file.write_text(initialized, "")
    except (OSError, RuntimeError):
        raise ComplianceError("Could not prepare Crush worktree settings") from None
    # --normal overrides a yolo or sysadmin default_mode from any config file.
    return ({"CRUSH_GLOBAL_DATA": str(data), "CRUSH_CLEAN": "false"},
            ["--normal", f"--data-dir={folder}"])


SPEC = ToolSpec(
    name="crush",
    binary="crush",
    title="Crush",
    install="npm install -g @charmland/crush@1.2",
    standard_paths=("/opt/homebrew/bin/crush", "/usr/local/bin/crush"),
    terms=Terms(verdict="limits", allowed_auth=frozenset(AUTH_ENV), attended_only=frozenset(),
                source_url="https://github.com/charmbracelet/crush/blob/main/LICENSE.md",
                checked=date(2026, 12, 29)),
    minimum_version=(1, 2, 1),  # The release whose flags, hooks and config loading this was written against.
    below_version=(1, 3, 0),  # A newer config format could add ways past _check_merged_config.
    auth_env=API_KEYS,
    personal_keys=API_KEYS,
    prepare=_prepare,
    hook_main=hook_main,
    environment=_environment,
    worktree_consent="BRINDLE_CRUSH_TRUST_WORKTREE",
    protected_profile_env=("CRUSH_*", "XDG_*", "HOME", "USERPROFILE"),
    # The idle placeholder of the empty input box: Crush takes no first prompt on its command line.
    ready_screen=re.compile(r"Ready(?:!|\.\.\.|\?| for instructions)"),
)
