"""Long-lived processes that brindle can be upgraded under.

`uv tool install --reinstall` or a PyPI upgrade replaces brindle's files under
processes that keep running: each session's `brindle mcp` server and its
`brindle watch --sidebar`. Their lazy imports and directory reads (the built-in
profiles, say) would then see a half-replaced tree, or a newer one than the
code they already loaded.

The MCP server doesn't exit for that: Claude Code (2.1.318) starts an exited
stdio server again, but loses the calls it was serving, and other clients may
not start it again at all. It loads
everything it will ever read from the install when it starts (`preload`), so
it serves one version consistently, and once the install changed or the
database moved past it, it execs the new install in place on the same stdio,
between requests (mcp_stdio.py), after `brindle mcp --check` showed that
install works with the database (on Windows, which has no exec in place, it
starts that install beside itself and passes its client on to it). It looks
at its install while idle too. When
no reload works, the server refuses every tool once a newer version has
migrated the database, and tells its client to reconnect. The sidebar checks between
refreshes whether the install changed and, if it did, execs itself again in
its pane (on Windows, which has no exec in place, it runs the new install
there and waits for it)."""

from __future__ import annotations

import importlib
import os
import pkgutil
import shutil
import sys
import time
from collections.abc import Callable
from contextlib import asynccontextmanager

import brindle


def preload() -> None:
    """Import every brindle module and read the built-in profiles and rule
    packs into memory now, so nothing this process does later reads brindle's
    files from an install that may since have been replaced."""
    from brindle import profiles

    for mod in pkgutil.walk_packages(brindle.__path__, "brindle."):
        if mod.name.rsplit(".", 1)[-1] == "__main__":
            continue    # runs the CLI when imported
        try:
            importlib.import_module(mod.name)
        except Exception:   # an optional dependency or platform module this process never uses
            pass
    profiles.freeze_builtins()


@asynccontextmanager
async def preloaded(_server):
    """MCP server lifespan: `preload` before the first request is served."""
    preload()
    yield {}


def _stamp() -> tuple[int, ...] | None:
    """The installed ``brindle/__init__.py``'s identity: an upgrade writes a
    new file (a new inode, mtime or size). A reinstall of the same build links
    the very same cached file, so the package directory's identity counts too:
    it is deleted and made again. None while it's missing mid-upgrade."""
    try:
        st = os.stat(brindle.__file__)
        parent = os.stat(os.path.dirname(brindle.__file__))
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size, parent.st_ino, parent.st_ctime_ns)


def stamp() -> tuple[int, ...] | None:
    """The install's identity now (see `_stamp`)."""
    return _stamp()


class InstallWatch:
    """Whether brindle's installed files changed since this was made (at the
    process's start). Once changed it stays changed: a tree that was replaced
    once is never the one this process loaded, whatever it looks like later."""

    def __init__(self, since: InstallWatch | None = None) -> None:
        # since: compare with the install as that watch found it, not as it is
        # now (a watch made after the process started, which loaded that one).
        self._start = _stamp() if since is None else since._start
        self._seen = self._start
        self._changed = False

    @property
    def start_stamp(self) -> tuple[int, ...] | None:
        """Identity of the install this watch compares against."""
        return self._start

    def changed(self) -> bool:
        now = _stamp()
        if now != self._seen:
            self._seen = now
            if now != self._start:
                self._changed = True
                from brindle import app_install

                app_install.replaced()
        return self._changed


install = InstallWatch()    # this process's code is the install as of its start
on_stale_launch = None      # the daemon sets this to start its clean shutdown


class StaleInstall(Exception):
    pass


def check_launch() -> None:
    """Called before an agent launches. A process that can restart itself (the
    daemon) starts doing so and refuses the launch; one that can't (the MCP
    server) carries on and tells its client instead."""
    if install.changed() and on_stale_launch is not None:
        on_stale_launch()
        raise StaleInstall("brindle was updated; it is restarting on the new version, try again in a moment")


def exec_install(args: list[str], ready: Callable[[list[str]], bool] | None = None) -> bool:
    """Replace this process with ``brindle <args>`` from the install as it is
    now. False when no install could be exec'd; True only from a fake exec.
    ``ready(argv)``: exec ``argv`` only if it says the install there works
    (an exec can't be taken back, so a half-written install would kill this
    process instead of leaving it serving).

    An app replacement can remove the running engine's interpreter entirely,
    and the replacement may be reachable only through the installed CLI at a
    different path.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    for argv in _installs(args):
        if _exec(argv, ready):
            return True     # only a fake returns
    return False


def _installs(args: list[str]):
    """The commands that run ``brindle <args>`` from the install as it is now,
    best first; the second is looked for only if the first is passed over."""
    from brindle.providers import _in_worktree, brindle_invocation

    argv = [*brindle_invocation(), *args]
    yield argv
    # sys.executable still names the old engine after it is removed.
    # Discover the installed launcher again on each pass; never use a
    # worktree's venv, whose lifetime is shorter than this session's.
    installed = shutil.which("brindle")
    if installed and installed != argv[0] and not _in_worktree(installed):
        yield [installed, *args]


def ready_install(args: list[str], ready: Callable[[list[str]], bool]) -> list[str] | None:
    """The command that runs ``brindle <args>`` from the install as it is now,
    once ``ready(argv)`` says that install works; None when none does. For a
    process that starts the new install beside itself (Windows: no exec in
    place) instead of becoming it."""
    from brindle import app_install

    for argv in _installs(args):
        if app_install.runnable(argv[0]) and ready(argv):
            return argv
    return None


IN_PLACE = os.name != "nt"     # an exec keeps this process (its pid, its pane, its client)


def _exec(argv: list[str], ready: Callable[[list[str]], bool] | None) -> bool:
    from brindle import app_install

    # A macOS app being replaced in Finder is written file by file: an exec
    # into it would run a half-copied binary and make Finder abandon the copy.
    if not app_install.runnable(argv[0]):
        return False
    if ready is not None and not ready(argv):
        return False
    if not IN_PLACE:
        # Windows' execv starts the new install under another pid and ends this
        # process, and its pane with it: wait for it here instead (spawn.become).
        from brindle import spawn

        raise SystemExit(spawn.in_console(argv))
    try:
        os.execv(argv[0], argv)
        return True     # only a fake returns
    except OSError:
        return False


# -- MCP servers an update leaves on old code -------------------------------
#
# No daemon stops a ``brindle mcp`` server. Claude Code (2.1.318) doesn't
# start a stopped stdio server again: its session needs a `/mcp` reconnect,
# with nothing saying why. And nothing proves a server can't reload: builds
# 64-68 stopped every server on a replaced install that hadn't marked itself
# as reloading, and their sweep dropped the marks of live servers it hadn't
# seen in its `ps` snapshot (2026-11-04: a daemon started at 02:27:5x at load
# ~200, the resumed sessions' servers at 02:28:04, and the 64->68 update
# stopped both). Left running, a server that can reload does; one that can't
# carries on with STALE_NOTICE on its results (and refuses every tool once a
# newer brindle migrated the database).
#
# A server still marks itself, for a 64-68 daemon (a downgrade), which stops
# unmarked ones; it drops only the marks of servers that are gone.


def _reloading_dir():
    from brindle.config import brindle_home

    return brindle_home() / "mcp-reloads"


def register_reloading() -> Callable[[], None]:
    """Mark this process as a ``brindle mcp`` that reloads itself after an
    update, and drop the marks of servers that died without unmarking
    themselves. Returns what unmarks it, for its exit (an exec keeps the mark)."""
    from brindle import procs

    marks = _reloading_dir()
    mark = marks / str(os.getpid())
    try:
        marks.mkdir(parents=True, exist_ok=True)
        mark.touch()
        for other in marks.iterdir():
            if other.name.isdigit() and not procs.alive(int(other.name)):
                other.unlink(missing_ok=True)
    except OSError:
        pass
    return lambda: mark.unlink(missing_ok=True)


def reexec() -> None:
    """Replace this process with a fresh run of the same brindle command, from
    the install as it is now. Never returns: it keeps this pane alive until
    an engine is available."""
    # An upgrade deletes the old environment before the new one is in place, so
    # the exec fails until the install is complete: wait for it, don't exit.
    while True:
        if exec_install(sys.argv[1:]):
            return      # only a fake returns
        else:
            time.sleep(0.5)
