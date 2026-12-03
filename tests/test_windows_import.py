"""brindle imports where the POSIX-only stdlib modules don't exist (native Windows).

Each module in NOT_CONVERTED still imports one of them at its top. Converting
a module means taking it off the list; the list ends up empty, and nothing may
be added to it. A listed module gets the real import, so one that isn't
converted hides nothing about the modules that import it. Modules converted
in parallel stay listed until the last group merges; the Windows milestone's
check requires the list to be empty.
"""

import builtins
import importlib
import sys
from pathlib import Path

import pytest

import brindle

# curses and tty aren't in Windows' stdlib either (tty imports termios).
POSIX_ONLY = {"fcntl", "termios", "pty", "resource", "pwd", "grp", "tty", "curses"}

NOT_CONVERTED: set[str] = {
    "brindle.active_ping",
    "brindle.cloud_credential",
    "brindle.cloud_login",
    "brindle.codemap",
    "brindle.coverage_map",
    "brindle.cull",
    "brindle.daemon.lifecycle",
    "brindle.daemon.pty_view",
    "brindle.debuglog",
    "brindle.fair_share",
    "brindle.gates",
    "brindle.history",
    "brindle.intent",
    "brindle.model_access",
    "brindle.pipeline",
    "brindle.plan_docs",
    "brindle.plans",
    "brindle.pool",
    "brindle.pro.audit_chain",
    "brindle.pro.audit_export",
    "brindle.pro.auth",
    "brindle.pro.team_events",
    "brindle.pro.team_seat",
    "brindle.provider_health",
    "brindle.providers_install",
    "brindle.quota",
    "brindle.reap",
    "brindle.sidebar_follow",
    "brindle.sidebar_logo",
    "brindle.tasks",
    "brindle.trash",
    "brindle.updates",
    "brindle.watch",
}


def _modules() -> list[str]:
    root = Path(brindle.__file__).parent
    names = []
    for path in sorted(root.rglob("*.py")):
        parts = path.relative_to(root.parent).with_suffix("").parts
        if parts[-1] != "__main__":     # importing it runs the CLI
            names.append(".".join(parts[:-1] if parts[-1] == "__init__" else parts))
    return names


@pytest.fixture
def without_posix_modules(monkeypatch):
    """A fresh import of brindle in which only NOT_CONVERTED gets a POSIX_ONLY
    module; yields who asked for one and got it. brindle's own modules are
    put back as they were afterwards."""
    used = set()
    real_import = builtins.__import__

    def windows_import(name, globals=None, locals=None, fromlist=(), level=0):
        importer = (globals or {}).get("__name__", "")
        if level == 0 and name.partition(".")[0] in POSIX_ONLY and importer.partition(".")[0] == "brindle":
            if importer not in NOT_CONVERTED:
                raise ModuleNotFoundError(f"No module named {name!r} (on Windows)", name=name)
            used.add(importer)
        return real_import(name, globals, locals, fromlist, level)

    def loaded():
        return {n: m for n, m in sys.modules.items() if n.partition(".")[0] == "brindle"}

    before = loaded()
    for name in before:
        del sys.modules[name]
    monkeypatch.setattr(builtins, "__import__", windows_import)
    try:
        yield used
    finally:
        for name in loaded():
            del sys.modules[name]
        sys.modules.update(before)


def test_every_module_imports_without_the_posix_modules(without_posix_modules):
    failed = {}
    for name in _modules():
        try:
            importlib.import_module(name)
        except Exception as e:  # noqa: BLE001 - every module's failure is listed, whatever it is
            failed[name] = f"{type(e).__name__}: {e}"
    assert not failed, "\n".join(f"{n}: {why}" for n, why in failed.items())
    stale = "converted: take them off NOT_CONVERTED when the last group merges"
    assert without_posix_modules <= NOT_CONVERTED, stale
