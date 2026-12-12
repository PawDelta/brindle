#!/usr/bin/env python3
"""Fail on a POSIX-only import or name that src/ or tests/ uses unguarded, and on
a call that skips the helper brindle has for Windows.

Windows has no ``fcntl``, ``os.getuid`` or ``signal.SIGHUP``: an unguarded one
fails there, and at the top of a test file it stops the whole file from being
imported. This reads the source with ``ast`` and imports none of it.

Run ``uv run python scripts/check_posix_only.py``. Flagged:

* importing a module in MODULES;
* ``os.NAME`` or ``signal.NAME`` (or ``from os import NAME``) for a name in
  NAMES;
* in scripts/ too, a name in HELPERS (``os.kill``, ``fcntl.flock``) outside the
  helper module that wraps it;
* in scripts/ too, one of the SHIMS named bare in a literal command given to a
  ``subprocess`` or ``spawn`` starter (without ``shell=True``): on Windows these
  are often ``.cmd`` files, which a bare name doesn't start. A command held in
  a variable isn't seen. A bare tmux pane id is not checked: it is a runtime
  value. A private file made by ``chmod`` is check_private_files.py's.

A use is fine when the script can see that it never runs on Windows:

* it is in the branch of an ``if`` (statement, ``x if c else y``, ``and``/``or``,
  ``while``) that excludes Windows, testing ``pidctl.WINDOWS``, ``sys.platform``,
  ``os.name``, or a module-level name assigned from one of those; the other
  branch is not guarded;
* it follows, in the same block, an ``if`` whose Windows side returns, raises,
  continues, breaks, exits or skips;
* it is in a test or class marked ``@pytest.mark.skipif`` on such a condition (a
  module-level ``pytestmark`` doesn't count: the module is still imported);
* the condition is ``hasattr(os, "NAME")`` or ``hasattr(signal, "NAME")``, which
  guards that one name;
* an import (only an import) is in a ``try`` that catches ImportError or
  ModuleNotFoundError.

A function that is only *called* under such a guard is NOT enough: nothing here
follows calls. Mark it instead, with the reason it never runs on Windows::

    def _reap(pid):  # posix-only: only the tmux backend calls this
        os.killpg(pid, signal.SIGKILL)

``# posix-only: <reason>`` on a ``def`` or ``class`` line covers its body; on the
line of a use, that line. The reason is required.

scripts/posix_only_known.txt lists the uses that already exist, one ``path:name``
line per use. A use that isn't listed fails, and so does a line that no longer
matches a use, so the list only shrinks: delete the line when you fix its use.
``--write-known`` generates the file.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
import io
from pathlib import Path
import re
import tokenize
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
KNOWN = "scripts/posix_only_known.txt"
SCANNED = ("src", "tests")
SCRIPTS = "scripts"     # checked for HELPERS and SHIMS only

# What goes through a helper module: that module, and what to call instead.
HELPERS = {
    "os.kill": ("src/brindle/pidctl.py",
                "brindle.pidctl: exists/probe to test a process (signal 0 is Ctrl-C on Windows), "
                "terminate/kill/kill_tree to end one"),
    "fcntl.flock": ("src/brindle/filelock.py", "brindle.filelock: locked(path) or held(file)"),
}
SHIMS = frozenset("npm npx pnpm yarn claude codex gemini opencode gcloud az".split())
BARE = "bare "
SHIM_HELP = ("resolve the program's full path first (shutil.which, which follows PATHEXT) "
             "and pass that to brindle.spawn")
STARTERS = {"subprocess": frozenset("run Popen call check_call check_output".split()),
            "spawn": frozenset("start read action detach".split())}

# Modules that CPython on Windows doesn't have.
MODULES = frozenset("fcntl termios pty tty resource pwd grp syslog curses _curses".split())

# The names typeshed (stdlib/os/__init__.pyi and stdlib/signal.pyi, which follow
# CPython's "Availability" notes) defines on no Windows, or not on every Python
# this project supports (3.11 up: fchmod, lchmod, get_blocking, set_blocking).
# It covers each ``os`` and ``signal`` failure in scripts/windows/suite-triage.json
# and what pidctl.py (killpg, SIGKILL) and private_file.py (fchmod) wrap.
_OS = """
CLD_CONTINUED CLD_DUMPED CLD_EXITED CLD_KILLED CLD_STOPPED CLD_TRAPPED
EX_CANTCREAT EX_CONFIG EX_DATAERR EX_IOERR EX_NOHOST EX_NOINPUT EX_NOPERM
EX_NOUSER EX_OSERR EX_OSFILE EX_PROTOCOL EX_SOFTWARE EX_TEMPFAIL EX_UNAVAILABLE
EX_USAGE F_LOCK F_TEST F_TLOCK F_ULOCK NGROUPS_MAX NODEV O_ACCMODE O_ASYNC
O_CLOEXEC O_DIRECTORY O_DSYNC O_EXEC O_EXLOCK O_FSYNC O_NDELAY O_NOCTTY
O_NOFOLLOW O_NONBLOCK O_SEARCH O_SHLOCK O_SYNC POSIX_SPAWN_CLOSE
POSIX_SPAWN_DUP2 POSIX_SPAWN_OPEN PRIO_PGRP PRIO_PROCESS PRIO_USER P_ALL P_PGID
P_PID RTLD_GLOBAL RTLD_LAZY RTLD_LOCAL RTLD_NODELETE RTLD_NOLOAD RTLD_NOW
SCHED_FIFO SCHED_OTHER SCHED_RR SEEK_DATA SEEK_HOLE ST_NOSUID ST_RDONLY
WCONTINUED WCOREDUMP WEXITED WEXITSTATUS WIFCONTINUED WIFEXITED WIFSIGNALED
WIFSTOPPED WNOHANG WNOWAIT WSTOPPED WSTOPSIG WTERMSIG WUNTRACED chflags chown
chroot confstr confstr_names ctermid environb fchdir fchmod fchown fork forkpty
fpathconf fstatvfs fwalk get_blocking getegid getenvb geteuid getgid
getgrouplist getgroups getloadavg getpgid getpgrp getpriority getsid getuid
grantpt initgroups killpg lchflags lchmod lchown lockf login_tty major makedev
minor mkfifo mknod nice openpty pathconf pathconf_names posix_openpt posix_spawn
posix_spawnp pread preadv ptsname pwrite pwritev readv register_at_fork
sched_get_priority_max sched_get_priority_min sched_yield sendfile set_blocking
setegid seteuid setgid setgroups setpgid setpgrp setpriority setregid setreuid
setsid setuid spawnlp spawnlpe spawnvp spawnvpe statvfs sync sysconf
sysconf_names tcgetpgrp tcsetpgrp ttyname uname unlockpt wait wait3 wait4 waitid
waitid_result writev
POSIX_FADV_DONTNEED POSIX_FADV_NOREUSE POSIX_FADV_NORMAL POSIX_FADV_RANDOM
POSIX_FADV_SEQUENTIAL POSIX_FADV_WILLNEED RWF_DSYNC RWF_HIPRI RWF_NOWAIT
RWF_SYNC ST_APPEND ST_MANDLOCK ST_NOATIME ST_NODEV ST_NODIRATIME ST_NOEXEC
ST_RELATIME ST_SYNCHRONOUS ST_WRITE fdatasync getresgid getresuid pipe2
posix_fadvise posix_fallocate sched_getaffinity sched_getparam
sched_getscheduler sched_param sched_rr_get_interval sched_setaffinity
sched_setparam sched_setscheduler setresgid setresuid
PRIO_DARWIN_BG PRIO_DARWIN_NONUI PRIO_DARWIN_PROCESS PRIO_DARWIN_THREAD
O_EVTONLY O_NOFOLLOW_ANY O_SYMLINK
GRND_NONBLOCK GRND_RANDOM MFD_ALLOW_SEALING MFD_CLOEXEC MFD_HUGETLB
O_DIRECT O_LARGEFILE O_NOATIME O_PATH O_RSYNC O_TMPFILE P_PIDFD RTLD_DEEPBIND
SCHED_BATCH SCHED_IDLE SCHED_RESET_ON_FORK XATTR_CREATE XATTR_REPLACE
XATTR_SIZE_MAX copy_file_range getrandom getxattr listxattr memfd_create
pidfd_open removexattr setxattr SCHED_DEADLINE SCHED_NORMAL CLONE_FILES
CLONE_FS CLONE_NEWCGROUP CLONE_NEWIPC CLONE_NEWNET CLONE_NEWNS CLONE_NEWPID
CLONE_NEWTIME CLONE_NEWUSER CLONE_NEWUTS CLONE_SIGHAND CLONE_SYSVSEM
CLONE_THREAD CLONE_VM setns unshare PIDFD_NONBLOCK EFD_CLOEXEC EFD_NONBLOCK
EFD_SEMAPHORE RWF_APPEND SPLICE_F_MORE SPLICE_F_MOVE SPLICE_F_NONBLOCK eventfd
eventfd_read eventfd_write splice POSIX_SPAWN_CLOSEFROM TFD_CLOEXEC TFD_NONBLOCK
TFD_TIMER_ABSTIME TFD_TIMER_CANCEL_ON_SET timerfd_create timerfd_gettime
timerfd_gettime_ns timerfd_settime timerfd_settime_ns
"""
_SIGNAL = """
SIGALRM SIGBUS SIGCHLD SIGCLD SIGCONT SIGEMT SIGHUP SIGINFO SIGIO SIGIOT SIGKILL
SIGPIPE SIGPOLL SIGPROF SIGPWR SIGQUIT SIGRTMAX SIGRTMIN SIGSTKFLT SIGSTOP
SIGSYS SIGTRAP SIGTSTP SIGTTIN SIGTTOU SIGURG SIGUSR1 SIGUSR2 SIGVTALRM SIGWINCH
SIGXCPU SIGXFSZ ITIMER_PROF ITIMER_REAL ITIMER_VIRTUAL ItimerError SIG_BLOCK
SIG_UNBLOCK SIG_SETMASK Sigmasks alarm getitimer pause pthread_kill
pthread_sigmask setitimer siginterrupt sigpending sigwait sigtimedwait
sigwaitinfo struct_siginfo pidfd_send_signal
"""
NAMES = {"os": frozenset(_OS.split()), "signal": frozenset(_SIGNAL.split())}

MARKER = re.compile(r"#\s*posix-only:\s*\S")
EVERY = "*"     # a fact: not on Windows, so every name is there
NOTHING: frozenset[str] = frozenset()
POSIX = frozenset({EVERY})
EXITS = frozenset({"sys.exit", "os._exit", "pytest.skip", "pytest.exit", "pytest.fail", "pytest.xfail"})


class Use(NamedTuple):
    path: str
    line: int
    name: str

    @property
    def key(self) -> str:
        return f"{self.path}:{self.name}"


def dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{dotted(node.value)}.{node.attr}"
    return ""


def _either(a: frozenset[str], b: frozenset[str]) -> frozenset[str]:
    """What holds whichever of ``a`` and ``b`` is the case."""
    return (a & b) | (b if EVERY in a else NOTHING) | (a if EVERY in b else NOTHING)


def facts(test: ast.AST, aliases: dict[str, ast.AST]) -> tuple[frozenset[str], frozenset[str]]:
    """What is known when ``test`` is true, and when it is false."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        true, false = facts(test.operand, aliases)
        return false, true
    if isinstance(test, ast.BoolOp):
        parts = [facts(value, aliases) for value in test.values]
        true, false = parts[0]
        for t, f in parts[1:]:
            if isinstance(test.op, ast.And):
                true, false = true | t, _either(false, f)
            else:
                true, false = _either(true, t), false | f
        return true, false
    name = dotted(test)
    if name == "pidctl.WINDOWS" or name.endswith(".pidctl.WINDOWS") or name == "brindle.pidctl.WINDOWS":
        return NOTHING, POSIX
    if name in aliases:
        return facts(aliases[name], {k: v for k, v in aliases.items() if k != name})
    if isinstance(test, ast.Compare) and len(test.ops) == 1:
        left, op, right = test.left, test.ops[0], test.comparators[0]
        if dotted(right) in ("sys.platform", "os.name"):
            left, right = right, left
        if dotted(left) not in ("sys.platform", "os.name"):
            return NOTHING, NOTHING
        values = right.elts if isinstance(right, (ast.Tuple, ast.List, ast.Set)) else [right]
        strings = [v.value for v in values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
        if not strings or len(strings) != len(values):
            return NOTHING, NOTHING
        true, false = _platform(strings)
        return (false, true) if isinstance(op, (ast.NotEq, ast.NotIn)) else (true, false)
    if isinstance(test, ast.Call):
        func = dotted(test.func)
        if func in ("sys.platform.startswith", "os.name.startswith") and test.args:
            arg = test.args[0]
            values = arg.elts if isinstance(arg, ast.Tuple) else [arg]
            return _platform([v.value for v in values if isinstance(v, ast.Constant)])
        if func == "hasattr" and len(test.args) == 2 and isinstance(test.args[1], ast.Constant):
            return frozenset({f"{dotted(test.args[0])}.{test.args[1].value}"}), NOTHING
    return NOTHING, NOTHING


def _platform(values: list[str]) -> tuple[frozenset[str], frozenset[str]]:
    """``facts`` of "the platform is one of ``values``"."""
    if any(v == "nt" or v.startswith("win") for v in values):
        return NOTHING, POSIX          # false rules Windows out
    return (POSIX, NOTHING) if values else (NOTHING, NOTHING)


def _exits(block: list[ast.stmt]) -> bool:
    """Whether control never runs off the end of ``block``."""
    if not block:
        return False
    last = block[-1]
    if isinstance(last, (ast.Return, ast.Raise, ast.Continue, ast.Break)):
        return True
    if isinstance(last, ast.Expr) and isinstance(last.value, ast.Call):
        return dotted(last.value.func) in EXITS
    return isinstance(last, ast.If) and _exits(last.body) and _exits(last.orelse)


class Scanner:
    def __init__(self, source: str, path: str) -> None:
        self.path = path
        self.uses: list[Use] = []
        self.marked = {token.start[0] for token in tokenize.generate_tokens(io.StringIO(source).readline)
                       if token.type == tokenize.COMMENT and MARKER.search(token.string)}
        tree = ast.parse(source, filename=path)
        self.modules: dict[str, str] = {}     # the name bound here: "os", "signal", "fcntl", ...
        self.starters: dict[str, str] = {}    # the name bound here: the starter it is
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in {*NAMES, "fcntl", "subprocess"} and (alias.asname is None or alias.name == top):
                        self.modules[alias.asname or top] = top
            elif isinstance(node, ast.ImportFrom):
                if node.module in (None, "brindle"):
                    self.modules.update((a.asname or a.name, "spawn") for a in node.names if a.name == "spawn")
                module = (node.module or "").removeprefix("brindle.")
                for alias in node.names:
                    if alias.name in STARTERS.get(module, ()):
                        self.starters[alias.asname or alias.name] = alias.name
        self.aliases: dict[str, ast.AST] = {}
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                if any(facts(node.value, self.aliases)):
                    self.aliases[node.targets[0].id] = node.value
            elif isinstance(node, ast.ImportFrom) and node.module == ("pidctl" if node.level else "brindle.pidctl"):
                for alias in node.names:
                    if alias.name == "WINDOWS":
                        self.aliases[alias.asname or alias.name] = ast.parse("pidctl.WINDOWS", mode="eval").body
        self.block(tree.body, NOTHING, False)

    def use(self, name: str, known: frozenset[str], *lines: int) -> None:
        if HELPERS.get(name, ("",))[0] == self.path:
            return
        if EVERY not in known and name not in known and not self.marked.intersection(lines):
            self.uses.append(Use(self.path, lines[0], name))

    def command(self, node: ast.Call, known: frozenset[str]) -> None:
        """Flag a starter given one of the SHIMS by its bare name."""
        func = node.func
        if isinstance(func, ast.Name):
            starts = func.id in self.starters
        else:
            starts = (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
                      and func.attr in STARTERS.get(self.modules.get(func.value.id, ""), ()))
        argv = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "args"), None)
        shell = any(k.arg == "shell" and isinstance(k.value, ast.Constant) and k.value.value for k in node.keywords)
        if not starts or shell or not isinstance(argv, (ast.List, ast.Tuple)) or not argv.elts:
            return
        program = argv.elts[0]
        if isinstance(program, ast.Constant) and program.value in SHIMS:
            self.use(f"{BARE}{program.value}", known, node.lineno, argv.lineno)

    def block(self, statements: list[ast.stmt], known: frozenset[str], import_guard: bool) -> None:
        for statement in statements:
            self.visit(statement, known, import_guard)
            known = known | self.after(statement)

    def after(self, statement: ast.stmt) -> frozenset[str]:
        """What is known once ``statement`` has run off its end."""
        if not isinstance(statement, ast.If):
            return NOTHING
        true, false = facts(statement.test, self.aliases)
        body, orelse = _exits(statement.body), _exits(statement.orelse)
        if body == orelse:
            return NOTHING
        known, rest = (false, statement.orelse) if body else (true, statement.body)
        for inner in rest:
            known = known | self.after(inner)
        return known

    def visit(self, node: ast.AST, known: frozenset[str], import_guard: bool) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            self.definition(node, known)
        elif isinstance(node, (ast.If, ast.IfExp, ast.While)):
            true, false = facts(node.test, self.aliases)
            self.visit(node.test, known, import_guard)
            for branch, more in ((node.body, true), (node.orelse, false)):
                if isinstance(branch, list):
                    self.block(branch, known | more, import_guard)
                else:
                    self.visit(branch, known | more, import_guard)
        elif isinstance(node, ast.BoolOp):
            for value in node.values:
                self.visit(value, known, import_guard)
                known = known | facts(value, self.aliases)[0 if isinstance(node.op, ast.And) else 1]
        elif isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            caught = {dotted(name) for handler in node.handlers if handler.type
                      for name in (handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type])}
            self.block(node.body, known, import_guard or bool(caught & {"ImportError", "ModuleNotFoundError"}))
            for handler in node.handlers:
                self.block(handler.body, known, import_guard)
            self.block(node.orelse, known, import_guard)
            self.block(node.finalbody, known, import_guard)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in MODULES and not import_guard:
                    self.use(top, known, alias.lineno, node.lineno)
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if node.level:
                return
            if top in MODULES and not import_guard:
                self.use(top, known, node.lineno)
            for alias in node.names:
                if (alias.name in NAMES.get(top, ()) or f"{top}.{alias.name}" in HELPERS) and not import_guard:
                    self.use(f"{top}.{alias.name}", known, alias.lineno, node.lineno)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            module = self.modules.get(node.value.id)
            if module and (node.attr in NAMES.get(module, ()) or f"{module}.{node.attr}" in HELPERS):
                self.use(f"{module}.{node.attr}", known, node.lineno, node.end_lineno or node.lineno)
        else:
            if isinstance(node, ast.Call):
                self.command(node, known)
            for _, value in ast.iter_fields(node):
                if isinstance(value, list) and value and isinstance(value[0], ast.stmt):
                    self.block(value, known, import_guard)
                    continue
                for child in value if isinstance(value, list) else [value]:
                    if isinstance(child, ast.AST):
                        self.visit(child, known, import_guard)

    def definition(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
                   known: frozenset[str]) -> None:
        # Decorators, defaults and bases run where the definition is.
        outside = [*node.decorator_list]
        if isinstance(node, ast.ClassDef):
            outside += [*node.bases, *node.keywords]
        else:
            outside += [node.args, *([node.returns] if node.returns else [])]
        for child in outside:
            self.visit(child, known, False)
        for decorator in node.decorator_list:
            if isinstance(decorator, ast.Call) and dotted(decorator.func).endswith("mark.skipif") and decorator.args:
                known = known | facts(decorator.args[0], self.aliases)[1]
        if node.lineno not in self.marked:
            self.block(node.body, known, False)


def scan(source: str, path: str = "<source>") -> list[Use]:
    """The unguarded POSIX-only uses in one module's source."""
    return sorted(Scanner(source, path).uses)


def helper(name: str) -> str:
    """What to call instead of ``name``, if a helper does it."""
    if name.startswith(BARE):
        return SHIM_HELP
    return f"use {HELPERS[name][1]}" if name in HELPERS else ""


def find(root: Path) -> list[Use]:
    uses = []
    for folder in (*SCANNED, SCRIPTS):
        for path in sorted((root / folder).rglob("*.py")):
            found = scan(path.read_text(encoding="utf-8-sig"), path.relative_to(root).as_posix())
            uses.extend(u for u in found if folder != SCRIPTS or helper(u.name))
    return uses


def worklist(uses: list[Use]) -> str:
    lines = [f"{len(uses)} unguarded POSIX-only use(s)"]
    for title, counts in (("name", Counter(u.name for u in uses)), ("file", Counter(u.path for u in uses))):
        lines.append(f"\nBy {title}:")
        lines += [f"{count:5}  {item}" for item, count in sorted(counts.items(), key=lambda c: (-c[1], c[0]))]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--write-known", action="store_true", help=f"write {KNOWN} from the uses there are now")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        uses = find(root)
    except (SyntaxError, UnicodeDecodeError, tokenize.TokenError) as error:
        print(f"POSIX-only: can't read the source: {error}")
        return 1
    known_path = root / KNOWN
    if args.write_known:
        known_path.write_text("".join(f"{key}\n" for key in sorted(u.key for u in uses)),
                              encoding="utf-8", newline="\n")
        print(worklist(uses))
        return 0
    text = known_path.read_text(encoding="utf-8") if known_path.exists() else ""
    known = Counter(line.strip() for line in text.splitlines() if line.strip())
    found = Counter(u.key for u in uses)
    new, stale = found - known, known - found
    for key in sorted(new):
        where = ", ".join(str(u.line) for u in uses if u.key == key)
        print(f"NEW {key}: {found[key]} use(s) at line {where}; {known[key]} known")
        if advice := helper(key.rpartition(":")[2]):
            print(f"    {advice}")
    for key in sorted(stale.elements()):
        print(f"STALE {key}: no longer matches a use; delete one such line from {KNOWN}")
    if new:
        print("\nGuard each new use (if on pidctl.WINDOWS / sys.platform / os.name, or try/except ImportError "
              "around an import).\nA function only called under a guard is NOT enough, as calls aren't followed: "
              "put '# posix-only: <reason>' on its def line.\nSee scripts/check_posix_only.py for every accepted form.")
    if new or stale:
        print()
    print(worklist(uses))
    return int(bool(new or stale))


if __name__ == "__main__":
    raise SystemExit(main())
