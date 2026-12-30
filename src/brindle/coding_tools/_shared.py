"""Hook commands and worktree-local configuration for coding CLIs."""

import json
import os
import shlex
import sys
from pathlib import Path

from brindle import private_file

from .provider import ComplianceError


def hook_command(tool: str, event: str, agent_id: str) -> str:
    from brindle.providers import brindle_invocation

    args = [*brindle_invocation(), "_hook", f"{tool}-{event}", "--agent", agent_id]
    if sys.platform == "win32":
        from brindle import spawn

        return spawn.command_line(args)
    return shlex.join(args)


def read_object(path: Path) -> dict:
    try:
        with os.fdopen(private_file.open_no_link(path, os.O_RDONLY), encoding="utf-8") as file:
            data = json.load(file)
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        pass
    raise ComplianceError("Settings or trust policy could not be verified")


def check_local_files(root: Path, *paths: Path) -> list[str]:
    """Refuse tracked configuration before reading it under the checkout lock."""
    from brindle import git

    generated = [p.relative_to(root).as_posix() for p in paths]
    if git.out(["ls-files", "--", *generated], root):
        raise ComplianceError("Launch settings must be local to the Brindle worktree")
    return generated


def write_trust(path: Path, trust: dict) -> None:
    private_file.write_text(path, json.dumps(trust) + "\n")


def write_settings(path: Path, settings: dict) -> None:
    private_file.write_text(path, json.dumps(settings, indent=2) + "\n")
