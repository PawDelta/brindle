"""Terms gate for declarative coding CLI providers."""

from __future__ import annotations

import json
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from brindle.db import DB
    from brindle.providers import LaunchContext


_setup_lock = threading.Lock()


def _setup_path() -> Path:
    from brindle.config import brindle_home

    return brindle_home() / "coding-tools.json"


class ComplianceError(ValueError):
    """A launch cannot be established to satisfy the recorded terms."""


@dataclass(frozen=True)
class Terms:
    verdict: str
    allowed_auth: frozenset[str]
    attended_only: frozenset[str]
    source_url: str
    checked: date


@dataclass(frozen=True)
class ToolSpec:
    name: str
    binary: str
    install: str
    terms: Terms | None
    auth_env: tuple[str, ...] = ()
    # The person's own model keys this tool reads, beyond secrets.PERSONAL_KEYS:
    # an org's deny_personal_keys keeps these out of its pane too.
    personal_keys: tuple[str, ...] = ()
    prepare: Callable[[LaunchContext, str], tuple[dict[str, str], list[str]]] | None = None
    title: str = ""
    standard_paths: tuple[str, ...] = ()
    minimum_version: tuple[int, int, int] | None = None
    # The first release not checked, for a tool whose safety checks depend on its config format.
    below_version: tuple[int, int, int] | None = None
    environment: Callable | None = None
    worktree_consent: str | None = None
    protected_profile_env: tuple[str, ...] = ()
    hook_main: Callable[[DB, str | None, str, str], dict | None] | None = None
    # For a CLI that takes no first prompt on its command line: its input box,
    # waited for before the prompt is typed in.
    ready_screen: re.Pattern[str] | None = None


class CodingProvider:
    def __init__(self, spec: ToolSpec):
        self.spec = spec
        self.name = spec.name

    def check_terms(self) -> Terms:
        terms = self.spec.terms
        if terms is None or terms.verdict not in {"yes", "limits"}:
            raise ComplianceError("terms are missing or do not permit use")
        if not terms.attended_only.issubset(terms.allowed_auth):
            raise ComplianceError("attendance restrictions must refer to permitted authentication methods")
        try:
            source = urlsplit(terms.source_url)
            has_source = source.scheme == "https" and bool(source.hostname)
        except ValueError:
            has_source = False
        if not has_source or not isinstance(terms.checked, date):
            raise ComplianceError("terms require a source URL and review date")
        return terms

    def authorize(self, auth: str | None, mode: str | None) -> None:
        terms = self.check_terms()
        if not auth or auth not in terms.allowed_auth:
            raise ComplianceError("choose a permitted authentication method explicitly")
        if mode not in {"attended", "unattended", "headless"}:
            raise ComplianceError("run mode is unknown")
        if auth in terms.attended_only and mode != "attended":
            raise ComplianceError("authentication method requires attendance")

    def signed_in(self, env: dict[str, str]) -> bool | None:
        """Use environment presence as evidence of a configured credential."""
        return True if any(env.get(name) for name in self.spec.auth_env) else None

    def user_setup(self) -> tuple[str | None, bool]:
        """Read the person's choices independently of profiles and pane environment."""
        from brindle import private_file

        try:
            with os.fdopen(private_file.open_no_link(_setup_path(), os.O_RDONLY), encoding="utf-8") as handle:
                entry = json.load(handle).get(self.name, {})
            auth = entry.get("auth")
            return auth if isinstance(auth, str) else None, entry.get("trust_worktree") is True
        except (OSError, AttributeError, ValueError):
            return None, False

    def save_user_setup(self, changes: dict[str, object]) -> None:
        """Merge ``changes`` into this tool's entry, keeping everything else in the file.
        A file that can't be read as a JSON object is left as it is: OSError or ValueError."""
        from brindle import private_file

        path = _setup_path()
        with _setup_lock:
            try:
                with os.fdopen(private_file.open_no_link(path, os.O_RDONLY), encoding="utf-8") as handle:
                    data = json.load(handle)
            except FileNotFoundError:
                data = {}
            if not isinstance(data, dict):
                raise ValueError("not a JSON object")
            entry = data.get(self.name)
            data[self.name] = {**(entry if isinstance(entry, dict) else {}), **changes}
            private_file.make_dir(path.parent)
            private_file.write_text(path, json.dumps(data, indent=2) + "\n")

    def command(self, ctx: LaunchContext) -> list[str]:
        from brindle import pidctl, providers, providers_install

        setup = self.user_setup()
        auth, trust_worktree = setup
        if ctx.coding_setup is not None and ctx.coding_setup != setup:
            raise ComplianceError("coding tool setup changed during launch")
        if ctx.profile.auth != "auto" or self.spec.worktree_consent in ctx.profile.env:
            raise ComplianceError(f"set {self.spec.title} authentication and trust in your user coding-tools.json")
        if any(fnmatchcase(key.upper(), pattern) for key in ctx.profile.env
               for pattern in self.spec.protected_profile_env):
            raise ComplianceError(f"configure {self.spec.title} home and system settings in your own environment")
        if auth is None:
            raise ComplianceError(f"choose {self.spec.title} authentication in your user coding-tools.json")
        self.authorize(auth, ctx.coding_mode)
        # A chat gets its mail typed in, which needs an input box Brindle can read.
        if ctx.mode == "interactive":
            raise ComplianceError(f"{self.spec.title} runs as a Brindle worker only: Brindle can't type into its chat yet")
        if self.spec.worktree_consent and (not ctx.cwd or not ctx.own_worktree or not trust_worktree):
            raise ComplianceError(f"{self.spec.title} requires a Brindle worktree and trust_worktree: true in user coding-tools.json")
        if self.spec.prepare is None:
            raise ComplianceError("coding tool launch integration is not available")
        if providers_install.turned_off(self.name) or not (binary := providers_install.found(self.name)):
            raise ComplianceError(f"install or enable {self.spec.title} in Brindle first")
        if minimum := self.spec.minimum_version:
            version = providers_install.probe_version(binary)
            if (not version or not re.fullmatch(r"\d+\.\d+\.\d+", version)
                    or tuple(map(int, version.split("."))) < minimum):
                required = ".".join(map(str, minimum))
                raise ComplianceError(f"{self.spec.title} requires a stable release at or above {required}")
            if (below := self.spec.below_version) and tuple(map(int, version.split("."))) >= below:
                limit = ".".join(map(str, below))
                raise ComplianceError(f"{self.spec.title} {version} is not supported: Brindle has checked "
                                      f"only releases below {limit}")
        env, arguments = self.spec.prepare(ctx, auth)
        argv = ["env", *(f"{key}={value}" for key, value in env.items()), binary, *arguments]
        if pidctl.WINDOWS and not providers._fits_windows(ctx.agent_id, argv):
            raise ComplianceError(f"this task is too long for Windows' command line, and Brindle can't hand "
                                  f"{self.spec.title} a file instead yet: give it to claude or codex")
        return argv
