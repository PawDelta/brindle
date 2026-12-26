#!/usr/bin/env python3
"""Does a tmux-compatible binary support the tmux that brindle uses?

    python scripts/tmux_conformance.py [--tmux BINARY] [--json REPORT]
                                       [--start-dir-mode {flag,wrapper}]

Without ``--tmux`` it checks the multiplexer brindle itself runs here (tmux;
psmux on Windows; BRINDLE_TMUX_BIN names another). On Windows a failing case
that scripts/windows/conformance.json resolves (worked around, or the feature is
off there) is reported as KNOWN and doesn't fail the run. ``--tmux`` checks the
binary it names, every failure counting.

Each case runs the commands brindle runs (src/brindle/tmux.py, daemon/pty_view.py,
doctor.py, sidebar_logo.py), with the same flags, and checks what they printed or
did. Everything happens on private servers (``-L``), killed at the end. As
brindle does, it passes no ``-f``: those servers read your tmux config, so a
surprising failure is worth a second run without one. Standard library only, and
with ``--tmux`` no import of brindle: it must run where brindle doesn't yet.

``--start-dir-mode wrapper`` is for a binary whose ``-c <start-directory>`` is
broken: instead of ``-c DIR``, cases start the pane's program through a small
Python wrapper that changes to DIR first (where a case starts the default shell,
it runs the tmux command from DIR; a command-less respawn-pane gets DIR through
``-e``, which the wrapper reads). The case that tests ``-c`` itself passes the
flag in both modes. Each case belongs to a group, summarised at the end.
Exits 0 only if every case passes (or is KNOWN), 1 if any fails, 2 if the binary
isn't found or can't be run (or ``-L`` doesn't give it a private server).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid

WINDOWS = os.name == "nt"
COMMAND_SECONDS = 20.0     # one tmux command
WAIT_SECONDS = 15.0        # for something to show up
POLL_SECONDS = 0.05

# --start-dir-mode wrapper: ``python -c WRAPPER DIR ARGV...`` runs ARGV in DIR
# (or in the directory the variable names), argv untouched, exit status kept. One
# line, so #{pane_start_command} stays one line.
START_DIR_VAR = "CONF_START_DIR"
WRAPPER = (f"import os,subprocess,sys;a=sys.argv[2:];os.chdir(os.environ.pop('{START_DIR_VAR}',sys.argv[1]));"
           "sys.exit(subprocess.call(a)) if os.name=='nt' else os.execvp(a[0],a)")

# The program every pane runs (see Server.pane): one script, a mode per behaviour,
# so no pane command needs a shell, quoting, or anything but this Python.
HELPER = r'''
import os, subprocess, sys, threading

if os.name == "nt":
    import ctypes
    kernel32 = ctypes.windll.kernel32
    kernel32.GetStdHandle.restype = ctypes.c_void_p
    # escape sequences in what a pane writes are processed
    kernel32.SetConsoleMode(ctypes.c_void_p(kernel32.GetStdHandle(-11)), 0x0007)

def say(text):
    sys.stdout.write(text + "\n")
    sys.stdout.flush()

def hold():
    threading.Event().wait()

def raw():
    """Unprocessed input: a function that reads the next bytes typed."""
    if os.name == "nt":
        handle = ctypes.c_void_p(kernel32.GetStdHandle(-10))
        kernel32.SetConsoleMode(handle, 0x0200)     # VT input; no line or echo input
        def read():
            buf, n = ctypes.create_unicode_buffer(2), ctypes.c_ulong()
            if not kernel32.ReadConsoleW(handle, buf, 1, ctypes.byref(n), None):
                sys.exit("ReadConsoleW failed")
            return buf.value[:n.value].encode("utf-8", "surrogatepass")
        return read
    import termios, tty
    tty.setraw(sys.stdin.fileno())
    attrs = termios.tcgetattr(sys.stdin.fileno())
    attrs[1] |= termios.OPOST
    termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, attrs)
    return lambda: os.read(sys.stdin.fileno(), 1)

mode, args = sys.argv[1], sys.argv[2:]
if mode == "say":
    for a in args:
        say(a)
    hold()
elif mode == "info":
    say("PID=%d PPID=%d" % (os.getpid(), os.getppid()))
    say("CWD=" + os.path.basename(os.getcwd()))
    for name in args:
        say("%s=%s" % (name, os.environ.get(name, "<unset>")))
    hold()
elif mode == "argv":
    for i, a in enumerate(args):
        say("ARG%d=[%s]" % (i, a))
    hold()
elif mode == "die":
    import signal
    os.kill(os.getpid(), signal.SIGTERM)
    hold()
elif mode == "wait-then-exit":
    # say where and with what it runs, then exit with args[1] once the tmux
    # wait-for channel args[0] is signalled
    say("CWD=" + os.path.basename(os.getcwd()))
    say("CONF_BACK=" + os.environ.get("CONF_BACK", "<unset>"))
    subprocess.call(args[2:] + ["wait-for", args[0]])
    sys.exit(int(args[1]))
elif mode == "late-line":
    # read nothing until the file args[0] exists, then one line, as typed: no
    # termios call, which could throw away what was typed before this
    pause = threading.Event()
    while not os.path.exists(args[0]):
        pause.wait(0.05)
    say("GOT=[%s]" % sys.stdin.readline().rstrip("\r\n"))
    hold()
elif mode == "gate":
    say("GATE-CLOSED")
    code = subprocess.call(args[1:] + ["wait-for", args[0]])
    say("GATE-OPEN %d" % code)
    hold()
elif mode == "tag-self":
    code = subprocess.call(args[2:] + ["set-option", "-p", "-t", os.environ.get("TMUX_PANE", ""),
                                       args[0], args[1]])
    say("TAGGED %d" % code)
    hold()
elif mode == "keys":
    # print every byte typed, in hex: three columns a byte, so none wraps mid-way
    read = raw()
    if args and args[0] == "bracketed":
        sys.stdout.write("\x1b[?2004h")
    say("READY")
    while True:
        sys.stdout.write("".join("%02x " % b for b in read()))
        sys.stdout.flush()
elif mode == "wrap":
    say("W" * int(args[0]) + "END")
    hold()
elif mode == "colour":
    say("\x1b[31mREDTEXT\x1b[0m plain")
    hold()
elif mode == "scroll":
    for i in range(int(args[0])):
        say("line-%03d" % i)
    hold()
elif mode == "client":
    # a real tmux client in this pane, on another server
    os.environ.pop("TMUX", None)
    os.environ.pop("TMUX_PANE", None)
    os.environ["TERM"] = "xterm-256color"
    code = subprocess.call(args)
    say("CLIENT-EXIT %d" % code)
    hold()
else:
    say("unknown mode " + mode)
    sys.exit(2)
'''


class Failed(AssertionError):
    pass


def show(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv) if WINDOWS else " ".join(
        a if re.fullmatch(r"[\w@%+=:,./-]+", a) else "'" + a.replace("'", "'\\''") + "'" for a in argv)


class Server:
    """One private tmux server, and a record of the commands a case ran on it."""

    def __init__(self, binary: str, workdir: str, log: list[tuple[str, str]], start_dir_mode: str = "flag") -> None:
        self.binary = binary
        self.start_dir_mode = start_dir_mode
        self.name = f"conform-{uuid.uuid4().hex[:8]}"
        self.dir = workdir
        self.helper = os.path.join(workdir, "pane_helper.py")
        self.log = log
        self.socket = ""

    def argv(self, *args: str) -> list[str]:
        return [self.binary, "-u", "-L", self.name, *args]

    def env(self) -> dict[str, str]:
        return {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}

    def run(self, *args: str, input: str | None = None, cwd: str | None = None) -> subprocess.CompletedProcess:
        argv = self.argv(*args)
        # Output to files, not pipes: a server started by this command may keep its
        # handles open, and reading a pipe would then never end. (That brindle's own
        # pipes do end is a case of its own.)
        with tempfile.TemporaryFile(dir=self.dir) as out, tempfile.TemporaryFile(dir=self.dir) as err:
            feed = {"stdin": subprocess.DEVNULL} if input is None else {"input": input.encode("utf-8")}
            try:
                code = subprocess.run(argv, stdout=out, stderr=err, env=self.env(), cwd=cwd, timeout=COMMAND_SECONDS,
                                      **feed).returncode
            except subprocess.TimeoutExpired:
                self.log.append((show(argv), "no answer: the command hung"))
                raise Failed(f"hung for {COMMAND_SECONDS:g}s") from None
            out.seek(0)
            err.seek(0)
            proc = subprocess.CompletedProcess(argv, code, out.read().decode("utf-8", "replace").replace("\r\n", "\n"),
                                               err.read().decode("utf-8", "replace").replace("\r\n", "\n"))
        self.log.append((show(argv), f"exit {code}\n{proc.stdout}{proc.stderr}".strip()))
        return proc

    def ok(self, *args: str, input: str | None = None, cwd: str | None = None) -> str:
        """Run, requiring exit 0; stdout without its trailing newline."""
        proc = self.run(*args, input=input, cwd=cwd)
        check(proc.returncode == 0, f"exit {proc.returncode}: {proc.stderr.strip()}")
        return proc.stdout.rstrip("\n")

    def fails(self, *args: str) -> subprocess.CompletedProcess:
        proc = self.run(*args)
        check(proc.returncode != 0, "exited 0, but brindle relies on a nonzero exit here")
        return proc

    def display(self, target: str, fmt: str) -> str:
        return self.ok("display-message", "-p", "-t", target, fmt)

    def pane(self, mode: str, *args: str) -> list[str]:
        """The argv of a pane running the helper's ``mode``."""
        return [sys.executable, "-u", "-X", "utf8", self.helper, mode, *args]

    def program(self, directory: str, command: list[str]) -> list[str]:
        """The argv to give tmux so that ``command`` runs in ``directory``."""
        if self.start_dir_mode == "flag":
            return list(command)
        return [sys.executable, "-I", "-c", WRAPPER, directory, *command]

    def start_in(self, directory: str, command: list[str]) -> list[str]:
        """The end of a new-session / new-window / split-window / respawn-pane
        command line that runs ``command`` in ``directory``."""
        flag = ["-c", directory] if self.start_dir_mode == "flag" else []
        return [*flag, "--", *self.program(directory, command)]

    def session(self, name: str = "", *command: str, width: int = 120, height: int = 40) -> tuple[str, str]:
        """A detached session; (its name, its first pane's id)."""
        name = name or f"s{uuid.uuid4().hex[:6]}"
        self.ok("new-session", "-d", "-s", name, "-n", "shell", "-x", str(width), "-y", str(height),
                *self.start_in(self.dir, list(command) or self.pane("say", "idle")))
        self.socket = self.run("display-message", "-p", "#{socket_path}").stdout.strip()
        return name, self.display(f"={name}:", "#{pane_id}")

    def window(self, session: str, name: str, *command: str) -> str:
        """new-window as brindle's: the new pane's id."""
        pane = self.ok("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"={session}:", "-n", name,
                       *self.start_in(self.dir, list(command) or self.pane("say", name)))
        check(bool(re.fullmatch(r"%\d+", pane)), f"new-window -P -F '#{{pane_id}}' printed {pane!r}")
        return pane

    def split(self, target: str, *command: str, flags: tuple[str, ...] = ("-h", "-b", "-l", "30")) -> str:
        pane = self.ok("split-window", "-d", *flags, "-P", "-F", "#{pane_id}", "-t", target,
                       *self.start_in(self.dir, list(command) or self.pane("say", "split")))
        check(bool(re.fullmatch(r"%\d+", pane)), f"split-window -P -F '#{{pane_id}}' printed {pane!r}")
        return pane

    def screen(self, pane: str, *flags: str) -> str:
        return self.run("capture-pane", "-p", *(flags or ("-J",)), "-t", pane, "-S", "-200").stdout

    def see(self, pane: str, text: str) -> str:
        """The pane's screen once it shows ``text``."""
        return until(lambda: (s := self.screen(pane)) and text in s and s, f"{text!r} in pane {pane}")

    def option(self, name: str, *scope: str) -> str:
        return self.run("show-options", *(scope or ("-g",)), "-q", "-v", name).stdout.strip()

    def check_with(self, *args: str) -> str:
        """A command brindle itself doesn't run, used only to see what one it does
        run did: a failure here says so."""
        proc = self.run(*args)
        check(proc.returncode == 0, f"the command under test was accepted, but {args[0]} (used only to check it; "
                                    f"brindle doesn't run it) failed: {proc.stderr.strip()}")
        return proc.stdout.rstrip("\n")

    def panes(self, target: str, fmt: str = "#{pane_id}") -> list[str]:
        return self.ok("list-panes", "-t", target, "-F", fmt).splitlines()

    def kill(self) -> None:
        log, self.log = self.log, []        # tidying up isn't part of the case's record
        try:
            self.socket = self.run("display-message", "-p", "#{socket_path}").stdout.strip() or self.socket
            self.run("kill-server")
        except (Failed, OSError):
            pass
        finally:
            self.log = log
        # tmux leaves a killed server's socket file behind; only ever remove our own
        if self.socket and os.path.basename(self.socket) == self.name:
            try:
                os.unlink(self.socket)
            except OSError:
                pass

    def shell_command(self, *args: str) -> str:
        """A tmux command on this server, as a line for run-shell / if-shell.
        Double quotes only: sh, cmd and PowerShell all read them (no ``$`` inside)."""
        binary = self.binary
        if WINDOWS:
            # PowerShell reads a quoted first word as a string, not a command: use the
            # bare name when the path has spaces and PATH finds the same file by it
            name = os.path.basename(binary)
            if " " in binary and os.path.normcase(shutil.which(name) or "") == os.path.normcase(binary):
                binary = name
            binary = binary.replace("\\", "/")
        if " " in binary:
            binary = f'"{binary}"'
        words = [a if re.fullmatch(r"[\w./:%-]+", a) else f'"{a}"' for a in args]
        return " ".join([binary, "-L", self.name, *words])


def check(condition: object, message: str) -> None:
    if not condition:
        raise Failed(message)


def equal(got: object, want: object, what: str) -> None:
    check(got == want, f"{what}: got {got!r}, wanted {want!r}")


def until(probe, what: str):
    """``probe``'s first truthy answer, polled until a deadline."""
    deadline = time.monotonic() + WAIT_SECONDS
    pause = threading.Event()
    while True:
        got = probe()
        if got:
            return got
        if time.monotonic() >= deadline:
            raise Failed(f"waited {WAIT_SECONDS:g}s for {what}")
        pause.wait(POLL_SECONDS)


CASES: list[tuple[str, str, object]] = []
GROUP = ""      # of the cases being defined; set by group()


def group(name: str) -> None:
    """The group of the cases that follow, in the report and its summary."""
    global GROUP
    GROUP = name


def case(name: str):
    def add(fn):
        CASES.append((name, GROUP, fn))
        return fn
    return add


def same_dir(got: str, want: str) -> bool:
    return bool(got) and os.path.normcase(os.path.realpath(got)) == os.path.normcase(os.path.realpath(want))


# --- sessions and environment --------------------------------------------------

group("create")


@case("commands return with piped stdout/stderr (as brindle captures them)")
def _(t: Server) -> None:
    name = "piped"
    for args in (("new-session", "-d", "-s", name, "--", *t.pane("say", "idle")),
                 ("new-window", "-d", "-t", f"={name}:", "--", *t.pane("say", "idle")),
                 ("list-sessions", "-F", "#{session_name}")):
        done: list[subprocess.CompletedProcess] = []
        thread = threading.Thread(daemon=True, target=lambda: done.append(
            subprocess.run(t.argv(*args), capture_output=True, env=t.env())))
        thread.start()
        thread.join(COMMAND_SECONDS)
        t.log.append((show(t.argv(*args)), "" if done else "never returned"))
        check(done, f"{args[0]} didn't return: the server holds on to the caller's pipes")
        equal(done[0].returncode, 0, f"{args[0]} exit code")
    equal(done[0].stdout.decode().strip(), name, "piped output")


@case("new-session -d -s -n -c -x -y -e (default shell in the first window)")
def _(t: Server) -> None:
    # no command to wrap: without -c, the directory is the one tmux is run from
    flag = t.start_dir_mode == "flag"
    t.ok("new-session", "-d", "-s", "brindle_a", "-n", "shell", *(("-c", t.dir) if flag else ()),
         "-x", "111", "-y", "33", "-e", "CONF_A=one two", "-e", "CONF_B=x=y", cwd=None if flag else t.dir)
    equal(t.display("=brindle_a:", "#{window_name} #{window_width} #{window_height}"), "shell 111 33",
          "name and size of the first window")
    equal(t.display("=brindle_a:", "#{pane_dead}"), "0", "the default shell is running")
    until(lambda: same_dir(t.display("=brindle_a:", "#{pane_current_path}"), t.dir), "-c's directory")
    pane = t.window("brindle_a", "env", *t.pane("info", "CONF_A", "CONF_B"))
    screen = t.see(pane, "CONF_B=")
    check("CONF_A=one two" in screen and "CONF_B=x=y" in screen, "-e variables didn't reach a later pane")


@case("has-session -t =name matches exactly")
def _(t: Server) -> None:
    t.session("brindle_exact")
    t.ok("has-session", "-t", "=brindle_exact")
    t.fails("has-session", "-t", "=brindle_exac")
    t.fails("has-session", "-t", "=brindle_missing")


group("start-dir")


@case("-c <start-directory> itself: new-session, new-window, split-window, respawn-pane (any --start-dir-mode)")
def _(t: Server) -> None:
    # none of these names holds another: an older respawn's output can't pass for a newer one's
    where, second, third = (os.path.join(t.dir, f"conform {n} start") for n in ("one", "two", "three"))
    for directory in (where, second, third):
        os.makedirs(directory, exist_ok=True)
    t.ok("new-session", "-d", "-s", "brindle_c", "-c", where, "--", *t.pane("info"))
    first = t.display("=brindle_c:", "#{pane_id}")
    window = t.ok("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=brindle_c:", "-c", where,
                  "--", *t.pane("info"))
    split = t.ok("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", first, "-c", where, "--", *t.pane("info"))
    for pane in (first, window, split):
        check("CWD=conform one start" in t.see(pane, "CWD="), f"-c not honoured in pane {pane}")
    t.ok("respawn-pane", "-k", "-t", first, "-c", second, "--", *t.pane("info"))
    t.see(first, "CWD=conform two start")
    t.ok("respawn-pane", "-k", "-t", first, "-c", third)       # no command: the previous one again
    t.see(first, "CWD=conform three start")


group("input")


@case("send-keys right after new-session -d are not lost")
def _(t: Server) -> None:
    ready = os.path.join(t.dir, f"ready-{t.name}")
    t.ok("new-session", "-d", "-s", "brindle_early", "--", *t.pane("late-line", ready))
    # nothing in between: the pane's program may not even have started
    t.ok("send-keys", "-t", "=brindle_early:", "-l", "early keys")
    t.ok("send-keys", "-t", "=brindle_early:", "Enter")
    with open(ready, "w", encoding="utf-8"):
        pass
    t.see(t.display("=brindle_early:", "#{pane_id}"), "GOT=[early keys]")


group("environment")


@case("set-environment / show-environment -t and -g")
def _(t: Server) -> None:
    name, _pane = t.session()
    t.ok("set-environment", "-t", f"={name}", "BRINDLE_HOME", t.dir)
    equal(t.ok("show-environment", "-t", f"={name}", "BRINDLE_HOME"), f"BRINDLE_HOME={t.dir}", "one variable")
    t.ok("set-environment", "-g", "CONF_GLOBAL", "g")
    check("CONF_GLOBAL=g" in t.ok("show-environment", "-g").splitlines(), "-g listing lacks the variable")
    check(f"BRINDLE_HOME={t.dir}" in t.ok("show-environment", "-t", f"={name}").splitlines(),
          "session listing lacks the variable")
    t.fails("show-environment", "-t", f"={name}", "CONF_NOT_SET")
    pane = t.window(name, "env", *t.pane("info", "CONF_GLOBAL", "BRINDLE_HOME"))
    screen = t.see(pane, "BRINDLE_HOME=")
    check("CONF_GLOBAL=g" in screen and "<unset>" not in screen, "a new pane didn't inherit the environment")


@case("chained show-environment -g ; -t prints both, in order")
def _(t: Server) -> None:
    name, _pane = t.session()
    t.ok("set-environment", "-g", "CONF_ORDER", "global")
    t.ok("set-environment", "-t", f"={name}", "CONF_ORDER", "session")
    lines = t.ok("show-environment", "-g", ";", "show-environment", "-t", f"={name}").splitlines()
    equal([x for x in lines if x.startswith("CONF_ORDER=")], ["CONF_ORDER=global", "CONF_ORDER=session"],
          "order of the two listings")


group("chain")


@case("chain ';' runs each command and stops at the first failure")
def _(t: Server) -> None:
    name, _pane = t.session()
    t.ok("has-session", "-t", f"={name}", ";", "set-environment", "-t", f"={name}", "CONF_C", "1",
         ";", "set-option", "-t", name, "default-size", "101x31")
    equal(t.ok("show-environment", "-t", f"={name}", "CONF_C"), "CONF_C=1", "second command of the chain")
    pane = t.window(name, "sized")
    equal(t.display(pane, "#{window_width}x#{window_height}"), "101x31", "default-size of a new window")
    t.fails("has-session", "-t", "=conform-none", ";", "set-environment", "-g", "CONF_AFTER", "1")
    t.fails("show-environment", "-g", "CONF_AFTER")


@case("chain: an argument ending in ';' escaped as '\\;' stays literal")
def _(t: Server) -> None:
    t.session()
    t.ok("set-option", "-g", "@conf_semi", "value\\;", ";", "set-option", "-g", "@conf_next", "yes")
    equal(t.option("@conf_semi"), "value;", "the escaped argument")
    equal(t.option("@conf_next"), "yes", "the command after it")


# --- windows and panes ---------------------------------------------------------

group("create")


@case("new-window -d -P -F: cwd, name, focus unchanged, TMUX_PANE")
def _(t: Server) -> None:
    name, first = t.session()
    sub = os.path.join(t.dir, "conform cwd")
    os.makedirs(sub, exist_ok=True)
    pane = t.ok("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"={name}:", "-n", "agent",
                *t.start_in(sub, t.pane("info", "TMUX_PANE", "TMUX")))
    screen = t.see(pane, "TMUX=")
    check("CWD=conform cwd" in screen, "the pane didn't start in -c's directory")
    check(f"TMUX_PANE={pane}" in screen, "TMUX_PANE isn't the pane's id")
    check("TMUX=<unset>" not in screen, "TMUX isn't set inside a pane")
    equal(t.display(f"={name}:", "#{pane_id}"), first, "-d kept the focus")
    equal(t.ok("list-windows", "-t", f"={name}", "-F", "#{window_name}").split(), ["shell", "agent"], "windows")


@case("new-window passes argv verbatim (no shell)")
def _(t: Server) -> None:
    name, _pane = t.session()
    args = ["a b", 'say "hi"', "$HOME", "%PATH%", "#{pane_id}", "x;y", "it's", "back\\slash", "a&|<>^"]
    pane = t.window(name, "argv", *t.pane("argv", *args))
    screen = t.see(pane, f"ARG{len(args) - 1}=[")
    for i, a in enumerate(args):
        check(f"ARG{i}=[{a}]" in screen, f"argument {a!r} arrived changed")


@case("new-window accepts a command of 8000 bytes")
def _(t: Server) -> None:
    name, _pane = t.session()
    command = t.pane("say", "LONG-OK")
    # 8000 bytes as tmux gets them, the wrapper's included
    command.append("p" * (8000 - sum(len(a.encode()) + 1 for a in t.program(t.dir, command)) - 1))
    pane = t.window(name, "long", *command)
    t.see(pane, "LONG-OK")


group("option")


@case("a pane tags itself: set-option -p -t $TMUX_PANE")
def _(t: Server) -> None:
    name, _pane = t.session()
    pane = t.window(name, "tag", *t.pane("tag-self", "@brindle_agent", "agent-7", *t.argv()))
    t.see(pane, "TAGGED 0")
    equal(t.ok("show-options", "-p", "-q", "-t", pane, "-v", "@brindle_agent"), "agent-7", "the tag")


@case("set-option -p / show-options -p -q -v @brindle_* pane options")
def _(t: Server) -> None:
    name, first = t.session()
    other = t.window(name, "other")
    t.ok("set-option", "-p", "-t", first, "@brindle_agent", "a-1")
    t.ok("set-option", "-p", "-t", first, "@brindle_sidebar_restarts_since", "1700000000")
    equal(t.ok("show-options", "-p", "-q", "-t", first, "-v", "@brindle_agent"), "a-1", "set option")
    equal(t.ok("show-options", "-p", "-q", "-v", "-t", first, "@brindle_sidebar_restarts_since"), "1700000000",
          "second option")
    equal(t.ok("show-options", "-p", "-q", "-t", other, "-v", "@brindle_agent"), "", "unset on another pane")
    equal(t.display(first, "#{window_id}\t#{@brindle_agent}").split("\t")[1], "a-1", "in a format")
    equal(t.ok("list-panes", "-s", "-t", f"={name}", "-F",
               "#{pane_id}\t#{window_name}\t#{pane_dead}\t#{@brindle_agent}").splitlines(),
          [f"{first}\tshell\t0\ta-1", f"{other}\tother\t0\t"], "list-panes -s with the tag")
    gone = t.run("show-options", "-p", "-q", "-t", "%999999", "-v", "@brindle_agent")
    check(gone.returncode != 0 or not gone.stdout.strip(), "a missing pane has a tag")


group("format")


@case("list-panes -a -F: ids, liveness, tags, activity, tab-separated")
def _(t: Server) -> None:
    name, first = t.session()
    agent = t.window(name, "agent")
    t.ok("set-option", "-p", "-t", agent, "@brindle_agent", "a-1")
    t.ok("set-option", "-p", "-t", first, "@brindle_sidebar", "root-1")
    fmt = "\t".join(["#{window_id}", "#{pane_id}", "#{pane_dead}", "#{pane_dead_status}", "#{pane_dead_signal}",
                     "#{@brindle_agent}", "#{@brindle_sidebar}", "#{window_activity}"])
    rows = {r[1]: r for r in (line.split("\t") for line in t.ok("list-panes", "-a", "-F", fmt).splitlines())
            if len(r) == 8}
    check(set(rows) == {first, agent}, f"wanted a row of 8 tab-separated fields for {first} and {agent}")
    for pane in (first, agent):
        check(re.fullmatch(r"@\d+", rows[pane][0]), "window_id isn't @N")
        equal(rows[pane][2:5], ["0", "", ""], "a live pane's dead fields")
        check(rows[pane][7].isdigit() and abs(int(rows[pane][7]) - time.time()) < 3600,
              "window_activity isn't epoch seconds")
    equal(rows[agent][5:7], ["a-1", ""], "agent pane's tags")
    equal(rows[first][5:7], ["", "root-1"], "sidebar pane's tags")


@case("list-panes: pane_pid, current path/command, start command, session fields")
def _(t: Server) -> None:
    name, _first = t.session("brindle_info")
    pane = t.window(name, "info", *t.pane("info"))
    screen = t.see(pane, "CWD=")
    pids = re.search(r"PID=(\d+) PPID=(\d+)", screen)
    fmt = "\t".join(["#{session_name}", "#{session_attached}", "#{session_created}", "#{session_activity}",
                     "#{pane_id}", "#{pane_pid}", "#{pane_dead}", "#{window_activity}", "#{pane_current_command}",
                     "#{pane_current_path}", "#{pane_start_command}"])
    rows = [line.split("\t", 10) for line in t.ok("list-panes", "-a", "-F", fmt).splitlines()]
    row = next((r for r in rows if len(r) == 11 and r[4] == pane), None)
    check(row, "no 11-field row for the pane")
    equal(row[0:2], [name, "0"], "session_name, session_attached")
    check(row[2].isdigit() and row[3].isdigit(), "session_created/session_activity aren't numbers")
    check(row[5] in (pids.group(1), pids.group(2)), f"pane_pid {row[5]} isn't the program's ({pids.group(0)})")
    check("python" in row[8].lower(), f"pane_current_command {row[8]!r} doesn't name python")
    check(same_dir(row[9], t.dir), f"pane_current_path is {row[9]!r}, wanted {t.dir!r}")
    check("pane_helper.py" in row[10], "pane_start_command doesn't hold the command")
    equal(t.panes(pane, "#{pane_pid}"), [row[5]], "list-panes -t <pane> -F '#{pane_pid}'")
    equal(len(t.ok("list-panes", "-s", "-t", f"={name}", "-F", "#{pane_pid}\t#{pane_current_path}").splitlines()), 2,
          "list-panes -s lists the session's panes")


@case("pane_start_command keeps the agent tag and launch id (agent_panes, if-shell -F #{m:})")
def _(t: Server) -> None:
    name, _first = t.session()
    pane = t.window(name, "agent", *t.pane("say", "up", "@brindle_agent", "agent-7", "0123456789ab", "tail"))
    t.see(pane, "up")
    start = t.display(pane, "#{pane_start_command}")
    named = re.search(r'@brindle_agent"? "?([\w.-]+)"? "?([\w.-]+)', start)
    check(named and named.groups() == ("agent-7", "0123456789ab"),
          f"the arguments can't be read back from pane_start_command: {start!r}")
    match = "#{m:*@brindle_agent * 0123456789ab *,#{pane_start_command}}"
    equal(t.ok("list-panes", "-a", "-F", "#{pane_id}\t" + match).splitlines()[-1], f"{pane}\t1", "#{m:} match")
    t.ok("if-shell", "-F", "-t", pane, match, f"set-option -p -t {pane} @brindle_launched 0123456789ab")
    equal(t.ok("show-options", "-p", "-q", "-t", pane, "-v", "@brindle_launched"), "0123456789ab",
          "if-shell -F true branch")
    other = "#{m:*@brindle_agent * ffffffffffff *,#{pane_start_command}}"
    t.ok("if-shell", "-F", "-t", pane, other, f"set-option -p -t {pane} @brindle_launched wrong")
    equal(t.ok("show-options", "-p", "-q", "-t", pane, "-v", "@brindle_launched"), "0123456789ab",
          "if-shell -F false ran nothing")
    # discard_gated_launch: kill only while no client is attached
    unattended = "#{&&:" + match + ",#{==:#{session_attached},0}}"
    t.ok("if-shell", "-F", "-t", pane, unattended, f"kill-pane -t {pane}")
    check(pane not in t.ok("list-panes", "-a", "-F", "#{pane_id}").split(), "the #{&&:} branch didn't kill the pane")


@case("format conditionals: #{?} #{||} #{&&} #{!} #{==}")
def _(t: Server) -> None:
    _name, pane = t.session()
    t.ok("set-option", "-p", "-t", pane, "@brindle", "1")
    equal(t.display(pane, "#{?window_zoomed_flag,0,1}"), "1", "#{?flag,a,b}")
    equal(t.display(pane, "[#{?session_attached,#{client_tty},}]"), "[]", "#{?} with an empty branch")
    equal(t.display(pane, "#{||:#{pane_in_mode},#{mouse_any_flag}}"), "0", "#{||:}")
    chat = "#{&&:#{@brindle},#{!:#{@brindle_sidebar}}}"
    equal(t.display(pane, chat), "1", "#{&&:..,#{!:..}} for a chat pane")
    t.ok("set-option", "-p", "-t", pane, "@brindle_sidebar", "root")
    equal(t.display(pane, chat), "0", "#{&&:..,#{!:..}} for the sidebar")
    equal(t.display(pane, "#{==:#{session_attached},0}"), "1", "#{==:}")


@case("display-message -p: ids, sizes, dead, zoom, session, pid, version, status")
def _(t: Server) -> None:
    name, pane = t.session()
    equal(t.display(pane, "#{pane_dead}"), "0", "pane_dead")
    equal(t.display(pane, "#{session_name}"), name, "session_name")
    equal(t.display(f"={name}:", "#{session_attached}"), "0", "session_attached via =name:")
    window = t.display(f"={name}:", "#{window_id}")
    equal(t.display(pane, "#{window_id}"), window, "window_id")
    equal(t.display(window, "#{pane_id}"), pane, "active pane of a window")
    equal(t.display(window, "#{window_zoomed_flag}"), "0", "window_zoomed_flag")
    check(t.display(pane, "#{window_activity}").isdigit(), "window_activity")
    check(t.ok("display-message", "-p", "#{pid}").isdigit(), "#{pid}")
    check(re.match(r"(next-|openbsd-)?\d|master", t.ok("display-message", "-p", "#{version}")), "#{version}")
    check(re.fullmatch(r"on|off|[2-5]", t.display(f"={name}:", "#{status}")), "#{status}")
    gone = t.run("display-message", "-p", "-t", "%999999", "#{pane_dead}")
    check(gone.returncode != 0 or not gone.stdout.strip(), "a missing pane answered like a live one")


@case("display -p (alias) with client formats and pane_bg / window-style")
def _(t: Server) -> None:
    _name, pane = t.session()
    equal(t.ok("display", "-p", "-t", pane, "[#{client_termfeatures}]"), "[]", "client_termfeatures, no client")
    t.ok("set-option", "-w", "-t", pane, "window-style", "bg=#102030")
    got = t.ok("display", "-p", "-t", pane, "#{pane_bg} #{window-style}")
    check("bg=#102030" in got.lower(), "#{window-style} doesn't give the option")


@case("-u keeps non-ASCII text")
def _(t: Server) -> None:
    name, _first = t.session()
    pane = t.window(name, "café-✓", *t.pane("say", "naïve ✓ ⣿"))
    t.see(pane, "naïve ✓ ⣿")
    equal(t.display(pane, "#{window_name}"), "café-✓", "window name")


@case("list-windows / list-sessions formats")
def _(t: Server) -> None:
    name, first = t.session("brindle_list")
    two = t.window(name, "two")
    places = [f"{p}\t{t.display(p, '#{window_id}')}\t{name}\t{w}" for p, w in ((first, "shell"), (two, "two"))]
    equal(t.ok("list-panes", "-a", "-F", "#{pane_id}\t#{window_id}\t#{session_name}\t#{window_name}").splitlines(),
          places, "where every pane is")
    equal(t.ok("list-panes", "-a", "-F", "#{window_width}\t#{window_height}\t#{@brindle_agent}",
               ).splitlines(), ["120\t40\t"] * 2, "window sizes")
    equal(t.ok("list-windows", "-t", f"={name}", "-F", "#{window_name}").split(), ["shell", "two"], "names")
    check(all(re.fullmatch(r"@\d+", w) for w in
              t.ok("list-windows", "-t", f"={name}", "-F", "#{window_id}").split()), "window ids")
    equal(t.ok("list-sessions", "-F", "#{session_name} #{session_attached}"), f"{name} 0", "sessions")
    equal(t.ok("list-sessions", "-F", "#{session_name}"), name, "names only")
    check(t.ok("list-sessions", "-F", "#{pid}").isdigit(), "#{pid}")


group("client")


@case("list-clients with no client prints nothing")
def _(t: Server) -> None:
    name, pane = t.session()
    equal(t.ok("list-clients", "-F", "#{client_activity}"), "", "all clients")
    equal(t.ok("list-clients", "-t", f"={name}", "-F", "#{client_activity}"), "", "one session's")
    equal(t.ok("list-clients", "-t", pane, "-F", "#{client_name}"), "", "by pane target")


group("layout")


@case("split-window -d -h -b -l 30 -e: left sidebar, focus kept")
def _(t: Server) -> None:
    _name, first = t.session()
    pane = t.ok("split-window", "-d", "-h", "-b", "-l", "30", "-P", "-F", "#{pane_id}", "-t", first,
                "-e", "CONF_SPLIT=yes", *t.start_in(t.dir, t.pane("info", "CONF_SPLIT")))
    t.see(pane, "CONF_SPLIT=yes")
    equal(t.display(pane, "#{pane_left} #{pane_width} #{pane_top}"), "0 30 0", "left, width, top")
    equal(t.display(pane, "#{window_id}\t#{pane_active}").split("\t")[1], "0", "the new pane isn't active")
    equal(t.display(first, "#{pane_active} #{pane_left}"), "1 31", "the old pane stays active, to the right")


@case("split-window -v -l 12: bottom sidebar")
def _(t: Server) -> None:
    _name, first = t.session()
    pane = t.split(first, flags=("-v", "-l", "12"))
    equal(t.display(pane, "#{pane_height} #{pane_width} #{pane_left}"), "12 120 0", "height, width, left")
    equal(t.display(pane, "#{pane_bottom} #{window_height}").split(), ["39", "40"], "at the bottom")


@case("join-pane -d -h -b -l 30 -s -t moves the pane and closes its window")
def _(t: Server) -> None:
    name, first = t.session()
    other = t.window(name, "other")
    side = t.split(first)
    pid = t.display(side, "#{pane_pid}")
    t.ok("join-pane", "-d", "-h", "-b", "-l", "30", "-s", side, "-t", other)
    equal(t.display(side, "#{window_id}"), t.display(other, "#{window_id}"), "window after the move")
    equal(t.display(side, "#{pane_pid} #{pane_width} #{pane_left}"), f"{pid} 30 0", "same program, size, place")
    equal(t.display(other, "#{pane_active}"), "1", "focus unchanged")
    t.ok("join-pane", "-d", "-v", "-l", "12", "-s", first, "-t", other)
    equal(len(t.ok("list-windows", "-t", f"={name}", "-F", "#{window_id}").split()), 1,
          "the emptied window closed")
    equal(len(t.panes(other)), 3, "all panes in one window")


@case("move-pane -d -s -t")
def _(t: Server) -> None:
    name, first = t.session()
    other = t.window(name, "other")
    side = t.split(first)
    t.ok("move-pane", "-d", "-h", "-s", side, "-t", other)
    equal(t.display(side, "#{window_id}"), t.display(other, "#{window_id}"), "window after the move")


@case("break-pane -d -s")
def _(t: Server) -> None:
    name, first = t.session()
    side = t.split(first)
    pid = t.display(side, "#{pane_pid}")
    t.ok("break-pane", "-d", "-s", side)
    check(t.display(side, "#{window_id}") != t.display(first, "#{window_id}"), "still in the same window")
    equal(t.display(side, "#{pane_pid}"), pid, "same program")
    equal(len(t.ok("list-windows", "-t", f"={name}", "-F", "#{window_id}").split()), 2, "window count")


@case("swap-pane -d -s -t")
def _(t: Server) -> None:
    name, first = t.session()
    other = t.window(name, "other")
    windows = t.display(first, "#{window_id}"), t.display(other, "#{window_id}")
    t.ok("swap-pane", "-d", "-s", first, "-t", other)
    equal((t.display(first, "#{window_id}"), t.display(other, "#{window_id}")), windows[::-1], "windows swapped")


@case("link-window shows one window in a second session; kill-session keeps it")
def _(t: Server) -> None:
    name, _first = t.session()
    agent = t.window(name, "agent")
    window = t.display(agent, "#{window_id}")
    t.ok("new-session", "-d", "-s", "brindle-view-1-1", "-n", "brindle-view-placeholder", "-x", "100", "-y", "30",
         "--", *t.pane("say", "placeholder"))
    t.ok("link-window", "-s", window, "-t", "=brindle-view-1-1:")
    t.ok("kill-window", "-t", "=brindle-view-1-1:brindle-view-placeholder")
    equal(t.ok("list-panes", "-t", "=brindle-view-1-1:", "-F", "#{pane_id}"), agent, "the view's panes")
    fmt = ("#{@brindle_sidebar}\t#{pane_left}\t#{pane_right}\t#{pane_top}\t#{pane_bottom}"
           "\t#{window_width}\t#{window_height}\t#{window_zoomed_flag}\t#{pane_active}\t#{cursor_x}")
    row = t.ok("list-panes", "-t", "=brindle-view-1-1:", "-F", fmt).split("\t")
    check(len(row) == 10 and all(f.isdigit() for f in row[1:]), f"layout format fields: {row}")
    t.ok("kill-session", "-t", "=brindle-view-1-1")
    equal(t.display(agent, "#{window_id}"), window, "the window outlives the view session")


group("create")


@case("respawn-pane -k -c -e -- replaces the program")
def _(t: Server) -> None:
    _name, pane = t.session()
    t.see(pane, "idle")
    t.fails("respawn-pane", "-t", pane, "--", *t.pane("say", "never"))
    t.ok("respawn-pane", "-k", "-t", pane, "-e", "CONF_RESPAWN=r1",
         *t.start_in(t.dir, t.pane("info", "CONF_RESPAWN")))
    screen = t.see(pane, "CONF_RESPAWN=r1")
    check("CWD=" + os.path.basename(t.dir) in screen, "-c not honoured")


@case("respawn-pane revives a dead pane (no -k)")
def _(t: Server) -> None:
    name, _first = t.session()
    pane = t.window(name, "dies", *t.pane("wait-then-exit", "conform-die", "1", *t.argv()))
    t.ok("set-option", "-p", "-t", pane, "remain-on-exit", "on")
    t.ok("wait-for", "-S", "conform-die")
    until(lambda: t.display(pane, "#{pane_dead}") == "1", "the pane to die")
    t.ok("respawn-pane", "-t", pane, "-e", "CONF_BACK=1", *t.start_in(t.dir, t.pane("info", "CONF_BACK")))
    t.see(pane, "CONF_BACK=1")
    equal(t.display(pane, "#{pane_dead}"), "0", "alive again")


group("exit-code")


@case("remain-on-exit on: dead pane kept with its exit status and output")
def _(t: Server) -> None:
    name, _first = t.session()
    pane = t.window(name, "dies", *t.pane("wait-then-exit", "conform-die", "3", *t.argv()))
    t.ok("set-option", "-p", "-t", pane, "remain-on-exit", "on")
    t.ok("wait-for", "-S", "conform-die")
    until(lambda: t.display(pane, "#{pane_dead}") == "1", "the pane to die")
    equal(t.display(pane, "#{pane_dead_status}"), "3", "pane_dead_status")
    equal(t.ok("show-options", "-p", "-q", "-t", pane, "-v", "remain-on-exit"), "on", "the option")


@case("pane_dead_signal names a killed program's signal")
def _(t: Server) -> None:
    t.session()
    t.ok("set-option", "-g", "remain-on-exit", "on")
    name = t.ok("list-sessions", "-F", "#{session_name}")
    pane = t.window(name, "killed", *t.pane("die"))
    until(lambda: t.display(pane, "#{pane_dead}") == "1", "the pane to die")
    got = t.display(pane, "#{pane_dead_signal}").lower()
    if not WINDOWS:     # Windows has no signals: any answer will do there
        check(got in ("15", "term", "sigterm"), f"pane_dead_signal is {got!r} after SIGTERM")


@case("remain-on-exit failed: closes on exit 0, keeps a failure")
def _(t: Server) -> None:
    name, _first = t.session()
    for channel, code in (("conform-zero", "0"), ("conform-two", "2")):
        pane = t.window(name, channel, *t.pane("wait-then-exit", channel, code, *t.argv()))
        t.ok("set-option", "-p", "-t", pane, "remain-on-exit", "failed")
        t.ok("wait-for", "-S", channel)
        if code == "0":
            until(lambda: pane not in t.ok("list-panes", "-a", "-F", "#{pane_id}").split(), "the pane to close")
        else:
            until(lambda: t.run("display-message", "-p", "-t", pane, "#{pane_dead}").stdout.strip() == "1",
                  "the failed pane to stay, dead")


group("kill")


@case("kill-pane / kill-window / kill-session remove their target")
def _(t: Server) -> None:
    keep, _first = t.session()
    doomed, _pane = t.session()
    pane = t.split(f"={keep}:")
    other = t.window(keep, "other")
    t.ok("kill-pane", "-t", pane)
    t.ok("kill-window", "-t", t.display(other, "#{window_id}"))
    left = t.ok("list-panes", "-a", "-F", "#{pane_id}").split()
    check(pane not in left and other not in left, "a killed pane is still listed")
    t.ok("kill-session", "-t", f"={doomed}")
    t.fails("has-session", "-t", f"={doomed}")
    t.ok("has-session", "-t", f"={keep}")


@case("chained kill-pane ; kill-window ; kill-session")
def _(t: Server) -> None:
    keep, first = t.session()
    doomed, _pane = t.session()
    pane = t.split(first)
    other = t.window(keep, "other")
    t.ok("kill-pane", "-t", pane, ";", "kill-window", "-t", other, ";", "kill-session", "-t", f"={doomed}")
    equal(t.ok("list-panes", "-a", "-F", "#{pane_id}"), first, "what is left")


@case("kill-server ends it; then no server answers as brindle expects")
def _(t: Server) -> None:
    t.session()
    t.ok("kill-server")
    for command in (("list-sessions", "-F", "#{session_name}"), ("list-panes", "-a", "-F", "#{pane_id}")):
        def gone():
            proc = t.run(*command)
            return proc.returncode != 0 and re.search(
                r"no server running|error connecting to .*\((No such file or directory|Connection refused)\)",
                proc.stderr)
        until(gone, "a nonzero exit saying 'no server running' (or 'error connecting to ...')")


group("layout")


@case("resize-pane -x / -y and -Z zoom toggle")
def _(t: Server) -> None:
    _name, first = t.session()
    side = t.split(first)
    t.ok("resize-pane", "-t", side, "-x", "25")
    equal(t.display(side, "#{pane_width}"), "25", "-x")
    low = t.split(first, flags=("-v", "-l", "12"))
    t.ok("resize-pane", "-t", low, "-y", "8")
    equal(t.display(low, "#{pane_height}"), "8", "-y")
    window = t.display(first, "#{window_id}")
    t.ok("resize-pane", "-Z", "-t", window)
    equal(t.display(window, "#{window_zoomed_flag}"), "1", "zoomed")
    t.ok("resize-pane", "-Z", "-t", window)
    equal(t.display(window, "#{window_zoomed_flag}"), "0", "unzoomed")


@case("select-pane / select-window, including <window>.+ and :.+")
def _(t: Server) -> None:
    name, first = t.session()
    side = t.split(first)
    other = t.window(name, "other")
    window = t.display(first, "#{window_id}")
    t.ok("select-window", "-t", other)
    equal(t.display(f"={name}:", "#{pane_id}"), other, "select-window by pane id")
    t.ok("select-window", "-t", side)
    t.ok("select-pane", "-t", side)
    equal(t.display(f"={name}:", "#{pane_id}"), side, "window then pane")
    t.ok("select-pane", "-t", f"{window}.+")
    equal(t.display(window, "#{pane_id}"), first, "<window>.+")
    t.ok("select-pane", "-t", ":.+")
    equal(t.display(window, "#{pane_id}"), side, ":.+")


# --- options -------------------------------------------------------------------

group("option")


@case("session options: the theme apply_theme sets")
def _(t: Server) -> None:
    name, _first = t.session()
    options = {
        "status-style": "bg=#121a16,fg=#afbfb6",
        "status-left": "#[bg=#34d399,fg=#070b09,bold] brindle #[nobold] 1.0 #{@brindle_alert}",
        "status-left-length": "120",
        "status-right": "#[fg=#889a90]#{session_name}  %H:%M ",
        "status-right-length": "60",
        "window-status-format": "#[fg=#889a90] #W ",
        "window-status-current-format": "#[fg=#34d399,bold] #W ",
        "pane-border-style": "fg=#1e3529",
        "pane-active-border-style": "fg=#34d399",
        "pane-border-lines": "single",
        "message-style": "bg=#34d399,fg=#070b09",
        "mode-style": "bg=#34d399,fg=#070b09",
        "mouse": "on",
    }
    for key, value in options.items():
        t.ok("set-option", "-t", name, key, value)
    for key in ("status-left", "status-left-length", "status-right", "mouse"):
        equal(t.ok("show-options", "-t", name, "-v", key), options[key], key)
    alert = "#[fg=#e8875a,bold]mind ## this #[default]"
    t.ok("set-option", "-t", name, "@brindle_alert", alert)
    t.ok("set-option", "-t", name, "@brindle", "1")
    equal(t.ok("show-options", "-t", name, "-v", "@brindle_alert"), alert, "@brindle_alert")
    t.ok("set-option", "-t", name, "status", "off")
    equal(t.display(f"={name}:", "#{status}"), "off", "#{status}")


@case("set-option -w window options and window-style, per window")
def _(t: Server) -> None:
    name, first = t.session()
    window = t.display(first, "#{window_id}")
    for key, value in (("pane-border-style", "fg=#1e3529"), ("pane-active-border-style", "fg=#34d399"),
                       ("pane-border-lines", "single"), ("mode-style", "bg=#34d399"),
                       ("window-status-format", " #W "), ("window-status-current-format", " [#W] "),
                       ("window-style", "fg=terminal,bg=terminal"), ("window-active-style", "bg=default")):
        t.ok("set-option", "-w", "-t", window, key, value)
        equal(t.ok("show-options", "-w", "-v", "-t", window, key), value, key)
    t.ok("set-option", "-w", "-t", name, "window-active-style", "fg=terminal,bg=terminal")


@case("window-size: set, show-options -w -v, set-option -w -u")
def _(t: Server) -> None:
    _name, first = t.session()
    equal(t.ok("show-options", "-w", "-v", "-t", first, "window-size"), "", "unset prints nothing")
    t.ok("set-option", "-w", "-t", first, "window-size", "manual")
    equal(t.ok("show-options", "-w", "-v", "-t", first, "window-size"), "manual", "set")
    t.ok("set-option", "-w", "-u", "-t", first, "window-size")
    equal(t.ok("show-options", "-w", "-v", "-t", first, "window-size"), "", "unset again")


@case("set-option -s focus-events / show-options -gs")
def _(t: Server) -> None:
    t.session()
    t.ok("set-option", "-s", "focus-events", "on")
    equal(t.ok("show-options", "-gs", "focus-events"), "focus-events on", "doctor's reading")


group("exit-code")


@case("exit codes: bad targets, unknown option, unknown command")
def _(t: Server) -> None:
    t.session()
    for command in (("capture-pane", "-p", "-t", "%999999"), ("send-keys", "-t", "%999999", "Enter"),
                    ("kill-pane", "-t", "%999999"), ("kill-window", "-t", "@999999"),
                    ("kill-session", "-t", "=conform-none"), ("has-session", "-t", "=conform-none"),
                    ("list-windows", "-t", "=conform-none"), ("list-panes", "-s", "-t", "=conform-none"),
                    ("set-option", "-p", "-t", "%999999", "@brindle_agent", "x"),
                    ("show-options", "-w", "-v", "-t", "@999999", "window-size"),
                    ("list-panes", "-t", "@999999"), ("respawn-pane", "-k", "-t", "%999999"),
                    ("resize-pane", "-Z", "-t", "@999999"), ("wait-for",),
                    ("new-window", "-d", "-t", "=conform-none:"), ("select-window", "-t", "@999999"),
                    ("join-pane", "-d", "-s", "%999999", "-t", "%999998"),
                    ("set-option", "-g", "conform-no-such-option", "1"),
                    ("set-hook", "-g", "conform-no-such-hook", "display-message x"),
                    ("conform-no-such-command",)):
        proc = t.fails(*command)
        check(proc.stderr.strip(), f"{command[0]} failed without saying why on stderr")


@case("a chain stops at a rejected set-option (batch fallback)")
def _(t: Server) -> None:
    t.session()
    t.fails("set-option", "-g", "@conf_before", "1", ";", "set-option", "-g", "conform-no-such-option", "1",
            ";", "set-option", "-g", "@conf_after", "1")
    equal(t.option("@conf_before"), "1", "the command before the rejected one")
    equal(t.option("@conf_after"), "", "the command after it")


# --- hooks, wait-for, shell ----------------------------------------------------

def counting(t: Server, option: str) -> str:
    """A run-shell hook command that records that it fired."""
    return f"run-shell -b '{t.shell_command('set-option', '-g', option, 'fired')}'"


group("hook")


@case("run-shell -b runs a command, ## stays literal, formats expand")
def _(t: Server) -> None:
    _name, pane = t.session()
    t.ok("run-shell", "-b", "-t", pane, t.shell_command("set-option", "-g", "@conf_run", "#{pane_id}-##"))
    until(lambda: t.option("@conf_run") == f"{pane}-#", "run-shell to expand the formats and run")


@case("hook session-window-changed fires (set-hook -t session)")
def _(t: Server) -> None:
    name, _first = t.session()
    other = t.window(name, "other")
    t.ok("set-hook", "-t", name, "session-window-changed", counting(t, "@conf_swc"))
    equal(t.option("@conf_swc"), "", "fired before the window changed")
    t.ok("select-window", "-t", other)
    until(lambda: t.option("@conf_swc") == "fired", "session-window-changed")


def pin_hook(t: Server, hook: str, command: str, trigger: str) -> None:
    _name, first = t.session()
    side = t.split(first)
    # pinned to a width the sidebar doesn't already have: only the hook can give it
    resize = f"resize-pane -t {side} -x 36"
    proc = t.run("set-hook", "-w", "-t", first, hook, command.format(resize=resize))
    if proc.returncode != 0:
        # brindle falls back to the next of SIDEBAR_PIN_HOOKS; only the last must work
        check(hook == "window-resized" and re.search(r"invalid|unknown", proc.stderr),
              f"set-hook -w {hook} was rejected: {proc.stderr.strip()}")
        return
    if trigger == "resize":
        t.ok("resize-window", "-t", first, "-x", "180", "-y", "45")
        until(lambda: t.display(first, "#{window_width}") == "180", "the window to grow")
    else:
        t.ok("resize-pane", "-t", side, "-x", "50")
    until(lambda: t.display(side, "#{pane_width}") == "36", f"{hook} to resize the sidebar to 36")
    t.ok("set-hook", "-w", "-t", first, "-u", hook)
    t.ok("resize-pane", "-t", side, "-x", "50")
    t.ok("resize-window", "-t", first, "-x", "160", "-y", "45")
    check(t.display(side, "#{pane_width}") != "36", "set-hook -u left the hook in place")


@case("hook window-resized pins the sidebar; set-hook -u removes it")
def _(t: Server) -> None:
    pin_hook(t, "window-resized", "{resize}", "resize")


@case("hook window-layout-changed with if-shell -F pins the sidebar")
def _(t: Server) -> None:
    pin_hook(t, "window-layout-changed", "if-shell -F '#{{?window_zoomed_flag,0,1}}' '{resize}'", "layout")


@case("pane-died hook (set-hook -p): gets #{pane_dead_status} and respawns the pane")
def _(t: Server) -> None:
    name, _first = t.session()
    pane = t.split(f"={name}:", *t.pane("say", "stand-in"))
    # as the sidebar's: from inside the hook, record the status, then respawn-pane with
    # -c and -e but NO command, which must run the pane's previous command again
    again = os.path.join(t.dir, "conform respawn")
    os.makedirs(again, exist_ok=True)
    # wrapper mode: the previous command is the wrapper, which reads where to run
    where = ("-c", again) if t.start_dir_mode == "flag" else ("-e", f"{START_DIR_VAR}={again}")
    script = t.shell_command("set-option", "-g", "@conf_died", "#{pane_dead_status}", ";",
                             "respawn-pane", "-t", pane, *where, "-e", "CONF_BACK=1")
    t.ok("set-option", "-p", "-t", pane, "remain-on-exit", "failed", ";",
         "set-hook", "-p", "-t", pane, "pane-died", f"run-shell -b {shlex.quote(script)}", ";",
         "respawn-pane", "-k", "-t", pane,
         *t.start_in(t.dir, t.pane("wait-then-exit", "conform-die", "7", *t.argv())))
    t.see(pane, "CONF_BACK=<unset>")
    t.ok("wait-for", "-S", "conform-die")
    until(lambda: t.option("@conf_died") == "7", "pane-died to report the exit status 7")
    screen = t.see(pane, "CONF_BACK=1")        # only the previous command prints this
    check("CWD=conform respawn" in screen, "the command-less respawn ignored -c")
    equal(t.display(pane, "#{pane_dead}"), "0", "alive again")


@case("command strings quoted as shlex.quote does; ## in if-shell's command")
def _(t: Server) -> None:
    name, pane = t.session()
    script = t.shell_command("set-option", "-g", "@conf_quote", "it's here")
    t.ok("set-hook", "-t", name, "session-window-changed", f"run-shell -b {shlex.quote(script)}")
    other = t.window(name, "other")
    t.ok("select-window", "-t", other)
    until(lambda: t.option("@conf_quote") == "it's here", "the quoted hook command to arrive intact")
    # nested as bind_session_keys nests them: a command, in a command, in a command
    inner = "set-option -g @conf_nest " + shlex.quote("a 'b' ; c")
    outer = f"if-shell -F '1' {shlex.quote(inner)}"
    t.ok("if-shell", "-F", "1", f"if-shell -F '1' {shlex.quote(outer)} ''", "")
    equal(t.option("@conf_nest"), "a 'b' ; c", "the innermost argument")
    # if-shell expands formats before the shell runs: ## stays for the next tmux
    record = t.shell_command("set-option", "-g", "@conf_fmt", "##{x}-#{pane_id}")
    t.ok("if-shell", "-t", pane, record, "")
    until(lambda: t.option("@conf_fmt") == "#{x}-" + pane, "## to be a literal # and #{pane_id} expanded")


group("wait")


@case("wait-for: -S before the wait is remembered")
def _(t: Server) -> None:
    t.session()
    t.ok("wait-for", "-S", "conform-early")
    t.ok("wait-for", "conform-early")


@case("wait-for holds a pane back until -S (gated launch)")
def _(t: Server) -> None:
    name, _first = t.session()
    pane = t.window(name, "gated", *t.pane("gate", "conform-gate", *t.argv()))
    screen = t.see(pane, "GATE-CLOSED")
    threading.Event().wait(0.5)
    check("GATE-OPEN" not in t.screen(pane) and "GATE-OPEN" not in screen, "wait-for returned without a signal")
    t.ok("wait-for", "-S", "conform-gate")
    t.see(pane, "GATE-OPEN 0")


group("hook")


@case("if-shell runs a shell command and picks a branch")
def _(t: Server) -> None:
    name, _first = t.session()
    for target, want in ((name, "yes"), ("conform-none", "no")):
        t.ok("if-shell", t.shell_command("has-session", "-t", f"={target}"),
             "set-option -g @conf_if yes", "set-option -g @conf_if no")
        until(lambda: t.option("@conf_if") == want, f"the {want!r} branch")


# --- screen and input ----------------------------------------------------------

group("capture")


@case("capture-pane -p with -J joins wrapped lines, without it one per row")
def _(t: Server) -> None:
    name, _first = t.session(width=80)
    pane = t.window(name, "wrap", *t.pane("wrap", "130"))
    t.see(pane, "END")
    equal(t.screen(pane, "-J").splitlines()[0].rstrip(), "W" * 130 + "END", "-J")
    rows = t.ok("capture-pane", "-p", "-t", pane, "-S", "-200").splitlines()
    equal(rows[:2], ["W" * 80, "W" * 50 + "END"], "rows without -J")


@case("capture-pane -e includes colour escapes")
def _(t: Server) -> None:
    name, _first = t.session()
    pane = t.window(name, "colour", *t.pane("colour"))
    t.see(pane, "REDTEXT")
    styled = t.ok("capture-pane", "-p", "-J", "-e", "-t", pane, "-S", "-40")
    check(re.search(r"\x1b\[[\d;]*31[\d;]*mREDTEXT", styled), f"no SGR 31 before the text: {styled[:80]!r}")
    check("\x1b" not in t.ok("capture-pane", "-p", "-J", "-t", pane, "-S", "-40"), "escapes without -e")


@case("capture-pane -S -N reaches into scrollback")
def _(t: Server) -> None:
    name, _first = t.session(height=20)
    pane = t.window(name, "scroll", *t.pane("scroll", "100"))
    t.see(pane, "line-099")
    screen = t.screen(pane)
    check("line-000" in screen, "-S -200 didn't include the scrollback")
    check("line-000" not in t.ok("capture-pane", "-p", "-t", pane, "-S", "-5"), "-S -5 gave more than asked")


def keys_pane(t: Server, *args: str) -> str:
    name, _first = t.session()
    pane = t.window(name, "keys", *t.pane("keys", *args))
    t.see(pane, "READY")
    return pane


def typed(t: Server, pane: str, want: bytes) -> bytes:
    """The bytes the keys pane has read, once there are at least len(want)."""
    def read():
        text = " ".join(t.screen(pane).split("READY", 1)[-1].split())
        got = bytes.fromhex("".join(re.findall(r"\b[0-9a-f]{2}\b", text)))
        return got if len(got) >= len(want) else None
    return until(read, f"{len(want)} bytes of input")


group("input")


@case("send-keys -l types literally, with and without --")
def _(t: Server) -> None:
    pane = keys_pane(t)
    t.ok("send-keys", "-t", pane, "-l", "Enter C-c é; #{x} ")
    t.ok("send-keys", "-t", pane, "-l", "--", "-n $HOME")
    want = "Enter C-c é; #{x} -n $HOME".encode()
    equal(typed(t, pane, want), want, "bytes typed")


@case("send-keys key names: Enter Escape Up Down C-c C-l")
def _(t: Server) -> None:
    pane = keys_pane(t)
    sent = b""
    for key, codes in (("Enter", (b"\r",)), ("C-c", (b"\x03",)), ("C-l", (b"\x0c",)),
                       ("Up", (b"\x1b[A", b"\x1bOA")), ("Down", (b"\x1b[B", b"\x1bOB")), ("Escape", (b"\x1b",))):
        t.ok("send-keys", "-t", pane, key)
        got = typed(t, pane, sent + codes[0])[len(sent):]
        check(got in codes, f"{key} sent {got!r}")
        sent += got


group("paste")


@case("paste: load-buffer -, send-keys -l lead, paste-buffer -p -d, Enter")
def _(t: Server) -> None:
    pane = keys_pane(t, "bracketed")
    text = "first line\nsecond é ✓ \"q\" ; $x"
    t.ok("load-buffer", "-b", "brindle-conf", "-", input=text)
    t.ok("send-keys", "-t", pane, "-l", "the lead ")
    t.ok("paste-buffer", "-p", "-d", "-b", "brindle-conf", "-t", pane)
    t.ok("send-keys", "-t", pane, "Enter")
    want = b"the lead \x1b[200~" + text.replace("\n", "\r").encode() + b"\x1b[201~\r"
    equal(typed(t, pane, want), want, "bytes typed (newlines arrive as CR inside the paste)")
    t.fails("paste-buffer", "-b", "brindle-conf", "-t", pane)       # -d deleted it


@case("paste-buffer -p without bracketed-paste mode sends the text alone")
def _(t: Server) -> None:
    pane = keys_pane(t)
    t.ok("load-buffer", "-b", "brindle-conf", "-", input="plain text")
    t.ok("paste-buffer", "-p", "-d", "-b", "brindle-conf", "-t", pane)
    equal(typed(t, pane, b"plain text"), b"plain text", "bytes pasted")


@case("load-buffer from a file; a large buffer from stdin; delete-buffer")
def _(t: Server) -> None:
    t.session()
    path = os.path.join(t.dir, "buffer file.txt")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("from a file ✓")
    t.ok("load-buffer", "-b", "brindle-file", path)
    equal(t.check_with("show-buffer", "-b", "brindle-file"), "from a file ✓", "file contents")
    big = "0123456789abcdef" * 4096
    t.ok("load-buffer", "-b", "brindle-big", "-", input=big)
    equal(t.check_with("show-buffer", "-b", "brindle-big"), big, "64 KiB through stdin")
    for name in ("brindle-file", "brindle-big"):
        t.ok("delete-buffer", "-b", name)
        t.fails("show-buffer", "-b", name)
    t.fails("delete-buffer", "-b", "brindle-file")


@case("copy-mode and send-keys -X: select a line, copy, cancel")
def _(t: Server) -> None:
    name, _first = t.session()
    pane = t.window(name, "copy", *t.pane("say", "COPY-THIS-LINE"))
    t.see(pane, "COPY-THIS-LINE")
    equal(t.display(pane, "#{pane_in_mode}"), "0", "before")
    t.ok("copy-mode", "-H", "-t", pane)
    equal(t.display(pane, "#{pane_in_mode}"), "1", "in copy mode")
    t.ok("send-keys", "-X", "-t", pane, "history-top")
    t.ok("send-keys", "-X", "-t", pane, "select-line")
    equal(t.display(pane, "#{selection_present}"), "1", "#{selection_present}")
    t.ok("send-keys", "-X", "-t", pane, "copy-pipe-and-cancel")
    equal(t.display(pane, "#{pane_in_mode}"), "0", "copy-pipe-and-cancel leaves the mode")
    equal(t.check_with("show-buffer").strip(), "COPY-THIS-LINE", "what was copied")
    t.ok("copy-mode", "-t", pane)
    t.ok("if-shell", "-F", "-t", pane, "#{pane_in_mode}", f"send-keys -X -t {pane} cancel")
    equal(t.display(pane, "#{pane_in_mode}"), "0", "cancel")


# --- keys and config -----------------------------------------------------------

CHAT_PANE = "#{&&:#{@brindle},#{!:#{@brindle_sidebar}}}"
MOUSE = '"#{||:#{pane_in_mode},#{mouse_any_flag}}"'


def bound(t: Server, table: str, *keys: str) -> None:
    listing = t.check_with("list-keys", "-T", table)
    for key in keys:
        check(re.search(rf"-T\s+{re.escape(table)}\s+{re.escape(key)}\s", listing),
              f"{key} isn't bound in table {table}")


group("config")


@case("bind-key: brindle's copy-mode, root mouse and prefix S bindings")
def _(t: Server) -> None:
    t.session()
    copy = "send-keys -X copy-pipe-and-cancel"
    ours = f'{copy} pbcopy ; display-message -d 1500 "copied to the clipboard"'
    for table in ("copy-mode", "copy-mode-vi"):
        t.ok("bind-key", "-T", table, "MouseDragEnd1Pane", "if-shell", "-F", "#{@brindle}", ours, copy)
        t.ok("bind-key", "-T", table, "C-c", "if-shell", "-F", CHAT_PANE,
             "send-keys -X cancel ; send-keys C-c", "send-keys -X cancel")
        bound(t, table, "MouseDragEnd1Pane", "C-c")
    word = (f"select-pane -t = ; if-shell -F {MOUSE} {{ send-keys -M }} {{ copy-mode -H ; send-keys -X select-%s ; "
            "run-shell -d 0.3 ; send-keys -X copy-pipe-and-cancel }")
    pick = "select-pane -t = ; copy-mode -H ; send-keys -X select-%s ; run-shell -d 0.3 ; " + ours
    mouse = {
        "MouseDown1Pane": ("select-pane -t =", "select-pane -t = ; send-keys -M"),
        "MouseUp1Pane": ("", "send-keys -M"),
        "MouseDrag1Pane": ("if-shell -F -t = '#{pane_in_mode}' 'send-keys -M' 'copy-mode -M'",
                           f"if-shell -F {MOUSE} {{ send-keys -M }} {{ copy-mode -M }}"),
        "DoubleClick1Pane": (pick % "word", word % "word"),
        "TripleClick1Pane": (pick % "line", word % "line"),
    }
    for key, (chat, default) in mouse.items():
        t.ok("bind-key", "-T", "root", key, "if-shell", "-F", "-t", "=", CHAT_PANE, chat, default)
    bound(t, "root", *mouse)
    hide = "if-shell -F '#{@brindle_sidebar}' 'select-pane -t :.+'; resize-pane -Z"
    has_sidebar = "tmux list-panes -t '#{window_id}' -F '##{@brindle_sidebar}' | grep -q ."
    pull = "run-shell -b " + shlex.quote("brindle sidebar --session '#{session_name}' >/dev/null 2>&1 || true")
    unzoomed = f"if-shell {shlex.quote(has_sidebar)} {shlex.quote(hide)} {shlex.quote(pull)}"
    toggle = f"if-shell -F '#{{window_zoomed_flag}}' 'resize-pane -Z' {shlex.quote(unzoomed)}"
    t.ok("bind-key", "S", "if-shell", "-F", "#{@brindle}", toggle, "")
    bound(t, "prefix", "S")


def view_bindings(t: Server) -> str:
    """daemon/pty_view.py's key table, as source-file reads it."""
    v = re.search(r"(\d+)\.(\d+)", t.ok("-V"))
    lines = [
        r'MouseDown1Pane select-pane -t = \; send-keys -M',
        r'MouseDown2Pane select-pane -t = \; if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send -M" "paste -p"',
        r'MouseDrag1Pane if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send -M" "copy-mode -M"',
        r'WheelUpPane if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send -M" "copy-mode -e"',
        r'DoubleClick1Pane select-pane -t = \; if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send -M" "copy-mode -H ; send -X select-word ; run -d0.3 ; send -X copy-pipe-and-cancel"',
        r'TripleClick1Pane select-pane -t = \; if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send -M" "copy-mode -H ; send -X select-line ; run -d0.3 ; send -X copy-pipe-and-cancel"',
    ]
    if v and (int(v.group(1)), int(v.group(2))) >= (3, 7):
        lines += [
            r'WheelUpPane if-shell -F "#{||:#{alternate_on},#{pane_in_mode},#{mouse_any_flag}}" { send-keys -M } { copy-mode -e }',
            r'MouseDown1ScrollbarUp if-shell -F -t = "#{pane_in_mode}" { send-keys -X page-up } { copy-mode -u }',
            r'MouseDown1ScrollbarDown if-shell -F -t = "#{pane_in_mode}" { send-keys -X page-down } { copy-mode -d }',
            r'MouseDrag1ScrollbarSlider if-shell -F -t = "#{pane_in_mode}" { send-keys -X scroll-to-mouse } { copy-mode -S }',
        ]
    lines += [
        r'C-M-S-F12 if-shell -F "#{selection_present}" "send-keys -X copy-selection-no-clear"',
        r'C-M-S-F11 if-shell -F "#{selection_present}" "send-keys -X copy-selection-and-cancel" "send-keys C-c"',
        r'C-M-S-F10 if-shell -F "#{pane_in_mode}" "send-keys -X cancel"',
    ]
    return "".join(f"bind-key -T brindle-view {line}\n" for line in lines)


@case("source-file - (stdin): the app view's key table, in one command list")
def _(t: Server) -> None:
    name, _first = t.session()
    session = f"={name}:"
    t.ok("set-option", "-t", session, "status", "off", ";", "set-option", "-t", session, "prefix", "None", ";",
         "set-option", "-t", session, "prefix2", "None", ";", "set-option", "-t", session, "mouse", "on", ";",
         "set-option", "-t", session, "key-table", "brindle-view", ";", "source-file", "-",
         input=view_bindings(t))
    bound(t, "brindle-view", "MouseDown1Pane", "MouseDown2Pane", "MouseDrag1Pane", "WheelUpPane",
          "DoubleClick1Pane", "TripleClick1Pane", "C-M-S-F12", "C-M-S-F11", "C-M-S-F10")
    equal(t.ok("show-options", "-t", session, "-v", "key-table"), "brindle-view", "key-table")
    equal(t.ok("show-options", "-t", session, "-v", "prefix"), "None", "prefix None")


@case("source-file <path>; a bad line makes it exit nonzero")
def _(t: Server) -> None:
    t.session()
    path = os.path.join(t.dir, "conform file.conf")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write('set-option -g @conf_sourced "two words"\n')
    t.ok("source-file", path)
    equal(t.option("@conf_sourced"), "two words", "the option from the file")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("conform-no-such-command\n")
    t.fails("source-file", path)


# --- with a client attached ----------------------------------------------------

class Client:
    """A real client of ``t``, running in a pane of a second private server."""

    def __init__(self, t: Server, session: str, *then: str) -> None:
        self.outer = Server(t.binary, t.dir, t.log, t.start_dir_mode)
        features = ("RGB,256,mouse,title,bpaste,focus,sync,usstyle,strikethrough,overline,cstyle,"
                    "clipboard,hyperlinks")
        # a bare ";" would end the outer server's new-session: escaped, the client gets it
        command = [t.binary, "-u", "-T", features, "-L", t.name, "attach-session", "-t", f"={session}:",
                   *("\\;" if a == ";" else a for a in then)]
        try:        # from here on, whatever fails, the outer server is killed
            self.outer.ok("new-session", "-d", "-s", "outer", "-x", "100", "-y", "30",
                          *self.outer.start_in(t.dir, self.outer.pane("client", *command)))
            try:
                until(lambda: t.run("list-clients", "-F", "#{session_name}").stdout.split(), "a client to attach")
            except Failed as e:
                said = self.outer.screen("=outer:").strip()
                raise Failed(f"{e}; the client said: {said or '(nothing)'}") from None
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def type(self, text: str) -> None:
        self.outer.ok("send-keys", "-t", "=outer:", "-l", text)

    def press(self, key: str) -> None:
        self.outer.ok("send-keys", "-t", "=outer:", key)

    def close(self) -> None:
        self.outer.kill()


group("client")


@case("attach-session -T: list-clients formats and session_attached")
def _(t: Server) -> None:
    name, pane = t.session()
    with Client(t, name) as client:
        equal(t.display(f"={name}:", "#{session_attached}"), "1", "session_attached")
        rows = t.ok("list-clients", "-F", "#{pane_id}\t#{client_activity}").split("\t")
        check(rows[0] == pane and rows[1].isdigit(), f"pane_id, client_activity: {rows}")
        check(t.ok("list-clients", "-t", f"={name}", "-F", "#{client_activity}").isdigit(), "by session")
        check(t.ok("list-clients", "-F", "#{client_created}").isdigit(), "client_created")     # leaves out an attach
        client_name = t.ok("list-clients", "-t", pane, "-F", "#{client_name}")
        check(client_name, "client_name by pane target")
        row = t.ok("list-clients", "-t", f"={name}", "-F",
                   "#{client_pid}\t#{client_width}\t#{window_offset_x}").split("\t")
        check(len(row) == 3 and row[0].isdigit() and row[1] == "100", f"pid, width, offset: {row}")
        equal(t.ok("display", "-p", "-t", pane, "#{?session_attached,#{client_tty},}") != "", True, "client_tty")
        check("RGB" in t.ok("display", "-p", "-t", pane, "#{client_termfeatures}").split(","),
              "client_termfeatures lacks a feature given with -T")
        until(lambda: t.display(f"={name}:", "#{window_width}") == "100", "the window to take the client's width")
        client.type("x")
        until(lambda: "x" in t.screen(pane), "typed input to reach the pane")


@case("a bound key fires for a client: prefix S, guarded by if-shell -F @brindle")
def _(t: Server) -> None:
    name, _pane = t.session()
    t.ok("bind-key", "S", "if-shell", "-F", "#{@brindle}", "set-option -g @conf_key ours",
         "set-option -g @conf_key other")
    t.ok("set-option", "-g", "prefix", "C-b")
    with Client(t, name) as client:
        for brindle, want in (("0", "other"), ("1", "ours")):
            t.ok("set-option", "-t", name, "@brindle", brindle)
            client.press("C-b")
            client.type("S")
            until(lambda: t.option("@conf_key") == want, f"the binding to take the {want!r} branch")


@case("switch-client -c / -E and the client-session-changed hook")
def _(t: Server) -> None:
    first, _pane = t.session()
    second, other = t.session()
    t.ok("set-hook", "-t", second, "client-session-changed", counting(t, "@conf_csc"))
    with Client(t, first):
        client = t.ok("list-clients", "-F", "#{client_name}")
        t.ok("switch-client", "-c", client, "-t", other)
        equal(t.ok("list-clients", "-F", "#{session_name}"), second, "switch-client -t <pane>")
        until(lambda: t.option("@conf_csc") == "fired", "client-session-changed")
        tty = t.ok("list-clients", "-F", "#{client_tty}")
        t.ok("switch-client", "-E", "-c", tty, "-t", f"={first}")
        equal(t.ok("list-clients", "-F", "#{session_name}"), first, "switch-client -E -c <tty> -t =session")


@case("attach-session ; set-option destroy-unattached: gone with its client")
def _(t: Server) -> None:
    name, _pane = t.session()
    keep, _other = t.session()
    client = Client(t, name, ";", "set-option", "-t", f"={name}:", "destroy-unattached", "on")
    try:
        until(lambda: t.run("show-options", "-t", name, "-v", "destroy-unattached").stdout.strip() == "on",
              "destroy-unattached to be set by the attach command line")
    finally:
        client.close()
    until(lambda: t.run("has-session", "-t", f"={name}").returncode != 0, "the session to go with its client")
    t.ok("has-session", "-t", f"={keep}")


if not WINDOWS:     # socket paths are a Unix thing; brindle passes -S only for one
    @case("-S <socket path> reaches the same server as -L")
    def _(t: Server) -> None:
        name, _pane = t.session()
        check(os.path.basename(t.socket) == t.name, f"#{{socket_path}} is {t.socket!r}")
        proc = subprocess.run([t.binary, "-u", "-S", t.socket, "list-sessions", "-F", "#{session_name}"],
                              capture_output=True, text=True, env=t.env(), timeout=COMMAND_SECONDS)
        equal((proc.returncode, proc.stdout.strip()), (0, name), "list-sessions through -S")


# --- running -------------------------------------------------------------------

def run_case(binary: str, workdir: str, start_dir_mode: str, name: str, group_name: str, fn) -> dict:
    log: list[tuple[str, str]] = []
    server = Server(binary, workdir, log, start_dir_mode)
    why = ""
    try:
        fn(server)
    except Exception as e:     # one case's failure, whatever it is, never ends the run
        why = str(e) if isinstance(e, Failed) else f"{type(e).__name__}: {e}"
    finally:
        server.kill()
    command, output = log[-1] if log else ("", "")      # the last command the case ran
    return {"name": name, "group": group_name, "ok": not why, "command": command,
            "output": f"{why}\n{output}".strip()}


def isolation_problem(binary: str, workdir: str) -> str:
    """Why the cases mustn't run: each ends in ``kill-server``, which would take
    the person's own sessions if this binary ignored ``-L``. Empty when ``-L``
    keeps servers apart. Never runs kill-server before it knows that."""
    log: list[tuple[str, str]] = []
    one, other = Server(binary, workdir, log), Server(binary, workdir, log)
    session = f"conform-probe-{uuid.uuid4().hex[:8]}"
    try:
        made = one.run("new-session", "-d", "-s", session)
        if made.returncode != 0:
            return f"new-session -d -s failed (exit {made.returncode}): {made.stderr.strip()}"
        one.socket = one.run("display-message", "-p", "#{socket_path}").stdout.strip()
        if session not in one.run("list-sessions").stdout:
            return "list-sessions doesn't show the session new-session just made"
        if session in other.run("list-sessions").stdout:
            return "-L is ignored: a second server name sees the first one's session"
    except Failed as e:
        return str(e)
    finally:
        try:
            one.run("kill-session", "-t", session)      # ours alone, wherever it landed
        except (Failed, OSError):
            pass
    one.kill()      # only now known to be private: removes its socket file
    return ""


RESOLUTIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "windows", "conformance.json")


def resolved_cases() -> frozenset[str]:
    """The cases whose failure on psmux brindle already answers for."""
    with open(RESOLUTIONS, encoding="utf-8") as f:
        cases = json.load(f)["cases"]
    return frozenset(c["name"] for c in cases if c.get("resolution") in ("workaround", "off-on-windows"))


def multiplexer(system: str = sys.platform, which=shutil.which) -> tuple[str, str | None, frozenset[str]]:
    """The multiplexer brindle runs on ``system``: the name it looks up, where
    that is (None: not found), and the cases that may fail there."""
    from brindle import tmux        # only here: --tmux runs where brindle doesn't yet

    dialect = tmux.dialect_for(system)
    name = tmux._bin(dialect)
    return name, which(name), resolved_cases() if isinstance(dialect, tmux.Psmux) else frozenset()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="check a tmux-compatible binary against brindle's tmux usage")
    parser.add_argument("--tmux", help="the binary to check (default: the one brindle runs here)")
    parser.add_argument("--json", help="write a report here")
    parser.add_argument("--start-dir-mode", choices=("flag", "wrapper"), default="flag",
                        help="how cases start a pane in a directory: tmux's -c (default), or a Python wrapper "
                             "that changes to it, for a binary whose -c is broken")
    parser.add_argument("-k", dest="only", default="", help="only cases whose name contains this")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):     # a Windows console may not be UTF-8
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    known: frozenset[str] = frozenset()
    if args.tmux is None:
        args.tmux, binary, known = multiplexer()
    else:
        binary = shutil.which(args.tmux)
    if not binary:
        print(f"error: tmux binary not found: looked for {args.tmux!r} (not an executable file, and not on PATH)",
              file=sys.stderr)
        return 2
    binary = os.path.abspath(binary)
    # ignore_cleanup_errors: on Windows a pane may still hold the directory
    with tempfile.TemporaryDirectory(prefix="tmux-conformance-", ignore_cleanup_errors=True) as workdir:
        with open(os.path.join(workdir, "pane_helper.py"), "w", encoding="utf-8") as f:
            f.write(HELPER)
        try:
            probe = subprocess.run([binary, "-V"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                   timeout=COMMAND_SECONDS)
        except (OSError, subprocess.SubprocessError) as e:
            print(f"error: could not run {args.tmux!r}: {e}", file=sys.stderr)
            return 2
        version = probe.stdout.strip()
        if probe.returncode != 0 or not version:
            print(f"error: {args.tmux!r} -V failed (exit {probe.returncode}): {probe.stderr.strip()}", file=sys.stderr)
            return 2
        print(f"{binary}: {version} on {platform.platform()}\n")
        problem = isolation_problem(binary, workdir)
        if problem:
            print(f"error: can't run {args.tmux!r} safely on a private server: {problem}", file=sys.stderr)
            return 2
        results = []
        for name, group_name, fn in CASES:
            if args.only not in name:
                continue
            result = run_case(binary, workdir, args.start_dir_mode, name, group_name, fn)
            results.append(result)
            print(f"{'PASS' if result['ok'] else 'KNOWN' if name in known else 'FAIL'}  {name}", flush=True)

    failed = [r for r in results if not r["ok"]]
    untriaged = [r for r in failed if r["name"] not in known]
    for r in untriaged:
        print(f"\n--- FAIL: {r['name']}\n    command: {r['command']}")
        print("\n".join(f"    {line}" for line in r["output"].splitlines()[:30]))
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed (--start-dir-mode {args.start_dir_mode})")
    if known:
        print(f"{len(failed) - len(untriaged)} of the failures are resolved in {RESOLUTIONS}, "
              f"{len(untriaged)} are not")
    for group_name in dict.fromkeys(r["group"] for r in results):
        outcomes = [r["ok"] for r in results if r["group"] == group_name]
        print(f"  {group_name:<12} {sum(outcomes)} passed, {len(outcomes) - sum(outcomes)} failed")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump({"tmux": args.tmux, "version": version, "platform": platform.platform(),
                       "start_dir_mode": args.start_dir_mode,
                       "passed": len(results) - len(failed), "failed": len(failed), "cases": results}, f, indent=2)
    return 1 if untriaged or not results else 0


if __name__ == "__main__":
    sys.exit(main())
