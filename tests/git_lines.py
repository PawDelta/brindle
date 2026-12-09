"""Test shell lines that are only git commands, run as git itself: no shell in between.

On Windows conftest's ``sh()`` runs every line through Git's ``sh.exe``, which costs about 210 ms a
line against 12 ms for the git it runs (scripts/windows/suite-time-profile.md, cause 2). A line such as
``git add -A && git commit -qm work`` needs no shell: ``lines`` splits it on ``&&`` into commands and
``run`` runs them one by one, stopping at the first that fails, with the output and error ``sh()``
would give (stdout of every command run, stripped; on failure ``subprocess.CalledProcessError`` naming
the line, with the exit status, stdout and stderr so far). A command is git, optionally after
``NAME=value`` words (set for that command only, as sh does), or ``cd <dir>`` (the folder the later
commands run in), and a line may end in ``|| true``. Anything a shell would read differently (any other
``||``, ``;``, pipes, redirects, variables, globs, quotes left open, any other command) makes ``lines`` answer None, and the line goes to ``sh()``
as before.

``sh`` here is conftest's ``sh()`` with that shortcut in front. conftest's ``sh()`` can take the same
shortcut later without changing this module: at its top,
``commands = git_lines.lines(cmd)`` and, when that is not None, ``return git_lines.run(commands, cmd, cwd)``;
test files then import ``sh`` from conftest again.

``adopt_root`` is ``workspaces.adopt_root`` for a checkout not registered yet, recording the row from
what is known without asking git where it can (see its docstring).
"""

import dataclasses
import os
import re
import shlex
import subprocess
import sys
import warnings
from pathlib import Path

_WINDOWS = sys.platform == "win32"

# Characters after which sh would do something other than split words and drop quotes (a ``~`` only
# where sh expands it: a Windows short name such as RUNNER~1 is left alone). Checked on the whole line,
# quoted or not: a line that has one simply goes to the shell.
_SHELL_ONLY = re.compile(r"[$`|;<>(){}*?\[\]#!\\\n\r]|(?:^|[\s=:])~|(?<!&)&(?!&)|&&&")
_WINDOWS_PATH = re.compile(r"\b[A-Za-z]:\\[^\s'\"&|;<>()]*")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def _program(argv: list[str]) -> int:
    """Where the program's name is in ``argv``: past its ``NAME=value`` words."""
    n = 0
    while n < len(argv) and _ASSIGNMENT.match(argv[n]):
        n += 1
    return n


_OR_TRUE = ["||", "true"]


def lines(cmd: str) -> list[list[str]] | None:
    """``cmd``'s commands as argument lists (git, after any ``NAME=value`` words, or ``cd <dir>``),
    or None when it needs a shell. A line ending in ``|| true`` (whose failure sh ignores) ends with
    ``_OR_TRUE``."""
    if _WINDOWS:    # as conftest's _sh_line gives the line to sh: Windows paths with forward slashes
        cmd = _WINDOWS_PATH.sub(lambda m: m[0].replace("\\", "/"), cmd)
    ignored = re.fullmatch(r"(.*?)\s*\|\|\s*true\s*", cmd, re.S)
    if ignored:
        cmd = ignored[1]
    if _SHELL_ONLY.search(cmd):
        return None
    commands = []
    for part in cmd.split("&&"):
        try:
            argv = shlex.split(part)
        except ValueError:      # a quote left open
            return None
        n = _program(argv)
        if not (argv[n:n + 1] == ["git"] or (n == 0 and len(argv) == 2 and argv[0] == "cd")):
            return None
        commands.append(argv)
    return commands + [_OR_TRUE] if ignored else commands


def run(commands: list[list[str]], cmd: str, cwd) -> str:
    """Run ``commands`` (from ``lines(cmd)``) in ``cwd`` as ``sh(cmd, cwd)`` would run the line."""
    if commands[-1:] == [_OR_TRUE]:
        try:
            return run(commands[:-1], cmd, cwd)
        except subprocess.CalledProcessError as failed:
            return failed.stdout.strip()
    out, err = [], []
    for argv in commands:
        if argv[0] == "cd":
            cwd = Path(cwd, argv[1])
            if not cwd.is_dir():    # sh's cd fails, and so does the line
                raise subprocess.CalledProcessError(1, cmd, "".join(out), "".join(err) + f"cd: {argv[1]}\n")
            continue
        n = _program(argv)
        env = dict(os.environ, **dict(word.split("=", 1) for word in argv[:n])) if n else None
        proc = subprocess.run(argv[n:], cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8")
        out.append(proc.stdout)
        err.append(proc.stderr)
        if proc.returncode:
            raise subprocess.CalledProcessError(proc.returncode, cmd, "".join(out), "".join(err))
    return "".join(out).strip()


def sh(cmd: str, cwd) -> str:
    """conftest's ``sh()``, with a line of git commands run as git itself."""
    commands = lines(cmd)
    if commands is None:
        from conftest import sh as shell

        return shell(cmd, cwd)
    return run(commands, cmd, cwd)


# -- the root workspace row ------------------------------------------------------------------------

# Whether the row predicted from known values was checked against workspaces.adopt_root's own in this
# process, for a main checkout (True) and for a linked worktree (False): absent not yet, True it
# matched, False it did not (adopt_root keeps running for that kind then).
_PROVEN: dict[bool, bool] = {}


def _predicted(db, checkout: str):
    """The row adopt_root would add for ``checkout``, without running git: the checkout's own folder as
    the toplevel, the repo's main checkout read from its ``.git`` (a worktree's ``.git`` file names its
    gitdir, whose ``commondir`` is the main ``.git``), and no ``brindle-base`` set on the branch, which
    holds in these fixtures (they only run ``git init``, ``commit`` and ``worktree add``)."""
    from brindle import git, paths, workspaces
    from brindle.config import load_repo_config
    from brindle.db import Workspace

    top = paths.native(os.path.realpath(checkout))
    dot_git = Path(top, ".git")
    if dot_git.is_dir():
        repo_root = top
    else:
        gitdir = Path(top, dot_git.read_text(encoding="utf-8").split("gitdir:", 1)[1].strip())   # may be relative
        common = Path(os.path.realpath(gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()))
        repo_root = paths.native(str(common.parent))
    branch = git.current_branch(top) or "HEAD"
    is_main = paths.same(top, repo_root)
    name = workspaces.ROOT_NAME if is_main else workspaces._unique_name(db, repo_root, branch)
    base = None if is_main else load_repo_config(repo_root).base_branch or git.default_branch(repo_root)
    slug = workspaces._db_slug(db, repo_root)
    return Workspace(id=f"{slug}/{name}", repo_root=repo_root, name=name, kind="main", branch=branch,
                     base_branch=base, path=top, port_base=None,
                     tmux_session=workspaces._session_name(repo_root, name, slug), created_at=0.0)


def adopt_root(db, checkout):
    """``workspaces.adopt_root(db, checkout)`` for a checkout no row names yet, with the row recorded
    from known values instead of three git runs. The first call in a process for a main checkout, and
    the first for a linked worktree, run the real adopt_root as well and compare the two rows (all but
    ``created_at``); only once they matched are later rows of that kind recorded without it, and if
    they differ adopt_root is used for that kind from then on, with a warning. A checkout that already
    has a row goes to adopt_root (which then only refreshes its branch)."""
    import time

    from brindle import workspaces

    predicted = _predicted(db, str(checkout))
    main = predicted.name == workspaces.ROOT_NAME
    if main not in _PROVEN:
        real = workspaces.adopt_root(db, str(checkout))
        _PROVEN[main] = dataclasses.replace(real, created_at=0.0) == predicted
        if not _PROVEN[main]:
            warnings.warn(f"git_lines.adopt_root: predicted {predicted} but adopt_root wrote {real}; "
                          "using adopt_root", stacklevel=2)
        return real
    if not _PROVEN[main] or db.workspace_by_path(predicted.path):
        return workspaces.adopt_root(db, str(checkout))

    ws = dataclasses.replace(predicted, created_at=time.time())
    db.add_workspace(ws)
    return ws
