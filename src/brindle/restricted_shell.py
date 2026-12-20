"""The shell forms the restricted session preset refuses before its operand checks run.

The restricted preset (permissions.SESSION_PRESETS) holds work accepted from an outside agent
to its own worktree. Its operand check (permissions._shell_reads_outside) reads each simple
command's file operands from the session's starting folder, as literal names. Four shell forms
break that reading, so the preset refuses them outright (refusal):

- a cd, pushd or popd: later operands are read from somewhere else. Only a cd that is the
  whole command, into a folder of the worktree, passes; the next command then starts there.
- a brace list ({a,b}, {1..3}): the shell turns one word into several names.
- an environment assignment (NAME=value before a command or on its own, export, env and the
  other builtins that set or load variables): GIT_EDITOR, GIT_DIR, PATH, LD_PRELOAD and the
  like change what an allowed program runs or reads.
- a git global option other than --no-pager and --no-optional-locks (-c, -C, --git-dir,
  --work-tree, --exec-path ...), and a git argument or option value that names a path outside
  the worktree (git diff /etc/passwd /dev/null, git tag -F <file>).

A command whose words can't be read is left to the preset's other checks, which refuse or ask
for it."""

from __future__ import annotations

import os
import re
from pathlib import Path

CD = "a cd, except on its own into a folder of its worktree"
BRACES = "a brace list the shell expands ({a,b} or {1..3}): name each file"
ENVIRONMENT = "setting environment variables for a command (NAME=value, export, env)"
GIT_GLOBAL = "a git option that points git elsewhere or changes what it runs (-c, -C, --git-dir ...)"
OUTSIDE = "a file outside its worktree"

_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
# Builtins and programs that set, export or load variables, or run text as commands.
_SETTERS = frozenset({"export", "declare", "typeset", "readonly", "local", "alias", "source", ".", "eval", "env",
                      "enable", "hash"})
# set with only these: shell options that export or assign nothing (not -a, -k or -o allexport).
_SET_FLAGS = re.compile(r"[-+][eufvxnhmBCEHPT]*(o?)(?<=[^-+])")
_SET_OPTIONS = frozenset({"errexit", "nounset", "pipefail", "xtrace", "verbose", "noclobber", "noglob"})
_CD = frozenset({"cd", "pushd", "popd", "chdir"})
_GIT_SAFE_GLOBALS = frozenset({"--no-pager", "-P", "--no-optional-locks"})
# The git commands whose -m takes a message, never a path.
_MESSAGE_COMMANDS = frozenset({"commit", "tag", "stash", "notes"})
# git subcommand -> (its short options that never take a value, those that take one, attached or as
# the next word, optional ones included). A short-option cluster is read letter by letter: past the
# first, every letter but the last must be one of these, or brindle can't tell where a value
# attached to it starts and refuses the cluster (CLUSTER). A letter listed as taking a value when it
# doesn't only makes more of the word checked as a file.
_DIFF_FLAGS, _DIFF_VALUES = "abcgimprstuwzDEFPRW", "nlCMBSGOULIX"
_GIT_SHORT: dict[str, tuple[str, str]] = {
    "commit": ("aeinopqsvz", "mFCctuS"),
    "tag": ("adeflsv", "mFunS"),
    "stash": ("akpquS", "m"),
    "notes": ("f", "mFCc"),
    "add": ("AefinNpuv", ""),
    "status": ("sbvz", "u"),
    "grep": ("acEFGhHiIlLnoPqrvwWz", "efABCmO"),
    "log": (_DIFF_FLAGS, _DIFF_VALUES),
    "show": (_DIFF_FLAGS, _DIFF_VALUES),
    "diff": (_DIFF_FLAGS, _DIFF_VALUES),
    "branch": ("acCdDfilmMqrv", "tu"),
    "shortlog": ("cens", "w"),
    "ls-files": ("cdikmostuvz", "xX"),
    "blame": ("bcefhlnpstw", "LSCMO"),
}
CLUSTER = "a git short-option cluster it can't read exactly: give each option on its own"


def refusal(command: str, *, cwd: str | None, worktree: str | None) -> str | None:
    """What the restricted preset never allows in shell ``command`` run from ``cwd`` (one of
    CD, BRACES, ENVIRONMENT, GIT_GLOBAL, OUTSIDE), as the ``what`` of the preset's deny; None
    when none of these forms is used, or when the command's words can't be read."""
    from brindle.native.permissions import _simple_commands

    if has_brace_list(command):
        return BRACES
    parsed = _simple_commands(command)
    if not parsed:
        return None
    # With no worktree recorded nothing is inside it: every cd and every path-like git argument is refused.
    root = os.path.realpath(worktree) if worktree else ""
    cwd = cwd or worktree or os.sep
    for words, _after in parsed:
        words = _program_words(words)
        if words is None:
            return ENVIRONMENT
        if not words:
            continue
        program = os.path.basename(words[0])
        if program in _CD:
            if len(parsed) != 1 or program != "cd" or len(words) != 2 or not _inside_folder(words[1], cwd, root):
                return CD
        elif program == "git":
            found = _git_refusal(words[1:], cwd, root)
            if found:
                return found
    return None


def has_brace_list(command: str) -> bool:
    """Whether ``command`` has an unquoted, unescaped brace the shell may expand: a ``{`` whose
    matching ``}`` holds an unquoted comma or ``..``. ``${...}``, ``{}`` and quoted braces don't
    count. Unbalanced input counts when a comma or ``..`` follows the open brace."""
    i, n, quote = 0, len(command), ""
    while i < n:
        c = command[i]
        if quote == "'":
            if c == "'":
                quote = ""
        elif c == "\\":
            i += 1
        elif quote == '"':
            if c == '"':
                quote = ""
        elif c in "'\"":
            quote = c
        elif c == "$" and command[i + 1:i + 2] == "{":
            i = _closing(command, i + 1)[0]
        elif c == "{":
            end, listed = _closing(command, i)
            if listed:
                return True
            i = end if end > i else i
        i += 1
    return False


def _closing(command: str, start: int) -> tuple[int, bool]:
    """The index of the ``}`` matching the ``{`` at ``start`` (the end of ``command`` when none
    does), and whether an unquoted comma or ``..`` lies between them."""
    depth, i, quote, listed = 0, start, "", False
    while i < len(command):
        c = command[i]
        if quote == "'":
            if c == "'":
                quote = ""
        elif c == "\\":
            i += 1
        elif quote == '"':
            if c == '"':
                quote = ""
        elif c in "'\"":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i, listed
        elif c == "," or command.startswith("..", i):
            listed = True
        i += 1
    return len(command), listed


def _program_words(words: list[str]) -> list[str] | None:
    """``words`` from the program a simple command runs, behind the plain wrappers the preset's
    allows see through (time, nice, command ...); None when an assignment or a builtin that sets
    variables is met on the way, [] when nothing is left to run."""
    from brindle.permissions import _unwrapped

    while words:
        if words[0] == "!":
            words = words[1:]
            continue
        if _ASSIGNMENT.match(words[0]) or os.path.basename(words[0]) in _SETTERS:
            return None
        if words[0] == "set" and not _plain_set(words[1:]):
            return None
        inner = _unwrapped(words)
        if inner is None:
            return words
        words = inner
    return words


def _plain_set(args: list[str]) -> bool:
    """Whether ``set args`` only turns on or off options that assign and export nothing."""
    i = 0
    while i < len(args):
        flags = _SET_FLAGS.fullmatch(args[i])
        if not flags:
            return False
        i += 1
        if flags.group(1):    # -o (or a cluster ending in it): the option name is the next word
            if i >= len(args) or args[i] not in _SET_OPTIONS:
                return False
            i += 1
    return True


def _inside(word: str, cwd: str, root: str) -> bool:
    """Whether the path ``word`` names from ``cwd`` is in the worktree ``root``, through links,
    and not under its .git."""
    if not root or any(c in word for c in "$`"):
        return False
    real = os.path.realpath(os.path.join(cwd, os.path.expanduser(word)))
    if real != root and not real.startswith(root.rstrip(os.sep) + os.sep):
        return False
    return ".git" not in Path(os.path.relpath(real, root)).parts


def _inside_folder(word: str, cwd: str, root: str) -> bool:
    if word.startswith(("-", "~")) or any(c in word for c in "*?["):
        return False
    return _inside(word, cwd, root) and os.path.isdir(os.path.join(cwd, word))


def _git_refusal(args: list[str], cwd: str, root: str) -> str | None:
    """What a git command's arguments (after "git") do that the preset refuses, or None."""
    while args and args[0].startswith("-"):
        if args[0] not in _GIT_SAFE_GLOBALS:
            return GIT_GLOBAL
        args = args[1:]
    messages, i, ended = bool(args) and args[0] in _MESSAGE_COMMANDS, 1, False
    while i < len(args):
        arg = args[i]
        i += 1
        if ended or arg == "-" or not arg.startswith("-"):
            value = arg
        elif arg == "--":
            ended = True
            continue
        elif arg.startswith("--"):
            name, _eq, value = arg.partition("=")
            if messages and name == "--message":
                i += 0 if _eq else 1    # the message, attached or the next word, is no path
                continue
        else:
            read = _short_value(arg, args[0])
            if read is None:
                return CLUSTER
            value, letter = read
            if messages and letter == "m":
                i += 0 if value else 1    # the message, attached or the next word, is no path
                continue
        # Every word may be a file git reads (a ref named like a link out is refused too). A value
        # in the next word is checked as that word.
        if value and not _names_inside(value, cwd, root):
            return OUTSIDE
    return None


def _short_value(arg: str, sub: str) -> tuple[str, str] | None:
    """The value attached to a short-option cluster of git ``sub`` (-aFfile: "file") and the option
    letter it belongs to, read by the subcommand's own table (_GIT_SHORT): ("", "") when nothing is
    attached. None when a letter that is neither a flag nor a value option of ``sub`` has more after
    it, so the value's start can't be known."""
    if arg[1:].isdigit():    # git log -5
        return "", ""
    flags, values = _GIT_SHORT.get(sub, ("", ""))
    for k, letter in enumerate(arg[1:], 1):
        if letter in flags:
            continue
        rest = arg[k + 1:]
        if letter in values or not rest:
            return rest, letter
        return None
    return "", ""


def _names_inside(word: str, cwd: str, root: str) -> bool:
    """Whether every name ``word`` stands for once the shell expands it in ``cwd`` (itself, a
    leading ~ expanded, and each match of a pattern in it) is in the worktree, through links.
    A pattern that can't be listed exactly (a POSIX class, too many entries) is not."""
    from brindle.permissions import _bounded_glob

    if any(m in word for m in ("[:", "[=", "[.")):
        return False
    names = [word]
    if any(c in word for c in "*?["):
        found = _bounded_glob(os.path.expanduser(word), cwd)
        if found is None:
            return False
        names += found
    return all(_inside(name, cwd, root) for name in names)
