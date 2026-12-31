"""Claude Code's status line shim, shared by the CLI and the fast entry point."""

import json
import os

from brindle import subscription_usage


def own_status_line(project_dir: str | None) -> str | None:
    """Look for the person's command in project settings, then user settings."""
    from brindle import provider_homes

    config = str(provider_homes.effective_home("claude"))
    candidates = []
    if project_dir:
        candidates += [os.path.join(project_dir, ".claude", "settings.local.json"),
                       os.path.join(project_dir, ".claude", "settings.json")]
    candidates.append(os.path.join(config, "settings.json"))
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as f:
                line = json.load(f).get("statusLine")
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(line, dict) and line.get("type") == "command" and line.get("command"):
            return str(line["command"])
    return None


def status_line(stdin_text: str) -> str:
    """Record plan usage and forward the original payload to the person's command."""
    try:
        status = json.loads(stdin_text) if stdin_text.strip() else {}
    except ValueError:
        status = {}
    # A still-running CLI can retain the previous subscription's windows.
    # Unbound status lines from launches before identity tracking are ignored.
    who = os.environ.get(subscription_usage.STATUS_IDENTITY)
    if isinstance(status, dict) and who and who == subscription_usage.identity():
        from brindle import quota

        try:
            quota.record_claude(status)
        except OSError:
            pass
    workspace = status.get("workspace") if isinstance(status, dict) else None
    project = (workspace or {}).get("project_dir") if isinstance(workspace, dict) else None
    cmd = own_status_line(project or os.getcwd())
    if not cmd:
        return ""
    from brindle import spawn

    return spawn.shell_output(cmd, stdin_text, 10).rstrip("\n")
