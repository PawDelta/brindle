"""The Windows desktop app's real-machine checks, on the Windows VM, written to release-proof.json.

Usage (on the Mac):
  python3 scripts/windows/real_machine_proof.py [--old OLD-setup.exe] [--new NEW-setup.exe] PHASE...

PHASE is one or more of: probe prep update daemon_stop uninstall arm64 restore (or all, in that order).
Each phase runs in the VM over its ssh (the same ssh config and host as scripts/winvm_run.py) and
leaves what it started for the next: the app is opened on the VM's signed-in desktop by a scheduled
task of this run's (ssh has no desktop, and whatever an ssh session starts ends with it), so the app,
its engine's daemon and the sessions outlive each phase's ssh. What each phase found is merged into
scripts/windows/release-proof.json under its check's key.

Every check is on the VM's real install (%LOCALAPPDATA%\\brindle), with the builds given as --old and
--new (both unsigned NSIS installers of one version from different commits, so their engines are in
different engine\\<BUILD> folders):

- prep: copy %LOCALAPPDATA%\\brindle to the work folder's app-backup first, unless the first runs' backup
  (EARLIER's, kept read only) is there; refuse to go on while the psmux servers the VM owner's earlier
  sessions left (LEFTOVERS) run (they are the owner's: nothing is ended); install OLD; open the app with a
  home of this run's own (BRINDLE_HOME in the work folder, its own psmux server); start a session whose
  Claude Code agent writes count.txt, one line a tool call.
- update (update_while_running, silent_update_over_ssh, old_engine_gone): the session's supervisor assigns
  a worker (a reporting agent writing worker-update.txt, one line a tool call) and writes count.txt itself;
  while it does, a message for it is sent, which its chat queues. Then NEW is installed over OLD with
  /S /UPDATE from this ssh session, with the app open on the desktop (another Windows session): the
  installer must end the app and update, or stop with a message naming the app's session (then the app is
  closed and the install run again). The worker must not have finished when it lands. The session's
  processes and every process running from OLD's engine folder (those running in two listings a few seconds
  apart: a one-shot command is not watched) must be the same running processes after it (the command line
  of every process of the app's and the engine's that is gone is recorded), no file
  of that folder changed, and both files grow meanwhile. Then the app is opened again (as the updater's
  restart does) and hands the session over to NEW's daemon. The promise is that the work goes on without
  loss, by one of two paths, and the check records which ran and requires what that path promises:
  relaunched, when OLD's pause finished (session.paused recorded since the install): session.resumed
  recorded, the chat and the worker back in the same Claude Code conversations (session_ref unchanged
  after each has run a turn under NEW: every hook writes Claude Code's session id there, so a fresh
  conversation would show a new one), and for each agent a true status read after session.resumed and after
  its relaunched conversation's first hook (a launch records a status itself before Claude Code starts);
  kept, when the pause was cut short (no session.paused): the same
  claude.exe processes. Either way the chat and the worker must have a true status that NEW's daemon wrote
  (idle, processing or waiting, in an agent.status event since that daemon began: not starting, paused or
  'unknown', nor a status OLD left), no 'unknown' may be left, the worker's file must go on in order from
  where it was (1, 2, 3 ... with nothing lost, no restart, at most one call made again) and the queued
  message must be delivered. The supervisor's own turn, cut short, waits at its prompt by design
  (agents.resume, _needs_a_turn): its count.txt is recorded, not required.
  For old_engine_gone, OLD's psmux spare seen before the install must have been ended by NEW's daemon, and
  what runs from OLD's folder while the sessions OLD started live is recorded (information: their psmux
  servers, the runners, MCP servers and hooks in their panes run from it, and those servers start a spare
  of their own again). Then those sessions are ended as a person ends them (closed in the app): within
  180 s (three of NEW's cull sweeps, which end a spare left) nothing may run from OLD's folder, and the
  folder must be gone at the next app launch. The psmux files of this run's server are recorded before
  the install and after NEW's daemon starts, for the race of a spare a client claims as NEW's daemon ends it.
- daemon_stop (daemon_stop_pauses): a session under NEW (its own, started with READY_TASK, when
  old_engine_gone ended update's), a new worker and a queued message as for update. The phase first waits
  for the session's earlier workers to be finished and merged (the repo allows one worker at once), and
  the worker must be mid-task before the stop lands, or the phase stops as a set-up failure (not a result
  about the product). With the app closed, the bundled engine's `brindle daemon stop`; no agent or session
  process may outlive the daemon, and opening the app resumes the session: the worker's work goes on and
  the queued message is delivered.
- uninstall (uninstall_keeps_data, silent_uninstall_over_ssh): uninstall.exe /S (its delete-data box
  unticked) from this ssh session with the app open on the desktop; only if that does not finish, from
  the desktop, then with the app closed: the app and every engine folder are gone, ~/.brindle's listing is
  as before, and nothing the app started is left.
- arm64 (arm64_in_use): NEW installed again; the app's start-up, a supervisor's worker branch reviewed
  and merged in a throwaway repo, and a fixed command on the engine, timed.
- restore: the sessions, the daemon, the app, this run's psmux server and scheduled task stopped; NEW
  stays installed. The VM's end state is recorded.
- reset (only by name): OLD again with the session live, after an update run cut short.
- probe: not a check: psmux's `list-panes -a` with one of two private sessions suspended (for
  scripts/windows/psmux-empty-listing.md).

uninstall_deletes_data is never run (the VM's data is its owner's), and the signed and staff builds
need a release-candidate tag: those are written as ok null.

Changed after run 2 (release-proof.json's notes_by_hand), so the next run tests what is promised; nothing
is required less than before:
- update_while_running read the session's status once, right after OLD's daemon had gone, and so could
  read 'paused' before NEW's recovery had reconciled the session (run 2 read it 1.8 s before the
  reconcile). It now waits up to 300 s for the session's status and requires a true one: 'unknown', which
  that reconcile writes for a live pane it keeps, no longer passes, where before anything but paused,
  failed or dead did.
- old_engine_gone required that nothing but a live session's psmux server run from OLD's folder while the
  sessions OLD started lived, which they can't: their runners, MCP servers and hooks run from it too, and
  their servers start their own spare. That is now recorded as information, and the promise is tested
  where it applies: once those sessions are ended, nothing runs from the folder within a cull sweep, and
  it is gone at the next launch. Run 2 could not show that removal at all.
- daemon_stop_pauses asked for its worker while update's worker still waited on its merge, and the repo
  allows one worker at once, so brindle cancelled the task and no worker was mid-task at the stop: the
  phase now waits for the earlier workers, and a worker not mid-task stops the phase as a set-up failure
  instead of being recorded as a result.

Changed after the review of those changes, before run 3 (nothing is required less):
- earlier_workers counted, by its own SQL, a failed or dead worker with no result, which
  autopilot.active_workers (what max_agents is checked against) leaves out since it asks whether the
  worker's pane is alive. It now runs autopilot.active_workers itself (reviewers left out, as
  check_capacity calls it) on the installed engine and this run's home.
- reset after a full update found no live session to update under: old_engine_gone closes update's
  session. reset now starts one under OLD, as prep does, when update's was closed.
- update_while_running also records the session's status, each change with its time, from the moment the
  app opens again (the reconcile's 'unknown', the true status after it), and now requires the Claude Code
  processes once the status is true to be the same running processes as before the install (kept by the
  reconcile, not relaunched), which the hand-over promises.
- Run 3 works in its own folder, C:\\bw\\46a30d01; runs 1 and 2's, C:\\bw\\3c927442, is left as it is.

Changed after run 3:
- Run 3 required the same claude.exe processes whatever happened, but OLD's pause finished there and NEW
  relaunched the agents, a path the design allows. update_while_running now tells the two paths apart
  (session.paused) and requires for each what it promises (above); the worker's file must also be in
  order (nothing lost, no restart), which no run checked before.
- Run 3's status watcher, a thread, could settle on 'starting' or on a status OLD had left, and an error in
  it would have ended it unseen. The status is now read in the main thread from brindle's agent.status
  events, and only a true one written since NEW's daemon began counts, for the worker as well as the chat.
- The scrub left the Claude account's ids, which hooks' command lines carry hex-encoded
  (`_with-env hex:BRINDLE_CLAUDE_USAGE_IDENTITY:<hex>`), in run 3's record. It now replaces every
  hex-encoded value and every IDENTITY_ENV value, also when cut off, and the machine's name.
- A first attempt at run 4 read session.resumed once, as the chat and the worker first had a true status,
  1.0 s before agents.resume wrote it (it is published last, after the workers' launches): on the
  relaunched path it is now waited for (300 s, as the status is) and still required. Every phase was run
  again after that.

Changed after run 4:
- In run 4 the worker's 'processing' that met 'a true status written by NEW' was its relaunch's own write,
  made before Claude Code starts (agents._launch), 1.7 s before its conversation was resumed. On the
  relaunched path each agent's status now counts only once read after session.resumed and after that
  agent's relaunched conversation's first hook: the first hook_* record (Claude Code writes every hook it
  runs into the transcript, with its time) since NEW's daemon began. Both times are recorded.

Kept out of the repo: every log (each phase's output is kept under ~/.brindle-vm/real-machine-proof/),
the VM account's name and profile folder and the machine's name (<user>, as mvp_demo.redacted writes them,
and again here from the names the VM gives), any email address, and every environment value a command
line carries hex-encoded or that names the Claude account (IDENTITY_ENV: its account and organization ids),
also where the text is cut off inside it. `--scrub-report` applies the rules again to release-proof.json. The VM side runs on the VM's own Python
(`uv python find`, run isolated and writing no bytecode) and only the standard library.
"""
from __future__ import annotations      # the Mac's own python3 may be 3.9

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
REPORT = HERE / "release-proof.json"
ID = "46a30d01"                          # this run's folder in the VM: C:\bw\<ID> (runs 1 and 2: 3c927442)
WORK = f"C:\\bw\\{ID}"
# The first runs' folder: its app-backup (the app as the VM owner had it before any run) is kept, read only.
EARLIER = "C:\\bw\\92dc8188"
MARK = "REAL-MACHINE-PROOF "
PHASES = ("probe", "prep", "update", "daemon_stop", "uninstall", "arm64", "restore")
EXTRA_PHASES = ("reset",)          # run only by name
MIN_FREE_GB = 1                    # the throwaway repo's free-disk floor for a new worker (the VM's disk is small)
VM_PYTHON = "cpython-3.12-windows-aarch64-none"
LOGS = Path.home() / ".brindle-vm" / "real-machine-proof"
# The psmux servers the VM owner's earlier sessions left (the first runs stopped them): prep refuses to go
# on while one runs.
LEFTOVERS = ("brindle_brindle_main", "brindle_brindle_brindle-session-2", "__warm__")
NOT_RUN = {
    "uninstall_deletes_data": "the VM's data is the person's; not authorized",
    "signed_x64": "needs a release candidate tag / staff signing secrets",
    "signed_arm64": "needs a release candidate tag / staff signing secrets",
    "staff_build": "needs a release candidate tag / staff signing secrets",
}
CHECKS = ("update_while_running", "old_engine_gone", "silent_update_over_ssh", "daemon_stop_pauses",
          "uninstall_keeps_data", "silent_uninstall_over_ssh",
          "uninstall_deletes_data", "arm64_in_use", "signed_x64", "signed_arm64", "staff_build")

# The agent's task while the app is updated: many short turns, each leaving a line behind.
COUNT_LINES = 80
COUNT_TASK = (f"This is a test of brindle keeping you running while its app is updated. Do this yourself: no assign, "
              f"no worker, no goal. Append the numbers 1 to {COUNT_LINES} to the file count.txt in your current "
              f"folder, one number per line, with exactly ONE number per tool call (one Bash `echo N >> count.txt` "
              f"each time; no loops, no scripts, no batching), so it takes {COUNT_LINES} separate tool calls. "
              f"Then say done and stop.")
# What the design promises across an update or a daemon stop (lifecycle.resume_after_start, agents.resume):
# a worker (a reporting agent) mid-task goes on by itself, and a message the person queued in the chat while
# it was busy is delivered once the chat is back. The session's supervisor assigns the worker before each.
WORKER_LINES = 150
WORKER_TASK = ("Append the numbers 1 to {n} to the file {file} in your current folder, one number per line, with "
               "exactly ONE number per Bash tool call (`echo N >> {file}`), no loops, scripts or batching, so it "
               "takes {n} separate tool calls. Commit nothing until all {n} are written; then commit {file} and "
               "report your result.")
# daemon_stop's own session, under NEW, when old_engine_gone has ended update's: the supervisor only has to come to
# its prompt, where start_worker gives it its work.
READY_TASK = ("This is a test of brindle pausing and resuming you. Do this yourself: no assign, no worker, no goal. "
              "Say ready and stop.")


TRUE = ("idle", "processing", "waiting")    # a status read from the agent itself: not starting, paused or 'unknown'
# Environment values that name the Claude account (subscription_usage.STATUS_IDENTITY: its account and
# organization ids): never written to the record, whatever form a command line gives them in.
IDENTITY_ENV = ("BRINDLE_CLAUDE_USAGE_IDENTITY",)


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# -- in the VM ------------------------------------------------------------------------------------

LIST = ("$ErrorActionPreference='Stop'; Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,"
        "ExecutablePath,CommandLine,SessionId,@{n='Began';e={if ($_.CreationDate) {$_.CreationDate.ToFileTimeUtc()}}} | "
        "ConvertTo-Json -Compress")


class Stop(Exception):
    """Something the run must not work around: said in the report, and the phase ends."""


def vm_paths() -> dict[str, Path]:
    work = Path(WORK)
    local = Path(os.environ["LOCALAPPDATA"])
    earlier = Path(EARLIER) / "app-backup"
    backup = earlier if earlier.exists() else work / "app-backup"
    return {"work": work, "install": local / "brindle", "backup": backup, "home": work / "home",
            "state": work / "state.json", "proof": work / "proof.json", "profile_home": Path.home() / ".brindle",
            "old": work / "old-setup.exe", "new": work / "new-setup.exe", "app_cmd": work / "open-app.cmd"}


def powershell(command: str, check: bool = True) -> str:
    done = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                          stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace")
    if check and done.returncode:
        raise Stop(f"PowerShell: {done.stderr.strip()[:800]}")
    return done.stdout.strip()


def procs() -> dict[tuple[int, int], dict]:
    """Every process, by its pid and when it began (Windows' own list)."""
    listed = json.loads(powershell(LIST) or "[]")
    listed = listed if isinstance(listed, list) else [listed]
    return {(p["ProcessId"], p["Began"] or 0): p for p in listed}


def inside(path: str | None, folder: Path) -> bool:
    if not path:
        return False
    a = [x.casefold() for x in re.split(r"[\\/]+", path) if x]
    b = [x.casefold() for x in re.split(r"[\\/]+", str(folder)) if x]
    return a[:len(b)] == b


def tree(roots: set[tuple[int, int]], listed: dict) -> dict[tuple[int, int], dict]:
    """``roots`` and every process they started (a child began after its parent)."""
    found = {k: listed[k] for k in roots if k in listed}
    look = list(found)
    while look:
        pid, began = look.pop()
        for key, p in listed.items():
            if p["ParentProcessId"] == pid and key[1] >= began and key not in found:
                found[key] = p
                look.append(key)
    return found


def shown(found: dict) -> list[str]:
    return [f"{pid} {p['Name']}" for (pid, _), p in sorted(found.items())]


def wait_for(what: str, seconds: float, look):
    """``look``'s first true answer, or None once ``seconds`` have gone."""
    ends, tick = time.monotonic() + seconds, threading.Event()
    while True:
        found = look()
        if found:
            return found
        if time.monotonic() > ends:
            print(f"     (no {what} within {seconds:.0f} s)", flush=True)
            return None
        tick.wait(1)


class Vm:
    """One phase's run in the VM: the state the phases hand on, and the report's entries."""

    def __init__(self) -> None:
        self.p = vm_paths()
        self.state = json.loads(self.p["state"].read_text(encoding="utf-8")) if self.p["state"].exists() else {}
        self.proof = json.loads(self.p["proof"].read_text(encoding="utf-8")) if self.p["proof"].exists() else {}
        self.socket = f"rmp{ID}"
        self.task = f"brindle-real-machine-proof-{ID}"

    def save(self) -> None:
        self.p["state"].write_text(json.dumps(self.state, indent=2), encoding="utf-8")
        self.p["proof"].write_text(json.dumps(self.proof, indent=2, ensure_ascii=False), encoding="utf-8")

    def record(self, key: str, ok, observed: str, started: str, **more) -> None:
        self.proof[key] = {"ok": ok, "observed": observed, "started": started, "finished": stamp(), **more}
        print(f"{key}: ok={ok}: {observed}", flush=True)
        self.save()

    def say(self, text: str) -> None:
        print(f"[{stamp()}] {text}", flush=True)

    # The install

    def install(self, setup: Path, *flags: str) -> float:
        began = time.monotonic()
        done = subprocess.run([str(setup), "/S", *flags])
        if done.returncode:
            raise Stop(f"{setup.name} {' '.join(flags)} exited {done.returncode}")
        return round(time.monotonic() - began, 1)

    def build(self) -> str | None:
        try:
            tag = (self.p["install"] / "engine" / "BUILD").read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return tag if re.fullmatch(r"[0-9a-f]{1,64}", tag) else None

    def engine(self, build: str | None = None) -> Path:
        return self.p["install"] / "engine" / (build or self.build() or "-")

    def app_exe(self) -> Path:
        return self.p["install"] / "brindle-desktop.exe"

    def version(self) -> str:
        return powershell("(Get-ItemProperty HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\* "
                          "-ErrorAction SilentlyContinue | Where-Object DisplayName -eq 'brindle').DisplayVersion",
                          check=False)

    # The app, opened on the signed-in desktop with this run's home

    def open_app(self) -> float:
        home = self.p["home"]
        self.p["app_cmd"].write_text(
            f'@set "BRINDLE_HOME={home}"\r\n@set "BRINDLE_TMUX_SOCKET={self.socket}"\r\n@set "BRINDLE_ENGINE=native"\r\n'
            '@set "BRINDLE_NO_ACTIVE_PING=1"\r\n'
            f'@set "DO_NOT_TRACK=1"\r\n@start "" "{self.app_exe()}"\r\n', encoding="utf-8")
        powershell(f"if (-not (Get-ScheduledTask -TaskName '{self.task}' -ErrorAction SilentlyContinue)) {{ "
                   f"Register-ScheduledTask -TaskName '{self.task}' -Action (New-ScheduledTaskAction -Execute "
                   f"'{self.p['app_cmd']}') -Principal (New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType "
                   "Interactive) | Out-Null }; " f"Start-ScheduledTask -TaskName '{self.task}'")
        opened = time.monotonic()
        # The app this run opened, by pid and start time: the only app the run ever ends.
        new = wait_for("app process", 120, lambda: [k for k in self.apps() if [k[0], k[1]] not in self.state.get("apps", [])])
        self.state.setdefault("apps", []).extend([pid, began] for pid, began in new or [])
        self.save()
        return opened

    def apps(self, listed: dict | None = None) -> dict:
        listed = listed or procs()
        return {k: p for k, p in listed.items() if (p["ExecutablePath"] or "").casefold() == str(self.app_exe()).casefold()}

    def ours(self, key: tuple[int, int]) -> bool:
        return [key[0], key[1]] in self.state.get("apps", [])

    def close_app(self) -> list[str]:
        """End the app this run opened, by pid, read again right before; any other app is left alone."""
        ended = []
        for (pid, began), p in self.apps().items():
            if self.ours((pid, began)) and (pid, began) in self.apps():
                subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True)
                if not wait_for("app exit", 10, lambda: (pid, began) not in procs()):
                    if (pid, began) in self.apps():
                        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
                ended.append(f"{pid} {p['Name']}")
        wait_for("app exit", 15, lambda: not [k for k in self.apps() if self.ours(k)])
        return ended

    def info(self) -> dict | None:
        try:
            return json.loads((self.p["home"] / "daemon.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def call(self, path: str, body: dict | None = None, method: str | None = None):
        import urllib.request
        info = self.info() or {}
        ask = urllib.request.Request(f"http://127.0.0.1:{info.get('port')}{path}",
                                     data=None if body is None else json.dumps(body).encode(), method=method,
                                     headers={"Authorization": f"Bearer {info.get('token')}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(ask) as answer:
            return json.load(answer)

    def daemon_of(self, engine: Path) -> dict | None:
        """The daemon daemon.json names, once it answers and runs from ``engine``."""
        info = self.info()
        if not info:
            return None
        found = [p for (pid, _), p in procs().items() if pid == info.get("pid")]
        if not found or not inside(found[0]["ExecutablePath"], engine):
            return None
        try:
            self.call("/v1/meta")
        except Exception:  # noqa: BLE001 - not answering yet
            return None
        return {**info, "image": found[0]["ExecutablePath"]}

    def engine_env(self, engine: Path) -> dict:
        return {**os.environ, "BRINDLE_HOME": str(self.p["home"]), "BRINDLE_TMUX_SOCKET": self.socket,
                "BRINDLE_NO_ACTIVE_PING": "1",
                "DO_NOT_TRACK": "1", "PATH": str(engine / "bin") + os.pathsep + os.environ["PATH"]}

    def brindle(self, engine: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(engine / "python" / "python.exe"), "-I", "-B", "-m", "brindle", *args],
                              env=self.engine_env(engine), cwd=str(self.p["work"]), capture_output=True,
                              encoding="utf-8", errors="replace")

    # What runs

    def in_folder(self, folder: Path, listed: dict | None = None) -> dict:
        listed = listed or procs()
        return {k: p for k, p in listed.items() if inside(p["ExecutablePath"], folder)}

    def engine_tree(self, listed: dict | None = None) -> dict:
        """Everything running from the install's engine folders and what it started (the panes, the agents)."""
        listed = listed or procs()
        return tree(set(self.in_folder(self.p["install"] / "engine", listed)), listed)

    def agents(self, listed: dict | None = None) -> dict:
        """The Claude Code processes the engine's psmux servers run."""
        listed = listed or procs()
        servers = {k for k, p in self.in_folder(self.p["install"] / "engine", listed).items()
                   if p["Name"].lower() == "psmux.exe"}
        return {k: p for k, p in tree(servers, listed).items() if p["Name"].lower() == "claude.exe"}

    def rows(self, sql: str, *args) -> list[dict]:
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(f"{(self.p['home'] / 'brindle.db').as_uri()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(sql, args).fetchall()]

    def root(self, root_id: str) -> dict:
        found = self.rows("SELECT id, status, tmux_window, session_ref, failed_why FROM agents WHERE id = ?", root_id)
        return found[0] if found else {}

    def counted(self, name: str = "count.txt") -> int:
        """The lines of file ``name`` in the throwaway repo or a worktree of it (the most of any)."""
        files = list(Path(self.state["repo1"]).rglob(name))
        try:
            return max(len(f.read_text(encoding="utf-8", errors="replace").split()) for f in files) if files else 0
        except OSError:
            return -1

    def samples(self, seconds: float, worker: str | None = None) -> list[tuple[str, int, int]]:
        """count.txt's lines, and the worker's file's (0 without one), every few seconds, for ``seconds``."""
        out, ends, tick = [], time.monotonic() + seconds, threading.Event()
        while time.monotonic() < ends:
            out.append((stamp(), self.counted(), self.counted(worker) if worker else 0))
            tick.wait(5)
        return out

    def start_worker(self, tag: str) -> tuple[str, str]:
        """Have the session's supervisor assign a worker whose task is many short turns (worker-<tag>.txt, one
        line each), and keep the supervisor at work on count.txt meanwhile; wait for both to be writing.
        Returns what was seen, and the worker's file."""
        root, file = self.state["root1"], f"worker-{tag}.txt"
        # Sent while its turn runs, the request would wait in the chat's queue for the turn's end.
        if not wait_for("the supervisor at its prompt", 900, lambda: self.root(root).get("status") == "idle"):
            raise Stop(f"the supervisor never came to its prompt (status {self.root(root).get('status')})")
        n, task = self.counted(), WORKER_TASK.format(n=WORKER_LINES, file=file)
        text = (f"Use brindle's assign tool now to start ONE worker (agent_profile \"developer\", weight \"light\", "
                f"branch \"proof/worker-{tag}\") with this task, word for word: \"{task}\" Do not do that task "
                f"yourself. If assign says the task waits for room on the machine, call start_now with its task id "
                f"(the VM is small; this is a test). Once it is assigned, append the numbers {n + 1} to {n + 150} to count.txt the same way "
                f"as before, exactly ONE number per Bash tool call (`echo N >> count.txt`), no loops or batching. "
                f"Then say done.")
        sent = self.call(f"/v1/agents/{root}/chat/send", {"text": text})
        if sent.get("status") != "delivered":
            raise Stop(f"the request for a worker was not delivered to the supervisor: {sent}")
        writing = wait_for(f"the worker writing {file}", 300, lambda: self.counted(file) > 0)
        grew = wait_for("count.txt to grow", 180, lambda: self.counted() > n)
        return (f"asked the supervisor to assign a worker writing {file} and to write count.txt lines {n + 1} to "
                f"{n + 150} ({sent}); {file} {'has lines' if writing else 'has none'}, count.txt "
                f"{'grew' if grew else 'did not grow'}"), file

    def queue_message(self, tag: str) -> tuple[str, dict]:
        """While the supervisor's turn runs, a message for it, as the app's composer sends: the chat queues it
        (chat.send), and it is due once the turn ends. Returns what was seen, and the reply."""
        root = self.state["root1"]
        busy = wait_for("the supervisor's turn", 120, lambda: self.root(root).get("status") == "processing")
        sent = self.call(f"/v1/agents/{root}/chat/send",
                         {"text": f"When you read this, append the line {tag} to queued.txt in your current folder "
                                  f"with one Bash tool call, then carry on with what you were doing."})
        return (f"while the supervisor {'was at work' if busy else 'was not at work'}, sent it a message: "
                f"{sent.get('status')}"), sent

    def after_resume(self, worker_file: str, tag: str) -> tuple[str, bool, bool]:
        """After the session came back: whether the worker's file grows again (within 300 s), and whether the
        queued message is delivered (within 300 s); with what the supervisor's own count.txt did meanwhile.
        A chat whose turn the pause cut short waits at its prompt by design (agents.resume, _needs_a_turn
        tell only a worker or reviewer to carry on): its count.txt is observed, not required."""
        base, count = self.counted(worker_file), self.counted()
        carried = bool(wait_for(f"{worker_file} to grow", 300, lambda: self.counted(worker_file) > base))
        came = bool(wait_for("the queued message delivered", 300, lambda: self.delivered(tag)))
        said = (f"{worker_file} {base} -> {self.counted(worker_file)} lines ({'its work went on' if carried else 'its work did not go on'}"
                f" within 300 s); the message queued for the chat {'was delivered' if came else 'was not delivered'} "
                f"(queued.txt has {tag}, the chat queue empty); the chat's own count.txt {count} -> {self.counted()} "
                f"(observed only: a chat whose turn the pause cut short waits at its prompt by design, "
                f"agents.resume and _needs_a_turn)")
        return said, carried, came

    def earlier_workers(self, root: str) -> list[str]:
        """The workers of session ``root`` that count against max_agents: autopilot.active_workers itself, as
        check_capacity calls it (reviewers left out), run by the installed engine on this run's home, so a
        failed or dead worker (its pane gone) is left out as the product leaves it out."""
        found = self.engine_json("from brindle import autopilot\nfrom brindle.db import DB\n"
                                 "print(json.dumps([[a.id, a.status, a.pipeline or ''] for a in "
                                 "autopilot.active_workers(DB(), sys.argv[1], reviewers=False)]))\n", root)
        return [f"{i} ({status}{', ' + pipeline if pipeline else ''})" for i, status, pipeline in found]

    def engine_json(self, code: str, *args: str):
        """What ``code`` prints last, as JSON, run by the installed engine's Python on this run's home (json and
        sys imported); a failure stops the phase as a set-up failure."""
        engine = self.engine()
        done = subprocess.run([str(engine / "python" / "python.exe"), "-I", "-B", "-c", "import json, sys\n" + code,
                               *args], env=self.engine_env(engine), cwd=str(self.p["work"]), capture_output=True,
                              encoding="utf-8", errors="replace")
        lines = done.stdout.strip().splitlines()
        if done.returncode or not lines:
            raise Stop(f"setup: the engine's brindle could not be asked: exit {done.returncode}, "
                       f"{(done.stdout + done.stderr).strip()[-600:]}")
        return json.loads(lines[-1])

    def conversations(self, ids: list[str]) -> dict[str, dict]:
        """Each agent's Claude Code conversation: its session id (session_ref) and its transcript file's size
        (agents.transcript_file, the file Claude Code writes that conversation to, and resumes with --resume)."""
        found = self.engine_json("from brindle import agents\nfrom brindle.db import DB\ndb = DB()\nout = {}\n"
                                 "for i in sys.argv[1:]:\n    a = db.get_agent(i)\n"
                                 "    out[i] = [a and a.session_ref, a and agents.transcript_file(a)]\n"
                                 "print(json.dumps(out))\n", *ids)
        out = {}
        for i, (ref, path) in found.items():
            try:
                size = os.path.getsize(path) if path else None
            except OSError:
                size = None
            out[i] = {"session_ref": ref, "transcript_bytes": size}
        return out

    def first_hooks(self, ids: list[str], since: float) -> dict[str, float | None]:
        """When each agent's conversation first ran a hook after ``since``: Claude Code writes every hook it runs
        into the conversation's transcript, an attachment record of type hook_* (hook_success, ...) with its
        time. None when it has run none since then, or the transcript can't be read."""
        paths = self.engine_json("from brindle import agents\nfrom brindle.db import DB\ndb = DB()\n"
                                 "print(json.dumps({i: (lambda a: a and str(agents.transcript_file(a) or ''))"
                                 "(db.get_agent(i)) for i in sys.argv[1:]}))\n", *ids)
        out: dict[str, float | None] = {}
        for i in ids:
            out[i] = None
            try:
                lines = Path(paths.get(i) or "").read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                kind = str((record.get("attachment") or {}).get("type", "")) if isinstance(record, dict) else ""
                if record.get("type") != "attachment" or not kind.startswith("hook_"):
                    continue
                try:
                    at = datetime.fromisoformat(str(record.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
                except ValueError:
                    continue
                if at > since:
                    out[i] = at
                    break
        return out

    def worker_of(self, tag: str) -> str | None:
        """The worker start_worker(tag) had assigned: the newest agent of its workspace that is not a reviewer."""
        found = self.rows("SELECT id FROM agents WHERE workspace_id LIKE ? AND mode != 'review' "
                          "ORDER BY created_at DESC", f"%/proof-worker-{tag}")
        return found[0]["id"] if found else None

    def status_events(self, agent_id: str, since: float) -> list[tuple[float, str]]:
        """The agent's status changes brindle recorded (events, agent.status) since ``since`` (Unix time)."""
        out = []
        for e in self.rows("SELECT ts, payload FROM events WHERE kind = 'agent.status' AND agent_id = ? AND ts >= ? "
                           "ORDER BY ts", agent_id, since):
            try:
                out.append((e["ts"], json.loads(e["payload"] or "{}").get("status")))
            except ValueError:
                out.append((e["ts"], None))
        return out

    def session_events(self, root: str, kind: str, since: float) -> list[float]:
        return [e["ts"] for e in self.rows("SELECT ts FROM events WHERE kind = ? AND root_id = ? AND ts >= ? "
                                           "ORDER BY ts", kind, root, since)]

    def in_order(self, name: str) -> tuple[bool, str]:
        """Whether file ``name`` (the largest copy) holds 1, 2, 3 ... in order with nothing lost and no restart:
        each line the one before it or the next (a call the pause cut short may be made again), at most one
        repeat. Returns that, and what was seen."""
        files = list(Path(self.state["repo1"]).rglob(name))
        if not files:
            return False, f"no {name}"
        text = max((f.read_text(encoding="utf-8", errors="replace") for f in files), key=len)
        try:
            nums = [int(x) for x in text.split()]
        except ValueError:
            return False, f"{name} holds something not a number"
        repeats = [b for a, b in zip(nums, nums[1:]) if b == a]
        broken = [(a, b) for a, b in zip(nums, nums[1:]) if b not in (a, a + 1)]
        ok = bool(nums) and nums[0] == 1 and not broken and len(repeats) <= 1
        return ok, (f"{name}: {len(nums)} lines, 1 to {nums[-1] if nums else '-'}, repeated {repeats or 'none'}, "
                    f"out of order {broken[:5] or 'nowhere'}")

    def delivered(self, tag: str) -> bool:
        """Whether the queued message reached the supervisor: none is left in its chat queue, and it did what
        the message asked."""
        root = self.state["root1"]
        queued = self.rows("SELECT value FROM agent_marks WHERE agent_id = ? AND kind = 'chat-queue'", root)
        files = list(Path(self.state["repo1"]).rglob("queued.txt"))
        wrote = any(tag in f.read_text(encoding="utf-8", errors="replace") for f in files)
        return not queued and wrote

    def psmux_files(self, listed: dict | None = None) -> dict[str, dict]:
        """This run's psmux server's ``.pid`` files (~/.psmux/<server>__<session>.pid, ``pid:start``), by
        session (``__warm__`` is psmux's spare): the process each names, if it runs, and whether that
        process started as a spare (``server -s __warm__``: a session in one is a spare a client claimed)."""
        listed = listed or procs()
        found = {}
        for path in sorted((Path.home() / ".psmux").glob(f"{self.socket}__*.pid")):
            session = path.stem.partition("__")[2]
            try:
                pid_text, _, began = path.read_text(encoding="utf-8").strip().partition(":")
                pid, began = int(pid_text), int(began or 0)
            except (OSError, ValueError):
                found[session] = {"pid": None, "runs": None}
                continue
            # The process list keeps a start to the microsecond, psmux's file to a tenth of one.
            proc = next((p for (k, b), p in listed.items() if k == pid and abs(b - began) < 10), None)
            found[session] = {"pid": pid, "runs": proc is not None, "name": proc and proc["Name"],
                              "image": proc and proc["ExecutablePath"],
                              "started_as_spare": bool(proc and "__warm__" in (proc["CommandLine"] or ""))}
        return found

    def session_pids(self, files: dict[str, dict]) -> set[int]:
        """The running session servers' pids among ``files`` (psmux_files), spares left out."""
        return {f["pid"] for s, f in files.items() if s != "__warm__" and f.get("runs")}

    def spares(self, folder: Path, listed: dict) -> dict:
        """psmux spare servers (``-s __warm__``) running from ``folder`` that serve no session."""
        sessions = self.session_pids(self.psmux_files(listed))
        return {k: p for k, p in self.in_folder(folder, listed).items() if p["Name"].lower() == "psmux.exe"
                and "__warm__" in (p["CommandLine"] or "") and k[0] not in sessions}

    def snapshot(self, folder: Path) -> dict[str, tuple[int, int, str]]:
        import hashlib
        files = {}
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                h = hashlib.sha256()
                with path.open("rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                st = path.stat()
                files[path.relative_to(folder).as_posix()] = (st.st_size, st.st_mtime_ns, h.hexdigest())
        return files

    def listing(self, folder: Path) -> dict[str, list[int]]:
        """Every file under ``folder``: its size and modification time."""
        files = {}
        for top, _, names in os.walk(folder):
            for name in names:
                path = os.path.join(top, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                files[os.path.relpath(path, folder)] = [st.st_size, st.st_mtime_ns]
        return files

    def wait_daemon(self, engine: Path, seconds: float = 240) -> dict | None:
        return wait_for(f"daemon from {engine.name}", seconds, lambda: self.daemon_of(engine))

    def wait_agent(self, seconds: float = 240) -> dict:
        return wait_for("Claude Code agent in the engine's psmux", seconds, self.agents) or {}

    # The phases

    def probe(self) -> None:
        """psmux 3.4.0's list-panes -a with one session suspended: exit status, time and what it lists."""
        import ctypes
        sock, busy, calm = f"probe{ID}", f"probe{ID}-busy", f"probe{ID}-calm"
        started, results = stamp(), {}
        exe = shutil.which("psmux")

        def mux(*args: str) -> dict:
            began = time.monotonic()
            done = subprocess.run([exe, "-L", sock, *args], capture_output=True, encoding="utf-8", errors="replace")
            return {"argv": "psmux -L " + sock + " " + " ".join(args), "exit": done.returncode,
                    "seconds": round(time.monotonic() - began, 3), "stdout": done.stdout.strip(),
                    "stderr": done.stderr.strip()[:300]}

        fmt = "#{session_name} #{pane_id} #{pane_pid}"
        results["version"] = subprocess.run([exe, "-V"], capture_output=True, encoding="utf-8").stdout.strip()
        results["new_calm"] = mux("new-session", "-d", "-s", calm)
        results["new_busy"] = mux("new-session", "-d", "-s", busy)
        results["listed_both"] = mux("list-panes", "-a", "-F", fmt)
        listed = procs()
        server = [k for k, p in listed.items() if p["Name"].lower() == "psmux.exe"
                  and f"-s {busy}" in (p["CommandLine"] or "") and " server " in f" {p['CommandLine']} "]
        results["busy_server"] = [f"{pid} {listed[(pid, b)]['CommandLine'][:160]}" for pid, b in server]
        if len(server) != 1:
            results["note"] = "the busy session's server wasn't found once: nothing suspended"
        else:
            pid = server[0][0]
            ntdll, kernel = ctypes.WinDLL("ntdll"), ctypes.WinDLL("kernel32")
            kernel.OpenProcess.restype = ctypes.c_void_p
            handle = kernel.OpenProcess(0x0800, False, pid)          # PROCESS_SUSPEND_RESUME
            try:
                results["suspend_status"] = ntdll.NtSuspendProcess(ctypes.c_void_p(handle))
                results["listed_suspended"] = mux("list-panes", "-a", "-F", fmt)
                results["sessions_suspended"] = mux("list-sessions")
                results["listed_suspended_again"] = mux("list-panes", "-a", "-F", fmt)
            finally:
                results["resume_status"] = ntdll.NtResumeProcess(ctypes.c_void_p(handle))
                kernel.CloseHandle(ctypes.c_void_p(handle))
            results["listed_resumed"] = mux("list-panes", "-a", "-F", fmt)
        for name in (busy, calm):
            results[f"kill_{name}"] = mux("kill-session", "-t", name)
        left = {k: p for k, p in procs().items() if p["Name"].lower() == "psmux.exe"
                and f"probe{ID}" in (p["CommandLine"] or "")}
        for (pid, began) in left:
            if (pid, began) in procs():
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        results["ended_by_pid_after_kill_session"] = [f"{pid} {p['CommandLine'][:160]}" for (pid, _), p in left.items()]
        suspended = results.get("listed_suspended", {})
        missing = suspended and suspended["exit"] == 0 and busy not in suspended["stdout"] and calm in suspended["stdout"]
        self.proof["probe_psmux_listing"] = {"ok": bool(missing), "started": started, "finished": stamp(),
                                             "results": results}
        self.save()
        print(json.dumps(results, indent=2), flush=True)

    def check_leftovers(self) -> list[str]:
        """The VM owner's leftover psmux servers (LEFTOVERS) and anything running from the install: none
        is this run's, so while any runs the run stops with nothing ended."""
        listed = procs()
        # The default server name's only (no -L): a spare (__warm__) of another server name is not one of them.
        roots = {k for k, p in listed.items() if p["Name"].lower() == "psmux.exe" and " -L " not in (p["CommandLine"] or "")
                 and any(f"server -s {name} " in f"{p['CommandLine'] or ''} " for name in LEFTOVERS)}
        running = self.in_folder(self.p["install"], listed)
        if roots or running:
            raise Stop(f"not this run's, and running: leftover psmux servers {shown(tree(roots, listed))}, from "
                       f"the install {shown(running)}: left as they are")
        return ["no leftover psmux server of the VM owner's runs, and nothing runs from the install"]

    def start_count_session(self, prompt: str = COUNT_TASK, name: str = "update proof") -> dict:
        got = self.call("/v1/sessions", {"repo": self.state["repo1"], "prompt": prompt, "name": name,
                                         "provider": "claude", "watch": False})
        root = got.get("id")
        if not root:
            raise Stop(f"no session started: {json.dumps(got)[:800]}")
        self.state["root1"] = root
        self.save()
        row = wait_for("session's Claude Code", 240, lambda: (lambda r: r if r.get("session_ref") and r.get("tmux_window")
                                                              else None)(self.root(root)))
        return row or self.root(root)

    def prep(self) -> None:
        started = stamp()
        work, install = self.p["work"], self.p["install"]
        work.mkdir(parents=True, exist_ok=True)
        notes = []
        copied = not self.p["backup"].exists()
        if copied:
            shutil.copytree(install, self.p["backup"])
            self.state["backup_made"] = stamp()
        count = sum(1 for f in self.p["backup"].rglob("*") if f.is_file())
        how = ("copied to" if copied else "not copied again: the app as it was before any run is kept, read only, in")
        notes.append(f"{install} {how} {self.p['backup']} ({count} files); installed when this run began: "
                     f"version {self.state.setdefault('before_version', self.version())}, engine\\"
                     f"{self.state.setdefault('before_build', self.build())}")
        notes += self.check_leftovers()
        self.state["old_install_seconds"] = self.install(self.p["old"])
        old = self.build()
        if not old:
            raise Stop("OLD's install has no engine\\BUILD")
        self.state["old_build"] = old
        notes.append(f"OLD installed in {self.state['old_install_seconds']} s: version {self.version()}, engine\\{old}")
        self.p["home"].mkdir(parents=True, exist_ok=True)
        # This run's home: no update offers from the site's feed in the middle of the checks.
        (self.p["home"] / "config.json").write_text(json.dumps({"app_updates": False}) + "\n", encoding="utf-8")
        repo = work / "repo1"
        demo = demo_for(repo, self.p["home"])
        if not repo.exists():
            demo.make_repo()
        # Else the workers update and daemon_stop ask for wait for disk and never start (run of 2026-12-08).
        lower_disk_floor(demo, repo)
        notes.append(f"{repo}'s config sets min_free_disk_gb {MIN_FREE_GB} (the VM had "
                     f"{round(shutil.disk_usage(repo).free / 2**30, 1)} GB free; brindle's default floor is 10 GB)")
        self.state["repo1"] = str(repo)
        self.save()
        opened = self.open_app()
        daemon = self.wait_daemon(self.engine(old))
        if not daemon:
            raise Stop(f"the app (OLD) started no daemon from engine\\{old}: {self.log_tail()}")
        notes.append(f"app opened, daemon pid {daemon['pid']} from engine\\{old} answered after "
                     f"{time.monotonic() - opened:.1f} s")
        row = self.start_count_session()
        agent = self.wait_agent()
        lines = wait_for("first line of count.txt", 240, lambda: self.counted() > 0)
        notes.append(f"session {row.get('id')} ({row.get('status')}), Claude Code session {row.get('session_ref')}, "
                     f"psmux window {row.get('tmux_window')}; claude.exe {shown(agent)}; count.txt "
                     f"{'has lines' if lines else 'has none yet'}")
        self.proof["prep"] = {"ok": bool(agent and lines), "observed": "; ".join(notes), "started": started,
                              "finished": stamp()}
        self.save()
        print("\n".join(notes), flush=True)

    def log_tail(self) -> str:
        logs = sorted(self.p["home"].glob("*.log"))
        return " | ".join(f"{log.name}: " + " / ".join(log.read_text(encoding="utf-8", errors="replace")
                                                      .splitlines()[-5:]) for log in logs)[:1500]

    def update(self) -> None:
        started = stamp()
        old, root = self.state["old_build"], self.state["root1"]
        old_folder = self.engine(old)
        busy, worker_file = self.start_worker("update")
        self.say(busy)
        queued_text, queued = self.queue_message("QUEUED-update")
        self.say(queued_text)
        # Two listings a few seconds apart: only what runs in both is watched across the install, so a one-shot
        # command (a daemon's `psmux list-panes`, a hook's python) that ends by itself is not counted as lost.
        first = procs()
        threading.Event().wait(5)
        listed = procs()
        before_files = self.snapshot(old_folder)
        from_old = {k: p for k, p in self.in_folder(old_folder, listed).items() if k in first}
        agent = {k: p for k, p in self.agents(listed).items() if k in first}
        daemon = self.daemon_of(old_folder)
        lines_before = self.counted()
        if not agent or not daemon:
            raise Stop(f"nothing to update under: daemon {daemon}, agents {shown(agent)}")
        keep = {**from_old, **agent}
        app = {k: p for k, p in self.apps(listed).items() if self.ours(k)}
        # Every process of the app's and the engine's, for gone_command_lines: what the app started (its views)
        # and what runs from the engine folders (the daemon, psmux servers, panes, agents, hooks).
        watched = {**tree(set(app) | set(self.in_folder(self.p["install"] / "engine", listed)), listed), **agent}
        spares_before = self.spares(old_folder, listed)
        files_before = self.psmux_files(listed)
        self.say(f"before: {len(from_old)} processes from engine\\{old} ({shown(from_old)}), agent {shown(agent)}, "
                 f"count.txt {lines_before} lines; OLD's psmux spares {shown(spares_before) or 'none'}; psmux files "
                 f"{files_before}")
        earlier = [s for s in self.proof.get("stopped", []) if s["phase"] == "update"]

        worker_id = self.worker_of("update")
        if not worker_id:
            raise Stop(f"setup: no worker of proof/worker-update found, though {worker_file} has lines")
        ids = [root, worker_id]

        def landing() -> tuple[bool, int, dict, float]:
            """Read right before the install that lands: whether the message still waits in the chat's queue,
            and the worker's lines (it must still be at its task): else nothing of them is tested. With the
            chat's and the worker's conversations then, and the time."""
            return (bool(self.rows("SELECT value FROM agent_marks WHERE agent_id = ? AND kind = 'chat-queue'", root)),
                    self.counted(worker_file), self.conversations(ids), time.time())

        still_queued, worker_at, conv_before, install_epoch = landing()
        # NEW's installer, silently, from this ssh session, with the app open on the desktop (another Windows
        # session): its hook ends the app there, or the run stops naming the app's session.
        mine = int(powershell("(Get-Process -Id $PID).SessionId"))
        app_sessions = sorted({p["SessionId"] for p in app.values()})
        installed_at = silent_at = stamp()
        began = time.monotonic()
        done = subprocess.run([str(self.p["new"]), "/S", "/UPDATE"], capture_output=True, encoding="utf-8",
                              errors="replace")
        silent_seconds = round(time.monotonic() - began, 1)
        message = (done.stdout + done.stderr).strip()
        silent_build, app_left = self.build(), {k: p for k, p in self.apps().items() if k in app}
        if done.returncode == 0:
            silent_ok = bool(app) and silent_build != old and not app_left
            silent_said = (f"from ssh (Windows session {mine}) with the app {shown(app)} open in session(s) "
                           f"{app_sessions}: NEW's /S /UPDATE exited 0 after {silent_seconds} s; engine\\BUILD "
                           f"{old} -> {silent_build}; the app {shown(app_left) or 'was ended'}")
            closed, seconds = "the installer's hook ended it", silent_seconds
        else:
            named = bool(app_sessions) and all(str(s) in message for s in app_sessions)
            silent_ok = named and silent_build == old
            silent_said = (f"from ssh (Windows session {mine}) with the app {shown(app)} open in session(s) "
                           f"{app_sessions}: NEW's /S /UPDATE exited {done.returncode} after {silent_seconds} s "
                           f"saying {message[:400]!r} ({'naming' if named else 'not naming'} the app's session); "
                           f"engine\\BUILD then {silent_build}; the app {shown(app_left) or 'not running'}")
        # Recorded now, with its own start: kept whatever the install after it does.
        self.record("silent_update_over_ssh", silent_ok, silent_said, silent_at, exit_code=done.returncode,
                    installer_output=message[:600])
        if done.returncode:
            closed = self.close_app()
            # The install that lands is this one: what it must find is read again right before it.
            still_queued, worker_at, conv_before, install_epoch = landing()
            installed_at = stamp()
            try:
                seconds = self.install(self.p["new"], "/UPDATE")
            except Stop as e:
                raise Stop(f"{e}; right after it engine\\BUILD names {self.build()}, the app "
                           f"{shown(self.apps()) or 'is not running'}") from None
            closed = f"the installer stopped, then the app closed as the updater's does ({closed})"
        unfinished = 0 < worker_at < WORKER_LINES
        new = self.build()
        listed = procs()
        after_files = self.snapshot(old_folder) if old_folder.exists() else {}
        changed = sorted(rel for rel, seen in before_files.items() if after_files.get(rel) != seen)
        lost = {k: p for k, p in keep.items() if k not in listed}
        app_after = self.apps(listed)
        # What each gone process was, so the record shows whose it was (a hook's, a view's, the session's).
        gone_lines = {f"{pid} {p['Name']}": (p["CommandLine"] or "")[:240]
                      for (pid, b), p in sorted(watched.items()) if (pid, b) not in listed}
        grew = self.samples(30, worker_file)
        lines_after = max(n for _, n, _ in grew)
        worker_during = grew[-1][2] > grew[0][2]
        self.state["new_build"] = new
        self.save()
        part_a = ("".join(f"An earlier run of this phase at {s['at']} stopped: {s['why']}. "
                          for s in earlier)
                  + f"The app open ({closed}), NEW installed over OLD with /S /UPDATE from ssh in {seconds} s at "
                  f"{installed_at}: engine\\BUILD {old} -> "
                  f"{new}; of the {len(keep)} processes running from engine\\{old} and the agent, "
                  f"{len(keep) - len(lost)} are the same running processes after it"
                  + (f", gone: {shown(lost)}" if lost else "")
                  + f"; of the {len(watched)} processes of the app's and the engine's, gone: "
                  f"{gone_lines or 'none'}; files of engine\\{old} changed: {changed[:10] if changed else 'none'} "
                  f"(of {len(before_files)}); the app {'was running after it' if app_after else 'was not running after it'}; "
                  f"count.txt {lines_before} lines before, {lines_after} 30 s after; {worker_file} had {worker_at} of "
                  f"{WORKER_LINES} lines as it began ({'the worker had not finished' if unfinished else 'the worker was not mid-task'}), "
                  f"{grew[0][2]} -> {grew[-1][2]} over those 30 s; the queued message "
                  f"{'still waited in the queue as the update began' if still_queued else 'was no longer queued as the update began'}")
        self.say(part_a)
        # The updater restarts the app: it hands the session over to NEW's daemon.
        opened_at = time.time()
        opened = self.open_app()
        new_daemon = self.wait_daemon(self.engine(new))
        answered = round(time.monotonic() - opened, 1)
        handed = {"new_daemon": None}
        if new_daemon:
            handed["new_daemon"] = f"pid {new_daemon['pid']} from engine\\{new}, answering {answered} s after the app opened"
        files_after = self.psmux_files()
        old_gone = wait_for("old daemon exit", 120, lambda: daemon["pid"] not in {pid for pid, _ in procs()})
        # Once OLD's daemon has gone, whichever Claude Code runs the session: the same (adopted) or a resumed one.
        new_agent = wait_for("agent under NEW's daemon", 300,
                             lambda: self.agents() if daemon["pid"] not in {pid for pid, _ in procs()} else None)
        # A status read before NEW's recovery has reconciled the session is OLD's (run 2 read 'paused' 1.8 s
        # before the reconcile; run 3's first reads were OLD's 'processing'): only a status NEW's daemon wrote
        # (an agent.status event since that daemon began, Windows' own start time) counts, and only a true one
        # (idle, processing, waiting): not starting, paused or 'unknown' (a live pane kept, its screen unread).
        # It is read from brindle's events in the main thread: nothing runs aside that could end unseen.
        new_began = next((b for (pid, b) in procs() if new_daemon and pid == new_daemon["pid"]), 0)
        new_since = new_began / 1e7 - 11644473600 if new_began else opened_at

        def true_status() -> bool:
            for i in ids:
                written = self.status_events(i, new_since)
                if not written or written[-1][1] not in TRUE or self.root(i).get("status") not in TRUE:
                    return False
            return True

        settled = bool(wait_for("a true status written by NEW for the chat and the worker", 300, true_status))
        rows = {i: self.root(i) for i in ids}
        agents_live = self.agents()
        kept = bool(agent) and set(agent) <= set(new_agent or {}) and set(agent) <= set(agents_live)
        # Which hand-over ran: OLD's pause finished (session.paused recorded since the install) and NEW
        # relaunched the agents into their conversations, or the pause was cut short and NEW kept their panes.
        paused_at = self.session_events(root, "session.paused", install_epoch)
        # agents.resume publishes session.resumed last, after the workers' launches and the queued tasks' restart:
        # run 4 read it 1.0 s before it was written. On that path it is waited for, as long as the status was.
        resumed_at = (wait_for("session.resumed", 300, lambda: self.session_events(root, "session.resumed",
                                                                                   install_epoch)) or []
                      if paused_at else self.session_events(root, "session.resumed", install_epoch))
        path = "relaunched" if paused_at else "kept"
        # A relaunch records the agent's status itself before Claude Code starts (agents._launch: 'Recorded before
        # launching'), so a status read then is the launch's (run 4's worker: 'processing' 1.7 s before its
        # conversation was resumed). On that path each agent's status counts only once read after session.resumed
        # and after its relaunched conversation's first hook (its transcript's first hook_* record since NEW's
        # daemon began), when what the status says comes from the agent's own hooks.
        hooks: dict[str, float | None] = {i: None for i in ids}
        after_hook: dict[str, tuple[float, str]] = {}

        def read_after_hook() -> bool:
            hooks.update(self.first_hooks(ids, new_since))
            if not resumed_at or not all(hooks.values()):
                return False
            for i in ids:
                status = self.root(i).get("status")
                if i not in after_hook and status in TRUE:
                    after_hook[i] = (round(time.time() - opened_at, 1), status)
            return len(after_hook) == len(ids)

        if path == "relaunched":
            wait_for("a true status read after session.resumed and each agent's first hook under NEW", 300,
                     read_after_hook)
        agent_status_ok = len(after_hook) == len(ids)
        on, carried, came = self.after_resume(worker_file, "QUEUED-update")
        conv_after = self.conversations(ids)
        statuses = {i: [(round(t - opened_at, 1), s) for t, s in self.status_events(i, opened_at)] for i in ids}
        no_unknown = all(self.root(i).get("status") != "unknown" for i in ids)
        order_ok, order_said = self.in_order(worker_file)
        # The same conversation, not a fresh one: every hook writes Claude Code's session id into session_ref
        # (agents.handle_hook), so a relaunch that began a new conversation would show a new one once it has run
        # a turn (a 'processing' NEW's daemon recorded); unchanged, the relaunch resumed it (--resume).
        turned = {i: any(s == "processing" for _, s in self.status_events(i, new_since)) for i in ids}
        same_conv = all(conv_before[i]["session_ref"] and conv_after[i]["session_ref"] == conv_before[i]["session_ref"]
                        for i in ids)
        resume_flags = {f"{pid} {p['Name']}": any(conv_before[i]["session_ref"] and conv_before[i]["session_ref"]
                                                  in (p["CommandLine"] or "") for i in ids)
                        for (pid, _), p in sorted(agents_live.items())}
        if path == "relaunched":
            handover_ok = (bool(resumed_at) and same_conv and all(turned.values()) and settled and agent_status_ok
                           and no_unknown)
            required = ("session.resumed recorded, the same Claude Code conversations (session_ref unchanged after "
                        "a turn under NEW), a true status written by NEW and, for each agent, one read after "
                        "session.resumed and its relaunched conversation's first hook, no 'unknown' left")
        else:
            handover_ok = kept and settled and no_unknown
            required = ("the same claude.exe processes, a true status written by NEW, no 'unknown' left")
        names = {root: "chat", worker_id: "worker"}
        timeline = "; ".join(names[i] + " " + (", ".join(f"{s} at {t} s" for t, s in statuses[i]) or "none")
                             for i in ids)
        now_status = ", ".join(f"{names[i]} {rows[i].get('status')}" for i in ids)
        hooked_said = ("first hook of each relaunched conversation: "
                       + ", ".join(f"{names[i]} " + (f"at {round(hooks[i] - opened_at, 1)} s" if hooks[i] else "none")
                                   for i in ids)
                       + "; status read after it and session.resumed: "
                       + (", ".join(f"{names[i]} " + (f"{after_hook[i][1]} at {after_hook[i][0]} s" if i in after_hook
                                                      else "none within 300 s") for i in ids)
                          if path == "relaunched" else "not asked (no relaunch)"))
        convs = "; ".join(f"{names[i]} {conv_before[i]['session_ref']} ({conv_before[i]['transcript_bytes']} bytes) "
                          f"-> {conv_after[i]['session_ref']} ({conv_after[i]['transcript_bytes']} bytes), "
                          + ("a turn under NEW" if turned[i] else "no turn under NEW") for i in ids)
        part_b = (f"app opened again (NEW): daemon {handed['new_daemon']}; OLD's daemon pid {daemon['pid']} "
                  f"{'exited' if old_gone else 'still runs'}. Hand-over path: {path} ("
                  + (f"OLD's pause finished: session.paused at {[round(t - opened_at, 1) for t in paused_at]} s "
                     f"after the app opened, session.resumed at {[round(t - opened_at, 1) for t in resumed_at] or 'none'}"
                     if paused_at else "no session.paused recorded since the install: OLD's pause was cut short")
                  + f"; required: {required}). The session's claude.exe {shown(agent)} -> {shown(new_agent or {})} "
                  f"once OLD's daemon had gone, {shown(agents_live)} once the status was true "
                  f"({'the same processes' if kept else 'not the same processes'}; command line naming its "
                  f"conversation: {resume_flags}); statuses after the app opened (NEW's daemon answering at "
                  f"{answered} s): {timeline}; "
                  + ("a true status written by NEW for both" if settled else
                     "no true status written by NEW for both within 300 s")
                  + f" ({now_status}), {'no' if no_unknown else 'an'} 'unknown' left at the end; conversations {convs}"
                  f" ({'the same conversations' if same_conv else 'not the same conversations'}); {hooked_said}; "
                  f"{order_said} ({'in order: nothing lost, no restart' if order_ok else 'not in order'}); {on}")
        self.say(part_b)
        # The session carries on without loss: its worker's work, through the install and after the hand-over (in
        # order, from where it was), and the message queued for its chat is delivered; with what the path that
        # ran requires. The chat's own cut-short turn waits at its prompt by design (observed).
        ok = (not lost and not changed and lines_after > lines_before and worker_during and bool(new) and new != old
              and bool(new_agent) and handover_ok and carried and order_ok and unfinished
              and queued.get("status") == "queued" and still_queued and came)
        self.record("update_while_running", ok, part_a + ". Then: " + part_b, started,
                    old_build=old, new_build=new, count_samples=grew, handover_path=path,
                    status_after_open={names[i]: statuses[i] for i in ids},
                    new_daemon_answered_after_open=answered, agents_kept_across_handover=kept,
                    conversations_before={names[i]: conv_before[i] for i in ids},
                    conversations_after={names[i]: conv_after[i] for i in ids},
                    same_conversations=same_conv, worker_output_in_order=order_ok,
                    first_hook_after_relaunch={names[i]: hooks[i] and round(hooks[i] - opened_at, 1) for i in ids},
                    status_after_resume_and_hook={names[i]: after_hook.get(i) for i in ids},
                    gone_command_lines=gone_lines, worker_lines_at_install=worker_at,
                    work_continued_during_install=worker_during, worker_continued_after_handover=carried,
                    queued_message_delivered_after_handover=came,
                    chat_count_continued_during_install=lines_after > lines_before)
        self.old_engine_gone(old_folder, spares_before, files_before, files_after)

    def reset(self) -> None:
        """OLD again, with the session live, after an update run that was cut short (for a clean rerun of
        update): the app closed, the running daemon stopped with its own engine's `brindle daemon stop`
        (pausing the session), this run's psmux server ended, OLD installed (/S), the app opened (OLD's
        sweep removes NEW's folder) and the session resumed."""
        started, said = stamp(), []
        said.append(f"app ended: {self.close_app() or 'none running'}")
        info = self.info() or {}
        listed = procs()
        image = next((p["ExecutablePath"] for (pid, _), p in listed.items() if pid == info.get("pid")), None)
        if image and inside(image, self.p["install"] / "engine"):
            engine = Path(image).parents[1]
            before = {k: p for k, p in self.engine_tree(listed).items() if k[0] != info["pid"]}
            done = self.brindle(engine, "daemon", "stop")
            wait_for("daemon exit", 120, lambda: info["pid"] not in {pid for pid, _ in procs()})
            outlived = {k: p for k, p in before.items() if k in procs()}
            said.append(f"daemon {info['pid']} (engine\\{engine.name}) stopped: exit {done.returncode}; of its "
                        f"{len(before)} session processes, outlived it: {shown(outlived) or 'none'}")
            subprocess.run([str(engine / "bin" / "psmux.exe"), "-L", self.socket, "kill-server"], capture_output=True)
        wait_for("nothing running from the engines", 60, lambda: not self.in_folder(self.p["install"] / "engine"))
        for key, p in sorted(self.in_folder(self.p["install"] / "engine").items()):
            if key in self.in_folder(self.p["install"] / "engine"):
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(key[0])], capture_output=True)
                said.append(f"ended {key[0]} {p['Name']} by pid")
        seconds = self.install(self.p["old"])
        old = self.build()
        if old != self.state["old_build"]:
            raise Stop(f"OLD's install names engine\\{old}, not {self.state['old_build']}")
        said.append(f"OLD installed again in {seconds} s (engine\\{old}), the engines folder holds "
                    f"{sorted(os.listdir(self.p['install'] / 'engine'))}")
        opened = self.open_app()
        daemon = self.wait_daemon(self.engine(old))
        answered = round(time.monotonic() - opened, 1)
        if daemon and self.state.get("root1") in self.state.get("ended_sessions", []):
            # old_engine_gone closed update's session: update needs a live one under OLD, as prep starts it.
            ended = self.state["root1"]
            row = self.start_count_session()
            said.append(f"update's session {ended} was closed (old_engine_gone): session {row.get('id')} started "
                        f"under OLD as prep starts it, Claude Code session {row.get('session_ref')}")
        agent = self.wait_agent(300)
        said.append(f"app opened: daemon {daemon and daemon['pid']} answering after {answered} s; the "
                    f"session's agent {shown(agent) or 'not back'} (status {self.root(self.state['root1']).get('status')}); "
                    f"engines folder now {sorted(os.listdir(self.p['install'] / 'engine'))}")
        self.proof.setdefault("resets", []).append({"started": started, "finished": stamp(), "observed": "; ".join(said)})
        self.save()
        print("\n".join(said), flush=True)

    def old_engine_gone(self, old_folder: Path, spares_before: dict, files_before: dict, files_after: dict) -> None:
        """OLD's folder is legitimately in use while the sessions OLD started live: their psmux servers, the
        runners, MCP servers and hooks in their panes run from it, and those servers start their own spare
        again. What runs from it then is recorded, as information. NEW's daemon must have ended OLD's spare
        seen before the install. Then the sessions are ended as a person ends them (closed in the app,
        /v1/sessions/<id>/close): within a cull sweep nothing may run from OLD's folder (NEW ends any spare
        left), and the folder must be gone at the next app launch. The race of a spare a client claims as
        NEW ends it is recorded as far as it shows."""
        started = stamp()
        listed = procs()
        live = self.in_folder(old_folder, listed)
        servers = self.session_pids(self.psmux_files(listed))
        # Still a spare (serving no session): one a client has claimed since is a live session's, not left.
        spare_left = {k: p for k, p in spares_before.items() if k in self.spares(old_folder, listed)}
        claimed_before = {s: f for s, f in files_before.items() if s != "__warm__" and f.get("started_as_spare")}
        claimed_after = {s: files_after.get(s, {"runs": False}) for s in claimed_before}
        said = [f"OLD's psmux spares before the install: {shown(spares_before) or 'none seen'}; still running after "
                f"the hand-over: {shown(spare_left) or 'none'}",
                f"while the sessions OLD started live (information): running from engine\\{old_folder.name}: "
                f"{shown(live) or 'nothing'}, of which live sessions' psmux servers: "
                f"{shown({k: p for k, p in live.items() if k[0] in servers}) or 'none'}, spares: "
                f"{shown(self.spares(old_folder, listed)) or 'none'}",
                f"race (a spare a client claims as NEW's daemon ends it): this run's psmux files before the install "
                f"{files_before}, right after NEW's daemon answered {files_after}; sessions running in a claimed spare "
                f"before: {sorted(claimed_before) or 'none'}"
                + (f", after NEW's daemon started: {claimed_after}" if claimed_before else "")
                + "; a claim at the very moment NEW's daemon ends the spare could not be brought about or seen"]
        # Ended as a person ends them: every session of this run's home still open, closed in the app's way.
        roots = [r["id"] for r in self.rows("SELECT id FROM agents WHERE parent_id IS NULL AND mode = 'interactive' "
                                            "AND status != 'done' AND dismissed_at IS NULL")]
        closed = []
        for root_id in roots:
            try:
                got = self.call(f"/v1/sessions/{root_id}/close", {})
                closed.append(root_id)
                said.append(f"session {root_id} closed: {got}")
            except Exception as e:  # noqa: BLE001 - said, and the check can't pass
                said.append(f"session {root_id} not closed: {type(e).__name__}: {e}")
        self.state["ended_sessions"] = sorted(set(self.state.get("ended_sessions", [])) | set(closed))
        self.save()
        ended = stamp()
        # NEW's cull sweep (lifecycle.CULL_EVERY, 60 s) ends a spare left; three of them are allowed for.
        settled = wait_for(f"nothing running from {old_folder.name}", 180, lambda: not self.in_folder(old_folder))
        left = self.in_folder(old_folder)
        said.append(f"sessions ended at {ended}; within 180 s after: running from engine\\{old_folder.name}: "
                    f"{shown(left) or 'nothing'}"
                    + (f" ({'; '.join((p['CommandLine'] or '')[:160] for p in left.values())})" if left else ""))
        gone = not old_folder.exists()
        if not gone and settled:
            before = (self.info() or {}).get("pid")
            self.say(f"closing the app ({self.close_app()}) and opening it again")
            opened = self.open_app()
            daemon = self.wait_daemon(self.engine())
            answered = round(time.monotonic() - opened, 1)
            gone = bool(wait_for(f"{old_folder.name} removed", 90, lambda: not old_folder.exists()))
            # On Windows the daemon outlives the app: the next launch may find the same one running.
            which = ("the same daemon, still running" if daemon and daemon["pid"] == before
                     else f"answering {answered} s after the app opened")
            said.append(f"next launch: daemon {daemon and daemon['pid']} ({which}), "
                        f"engine\\{old_folder.name} {'gone' if gone else 'still there: ' + str(sorted(os.listdir(old_folder))[:8])}")
        elif not gone:
            said.append("something still runs from it, so no launch at which nothing ran from it was seen: "
                        "its removal is not shown")
        engines = sorted(os.listdir(self.p["install"] / "engine"))
        said.append(f"engine folder now holds {engines}")
        if spare_left or len(closed) != len(roots) or not settled or not gone:
            ok = False
        elif not spares_before:
            said.append("no OLD spare was seen before the install, so NEW ending one is not shown")
            ok = None
        else:
            ok = True
        self.record("old_engine_gone", ok, "; ".join(said), started, spares_before=shown(spares_before),
                    spares_left=shown(spare_left), psmux_files_before=files_before, psmux_files_after=files_after,
                    running_while_sessions_lived=shown(live), sessions_ended=closed, running_after_end=shown(left))

    def daemon_stop(self) -> None:
        started = stamp()
        engine, root = self.engine(), self.state["root1"]
        daemon = self.daemon_of(engine)
        setup = []
        if daemon and root in self.state.get("ended_sessions", []):
            # old_engine_gone ended update's session: this phase starts its own, under NEW.
            row = self.start_count_session(READY_TASK, "daemon stop proof")
            root = self.state["root1"]
            setup.append(f"update's session was ended (old_engine_gone): session {root} started under NEW, Claude "
                         f"Code session {row.get('session_ref')}")
        agent = self.agents()
        if not daemon or not agent:
            raise Stop(f"no live session on NEW to stop under: daemon {daemon}, agents {shown(agent)}")
        # The repo's config allows one worker at once (max_agents 1): a worker of the session's still running
        # (one still waiting on its review and merge, as in run 2) would get the new one's task cancelled.
        if not wait_for("the session's earlier workers finished and merged", 900,
                        lambda: not self.earlier_workers(root)):
            raise Stop(f"setup: the session's earlier workers {self.earlier_workers(root)} were still running after "
                       f"900 s, so this phase's worker could not start")
        setup.append("no earlier worker of the session running")
        busy, worker_file = self.start_worker("stop")
        busy = "; ".join([*setup, busy])
        queued_text, queued = self.queue_message("QUEUED-stop")
        busy += f"; {queued_text}"
        still_queued = bool(self.rows("SELECT value FROM agent_marks WHERE agent_id = ? AND kind = 'chat-queue'",
                                      root))
        # The worker must be at its task as the stop lands, or the phase tests nothing: its set-up failed.
        worker_at = self.counted(worker_file)
        if not 0 < worker_at < WORKER_LINES:
            raise Stop(f"setup: {worker_file} had {worker_at} of {WORKER_LINES} lines before the stop, so its worker "
                       f"was not mid-task ({busy})")
        closed = self.close_app()      # so the app starts no daemon while this one stops
        worker_at = self.counted(worker_file)
        unfinished = 0 < worker_at < WORKER_LINES
        if not unfinished:
            self.open_app()
            raise Stop(f"setup: {worker_file} had {worker_at} of {WORKER_LINES} lines once the app had closed, so its "
                       f"worker was not mid-task as the stop was to land; the app opened again ({busy})")
        busy += (f"; {worker_file} had {worker_at} of {WORKER_LINES} lines as the stop began "
                 f"(the worker had not finished)")
        listed = procs()
        before = self.engine_tree(listed)
        sessions = {k: p for k, p in before.items() if k[0] != daemon["pid"]}
        self.say(f"before: daemon {daemon['pid']}, {len(sessions)} session processes {shown(sessions)}")
        began = time.monotonic()
        done = self.brindle(engine, "daemon", "stop")
        took = round(time.monotonic() - began, 1)
        exited = wait_for("daemon exit", 120, lambda: daemon["pid"] not in {pid for pid, _ in procs()})
        at_exit = procs()
        outlived = {k: sessions[k] for k in sessions if k in at_exit}
        # psmux's spare servers (__warm__) and their own shells: no session's, whichever build started them.
        # A spare's tree that runs an agent or python is no spare's: it is counted as the session's.
        warm_roots = {k for k, p in sessions.items() if "__warm__" in (p["CommandLine"] or "")}
        warm_roots = {k for k in warm_roots
                      if not {p["Name"].lower() for p in tree({k}, listed).values()} & {"claude.exe", "python.exe"}}
        spares = tree(warm_roots, listed)
        warm = {k: p for k, p in outlived.items() if k in spares}
        spare_text = ", ".join(f"{pid} {p['Name']}" + (f" from {p['ExecutablePath']}" if p["Name"].lower() == "psmux.exe" else "")
                               for (pid, _), p in sorted(warm.items()))
        real = {k: p for k, p in outlived.items() if k not in warm}
        status = self.root(root).get("status")
        said = (f"{busy}; app closed first ({closed}); `brindle daemon stop` (engine\\{engine.name}) exited {done.returncode} "
                f"after {took} s ({(done.stdout + done.stderr).strip()[-200:]}); the daemon "
                f"{'exited' if exited else 'still runs'}; of {len(sessions)} session processes, outlived it: "
                f"{shown(real) or 'none'}" + (f" (psmux's spare server and its shells: {spare_text})" if warm else "")
                + f"; session status {status}")
        self.say(said)
        opened = self.open_app()
        new = self.wait_daemon(engine)
        answered = round(time.monotonic() - opened, 1)
        resumed = wait_for("resumed agent", 300, lambda: {k: p for k, p in self.agents().items() if k not in agent})
        row = self.root(root)
        on, carried, came = self.after_resume(worker_file, "QUEUED-stop")
        said += (f". App opened again: daemon {new and new['pid']} answering after {answered} s, the session's "
                 f"agents {shown(resumed or {}) or 'not back'}, status {row.get('status')}; {on}")
        # The session carries on after the resume: its worker's work goes on and the queued message is delivered.
        ok = (bool(exited) and not real and bool(resumed) and done.returncode == 0 and carried and unfinished
              and queued.get("status") == "queued" and still_queued and came)
        self.record("daemon_stop_pauses", ok, said, started, worker_lines_at_stop=worker_at,
                    worker_continued_after_resume=carried,
                    queued_message_delivered_after_resume=came, queued_at_stop=still_queued,
                    psmux_spare_outlived=shown(warm))

    def uninstall(self) -> None:
        started = stamp()
        install, engine = self.p["install"], self.engine()
        daemon, agent, app = self.daemon_of(engine), self.agents(), self.apps()
        self.say(f"before: app {shown(app)}, daemon {daemon and daemon['pid']}, agents {shown(agent)}")
        self.say("listing ~/.brindle")
        home_before = self.listing(self.p["profile_home"])
        listed = procs()
        ours = tree(set(app) | set(self.in_folder(install / "engine", listed)), listed)
        attempts = []

        def finished():
            now = procs()
            running = [p for p in now.values() if "~nsu" in (p["ExecutablePath"] or "").lower()]
            return not running and not install.exists() and not self.version()

        began = time.monotonic()
        # From this ssh session, silently (no box ticked), with the app open on the desktop (another Windows
        # session). The uninstaller starts a copy of itself and exits: its output goes to a file, not a pipe
        # that copy would hold open.
        mine = int(powershell("(Get-Process -Id $PID).SessionId"))
        app_sessions = sorted({p["SessionId"] for k, p in app.items() if self.ours(k)})
        out = self.p["work"] / "uninstall-output.txt"
        silent_at = stamp()
        with out.open("w", encoding="utf-8") as sink:
            first = subprocess.run([str(install / "uninstall.exe"), "/S"], stdout=sink, stderr=subprocess.STDOUT)
        done = wait_for("uninstaller to finish", 300, finished)
        message = out.read_text(encoding="utf-8", errors="replace").strip()
        silent_said = (f"from ssh (Windows session {mine}) with the app {shown(app)} open in session(s) {app_sessions}: "
                       f"uninstall.exe /S exited {first.returncode}"
                       + (f" saying {message[:400]!r}" if message else "")
                       + ("; the uninstall finished" if done else
                          f"; not finished after 300 s: {install} {'there' if install.exists() else 'gone'}, the app "
                          f"{shown(self.apps()) or 'not running'}"))
        self.record("silent_uninstall_over_ssh", bool(app) and bool(done), silent_said, silent_at,
                    exit_code=first.returncode, uninstaller_output=message[:600])
        attempts.append({"how": "uninstall.exe /S over ssh, the app open on the desktop", "at": stamp(),
                         "result": "finished" if done else silent_said[-300:]})
        if not done and install.exists():
            # As a person would: from the signed-in desktop, silently (no box ticked, no dialog).
            script, task = self.p["work"] / "uninstall.cmd", f"{self.task}-uninstall"
            script.write_text(f'@"{install / "uninstall.exe"}" /S\r\n', encoding="utf-8")
            powershell(f"Register-ScheduledTask -TaskName '{task}' -Force -Action (New-ScheduledTaskAction -Execute '{script}') "
                       "-Principal (New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive) | Out-Null; "
                       f"Start-ScheduledTask -TaskName '{task}'")
            done = wait_for("uninstaller to finish", 300, finished)
            powershell(f"Unregister-ScheduledTask -TaskName '{task}' -Confirm:$false -ErrorAction SilentlyContinue; exit 0")
            attempts.append({"how": "uninstall.exe /S from the signed-in desktop (a scheduled task)",
                             "at": stamp(), "result": "finished" if done else
                             f"not finished after 300 s: {install} {'there' if install.exists() else 'gone'}, app "
                             f"{shown(self.apps()) or 'not running'}"})
        if not done and install.exists():
            closed = self.close_app()
            subprocess.run([str(install / "uninstall.exe"), "/S"])
            done = wait_for("uninstaller to finish", 300, finished)
            attempts.append({"how": f"the app closed first ({closed}), then uninstall.exe /S over ssh", "at": stamp(),
                             "result": "finished" if done else "not finished after 300 s"})
        took = round(time.monotonic() - began, 1)
        now = procs()
        left = {k: p for k, p in ours.items() if k in now}
        left_core = {k: p for k, p in left.items() if p["Name"].lower() in ("brindle.exe", "brindle-desktop.exe",
                                                                             "python.exe", "psmux.exe")}
        in_install = self.in_folder(install, now)
        self.say("listing ~/.brindle again")
        home_after = self.listing(self.p["profile_home"])
        missing = sorted(set(home_before) - set(home_after))
        added = sorted(set(home_after) - set(home_before))
        changed = sorted(rel for rel in set(home_before) & set(home_after) if home_before[rel] != home_after[rel])
        said = ("Attempts: " + " | ".join(f"{a['at']} {a['how']}: {a['result'][:200]}" for a in attempts) + ". "
                f"The uninstall (delete-data box unticked) took {took} s"
                f"{'' if done else ' and had not finished'}: {install} {'is gone' if not install.exists() else 'is still there: ' + str(sorted(os.listdir(install))[:8])}, "
                f"the uninstall entry {'is gone' if not self.version() else 'is still there'}; ~/.brindle: "
                f"{len(home_before)} files before, {len(home_after)} after, missing {len(missing)} {missing[:5]}, "
                f"added {len(added)} {added[:5]}, size or time changed {len(changed)} {changed[:5]}; of the "
                f"{len(ours)} processes the app had started (the app, the daemon, psmux servers incl. its spare, panes, "
                f"agents), left: {shown(left) or 'none'}; still running from the install folder: "
                f"{shown(in_install) or 'none'}")
        ok = not install.exists() and not missing and not left_core and not in_install and bool(done)
        self.record("uninstall_keeps_data", ok, said, started, attempts=attempts,
                    left_other=shown({k: p for k, p in left.items() if k not in left_core}))

    def arm64(self) -> None:
        started = stamp()
        prev = self.proof.get("arm64_in_use", {})
        earlier = list(prev.get("earlier_runs", []))
        build = self.build()
        if build and build == self.state.get("new_build") and self.apps() and prev.get("seconds"):
            # A rerun of the flow: NEW is installed and open from the run before, whose figures stand.
            earlier.append({"started": prev["started"], "ok": prev["ok"], "observed": prev["observed"][:1500]})
            seconds, app_seen, ready = (prev["seconds"][k] for k in ("install", "app_process", "app_startup_to_daemon"))
            installed = f"NEW installed again in {seconds} s at {prev['started']} (that run's figures)"
            stuck = self.state.get("root2")
            if stuck:
                try:
                    self.call(f"/v1/sessions/{stuck}/close", {})
                except Exception as e:  # noqa: BLE001
                    print(f"     session {stuck} not closed: {e}", flush=True)
        else:
            seconds = self.install(self.p["new"])
            build = self.build()
            opened = self.open_app()
            wait_for("app process", 120, self.apps)
            app_seen = round(time.monotonic() - opened, 1)
            daemon = self.wait_daemon(self.engine(build))
            ready = round(time.monotonic() - opened, 1)
            if not daemon:
                raise Stop(f"the reinstalled app started no daemon: {self.log_tail()}")
            installed = f"NEW installed again in {seconds} s"
        engine = self.engine(build)
        # A folder no earlier run used: an earlier flow's may still be some process's working folder.
        repo = next(self.p["work"] / f"repo{n}" for n in range(2, 100) if not (self.p["work"] / f"repo{n}").exists())
        demo = demo_for(repo, self.p["home"])
        demo.info = self.info()
        demo.make_repo()
        lower_disk_floor(demo, repo)
        free_gb = round(shutil.disk_usage(repo).free / 2**30, 1)
        flow = time.monotonic()
        steps = []
        try:
            for name, step in (("session", demo.start_session), ("assigned", demo.assigned),
                               ("reported", demo.reported), ("reviewed", demo.reviewed), ("merged", demo.merged),
                               ("on the session branch", demo.on_branch)):
                steps.append(f"{name} at {time.monotonic() - flow:.0f} s: {step()}")
            merged = True
        except Exception as e:  # noqa: BLE001 - a step that failed is the result
            steps.append(f"failed: {type(e).__name__}: {e}")
            merged = False
        flow_seconds = round(time.monotonic() - flow, 1)
        self.state["root2"] = getattr(demo, "root", "")
        self.save()
        timed = []
        for _ in range(3):
            began = time.monotonic()
            done = self.brindle(engine, "--version")
            timed.append(round(time.monotonic() - began, 2))
        command = f"engine\\{build}\\python\\python.exe -I -B -m brindle --version ({done.stdout.strip()[-40:]})"
        said = (f"{installed} (engine\\{build}); app process after {app_seen} s, its daemon answering after {ready} s; "
                f"supervisor flow in {repo} (its config's min_free_disk_gb {MIN_FREE_GB}: the VM had {free_gb} GB free): "
                + " | ".join(steps) + f"; whole flow {flow_seconds} s; fixed command {command}: {timed} s")
        self.record("arm64_in_use", merged, said, started,
                    seconds={"install": seconds, "app_process": app_seen, "app_startup_to_daemon": ready,
                             "assign_to_merge_flow": flow_seconds, "fixed_command": timed, "fixed_command_x64": None},
                    fixed_command=command, earlier_runs=earlier)

    def restore(self) -> None:
        started = stamp()
        said = []
        engine = self.engine()
        for key in ("root1", "root2"):
            root = self.state.get(key)
            if root and self.daemon_of(engine):
                try:
                    self.call(f"/v1/sessions/{root}/close", {})
                    said.append(f"session {root} closed")
                except Exception as e:  # noqa: BLE001
                    said.append(f"session {root} not closed: {e}")
        if engine.exists():
            # Tasks still queued in this run's own home (an earlier flow's assign waiting for disk) are cancelled.
            cancel = ("from brindle import tasks\nfrom brindle.db import DB\ndb = DB()\n"
                      "for t in db.conn.execute(\"SELECT id, caller_id FROM tasks WHERE state='pending'\").fetchall():\n"
                      "    print(tasks.cancel(db, db.get_agent(t[1]) if t[1] else None, t[0], 'the real-machine run ended'))\n")
            done = subprocess.run([str(engine / "python" / "python.exe"), "-I", "-B", "-c", cancel],
                                  env=self.engine_env(engine), cwd=str(self.p["work"]), capture_output=True,
                                  encoding="utf-8", errors="replace")
            said.append(f"queued tasks: {(done.stdout or done.stderr).strip()[-300:] or 'none'}")
        said.append(f"app ended: {self.close_app() or 'none running'}")
        if engine.exists():
            done = self.brindle(engine, "daemon", "stop")
            said.append(f"daemon stop: exit {done.returncode}")
            psmux = engine / "bin" / "psmux.exe"
            done = subprocess.run([str(psmux), "-L", self.socket, "kill-server"], capture_output=True)
            said.append(f"psmux -L {self.socket} kill-server: exit {done.returncode}")
        powershell(f"Unregister-ScheduledTask -TaskName '{self.task}' -Confirm:$false -ErrorAction SilentlyContinue; exit 0")
        said.append(f"scheduled task {self.task} removed")
        wait_for("this run's processes to end", 60, lambda: not self.mine())
        left = self.mine()
        for key in sorted(left):
            now = procs()
            if key in now and key in self.mine(now):
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(key[0])], capture_output=True)
                said.append(f"ended {key[0]} {now[key]['Name']} by pid")
        listed = procs()
        left = self.mine(listed)
        # The VM owner's own Claude Code: claude.exe started from PowerShell, never this run's.
        owners = {k: p for k, p in listed.items() if p["Name"].lower() == "claude.exe" and k not in left
                  and any(q["Name"].lower() in ("powershell.exe", "pwsh.exe")
                          for (pid, _), q in listed.items() if pid == p["ParentProcessId"])}
        engines = sorted(os.listdir(self.p["install"] / "engine")) if (self.p["install"] / "engine").exists() else []
        end = (f"installed: brindle {self.version()} (engine\\{self.build()}; engine folder holds {engines}) in "
               f"{self.p['install']}; the app as it was before the checks is kept in {self.p['backup']}; processes "
               f"of this run's left: {shown(left) or 'none'}; the VM owner's Claude Code started from PowerShell: "
               f"{shown(owners) or 'none running'}; this run's sessions used their own home {self.p['home']}, and "
               f"~/.brindle's listing was compared only across the uninstall (uninstall_keeps_data)")
        said.append(end)
        self.proof["end_state"] = {"ok": not left, "observed": end, "steps": said, "started": started,
                                   "finished": stamp()}
        self.save()
        print("\n".join(said), flush=True)

    def mine(self, listed: dict | None = None) -> dict:
        """What this run started and may still run: anything from the install's engine or this run's folder,
        the app, and what they started; psmux servers of this run's own server names."""
        listed = listed or procs()
        app = str(self.app_exe()).casefold()
        roots = {k for k, p in listed.items()
                 if inside(p["ExecutablePath"], self.p["install"]) or inside(p["ExecutablePath"], self.p["work"])
                 or (p["Name"].lower() == "psmux.exe" and (self.socket in (p["CommandLine"] or "")
                                                          or f"probe{ID}" in (p["CommandLine"] or "")))}
        # An app this run did not open is not its (in_vm refuses to start a phase while one runs).
        roots = {k for k in roots if self.ours(k) or (listed[k]["ExecutablePath"] or "").casefold() != app}
        return tree(roots, listed)


def writable(remove, path: str, error: Exception) -> None:
    try:
        os.chmod(path, 0o700)
        remove(path)
    except OSError:
        print(f"left {path}: {error}")


def lower_disk_floor(demo, repo: Path) -> None:
    """The VM's disk has less free than brindle's default floor for a new worker (min_free_disk_gb, 10 GB):
    the throwaway repo's own config lowers it to MIN_FREE_GB, and the record says so."""
    cfg_path = repo / ".brindle" / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    if cfg.get("min_free_disk_gb") == MIN_FREE_GB:
        return
    cfg["min_free_disk_gb"] = MIN_FREE_GB
    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    demo.git("commit", "-q", "-am", "a lower free-disk floor for this VM")


def demo_for(repo: Path, home: Path):
    """mvp_demo's Demo for its repo, its supervisor's assign-review-merge steps and their checks, on
    this run's home and repo (its own folders, daemon and psmux server aren't used)."""
    sys.path.insert(0, str(HERE))
    import mvp_demo
    demo = object.__new__(mvp_demo.Demo)
    demo.repo, demo.home, demo.daemon, demo.info, demo.root, demo.steps = repo, home, None, {}, "", []
    demo.info = json.loads((home / "daemon.json").read_text(encoding="utf-8")) if (home / "daemon.json").exists() else {}
    return demo


def facts() -> dict:
    def say(*argv: str) -> str:
        found = shutil.which(argv[0])
        if not found:
            return "not found"
        done = subprocess.run([found, *argv[1:]], capture_output=True, encoding="utf-8", errors="replace")
        return (done.stdout.strip().splitlines() or [""])[-1]
    import platform
    return {"windows": platform.platform(), "machine": os.environ.get("PROCESSOR_ARCHITECTURE"),
            "claude": say("claude", "--version"), "psmux_on_path": say("psmux", "-V"), "git": say("git", "--version")}


def in_vm(phase: str) -> int:
    sys.path.insert(0, str(HERE))
    import mvp_demo
    vm = Vm()
    vm.proof.setdefault("facts", facts())
    # Every phase run is listed, finished or not: a run cut short shows as one with no finish.
    run = {"phase": phase, "started": stamp(), "finished": None}
    vm.proof.setdefault("phases", []).append(run)
    vm.save()
    try:
        strangers = {k: p for k, p in vm.apps().items() if [k[0], k[1]] not in vm.state.get("apps", [])}
        if strangers and phase != "probe":
            raise Stop(f"the app is open and this run did not open it ({shown(strangers)}): left as it is")
        getattr(vm, phase)()
        run["finished"] = stamp()
        vm.save()
    except Stop as e:
        vm.proof.setdefault("stopped", []).append({"phase": phase, "at": stamp(), "why": str(e)})
        vm.save()
        print(f"STOPPED in {phase}: {e}", flush=True)
    except Exception as e:  # noqa: BLE001 - said in the report, whatever it was
        vm.proof.setdefault("stopped", []).append({"phase": phase, "at": stamp(), "why": f"{type(e).__name__}: {e}"})
        vm.save()
        import traceback
        traceback.print_exc()
    print(MARK + json.dumps(mvp_demo.redacted(vm.proof), ensure_ascii=False), flush=True)
    return 0


# -- on the Mac -----------------------------------------------------------------------------------

def ssh_argv(command: str) -> list[str]:
    sys.path.insert(0, str(REPO / "scripts"))
    import winvm_run
    return ["ssh", "-F", winvm_run.CONFIG, "-o", "ServerAliveInterval=30", winvm_run.HOST, command]


def ssh_out(command: str) -> str:
    return subprocess.run(ssh_argv(command), capture_output=True, text=True, errors="replace").stdout.strip()


def scp(local: Path, remote: str) -> None:
    sys.path.insert(0, str(REPO / "scripts"))
    import winvm_run
    subprocess.run(["scp", "-F", winvm_run.CONFIG, "-q", str(local), f"{winvm_run.HOST}:{remote.replace(chr(92), '/')}"],
                   check=True)


def scrub(value, names: list[str]):
    """A second pass over what the VM sent: the account's and the machine's names as <user>, an email as
    <email>, and every environment value a command line carries hex-encoded (a hook's `_with-env
    hex:NAME:<hex>`, which may hold anything: the Claude account's ids, an email) or that names the Claude
    account (IDENTITY_ENV, in any form) as <redacted>, also when the text was cut off in the middle of it."""
    if isinstance(value, dict):
        return {k: scrub(v, names) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, names) for v in value]
    if not isinstance(value, str):
        return value
    value = re.sub(r"(hex:[A-Za-z_][A-Za-z0-9_]*:)[0-9A-Fa-f]+", r"\1<redacted>", value)
    for env in IDENTITY_ENV:
        value = re.sub(rf"({env}\\*[\"']?\s*[=:]\s*)(?!<redacted>)(?:\\*[\"']?\[[^\]]*\]?|[^\s,'\"\\]+)",
                       r"\1<redacted>", value)
    for name in names:
        value = re.sub(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", "<user>", value, flags=re.I)
        # A text cut short (a command line kept to its first characters) can end in part of the name, at the
        # end of the string or of a quoted one inside it.
        for k in range(len(name) - 1, 0, -1):
            value = re.sub(rf"(?<=[\\/]){re.escape(name[:k])}(?=$|['\"])", "<user>", value, flags=re.I)
    return re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "<email>", value)


def scrub_report() -> None:
    """The scrub's rules applied again to release-proof.json as it stands (after a rule is added)."""
    report = json.loads(REPORT.read_text(encoding="utf-8"))
    REPORT.write_text(json.dumps(scrub(report, []), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def write_report(vm_proof: dict, names: list[str], builds: dict) -> None:
    report = json.loads(REPORT.read_text(encoding="utf-8")) if REPORT.exists() else {}
    report.pop("notes_by_hand", None)   # written about the run it replaces: a new write drops them
    proof = scrub(vm_proof, names)
    for key in CHECKS:
        if key in NOT_RUN:
            report[key] = {"ok": None, "observed": f"not run: {NOT_RUN[key]}"}
        elif key in proof:
            report[key] = proof[key]
        else:
            report.setdefault(key, {"ok": None, "observed": "not run yet"})
    report["run"] = {"vm": proof.get("facts"), "builds": builds, "prep": proof.get("prep"),
                     "phases": proof.get("phases", []), "stopped": proof.get("stopped", []),
                     "resets": proof.get("resets", []), "script": "scripts/windows/real_machine_proof.py",
                     "logs": "kept outside the repo, under ~/.brindle-vm/real-machine-proof/"}
    if "end_state" in proof:
        report["end_state"] = proof["end_state"]
    if "probe_psmux_listing" in proof:
        report["probe_psmux_listing"] = proof["probe_psmux_listing"]
    REPORT.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    if sys.argv[1:2] == ["--in-vm"]:
        return in_vm(sys.argv[2])
    if sys.argv[1:2] == ["--scrub-report"]:
        scrub_report()
        return 0
    args = sys.argv[1:]
    setups = {}
    for flag in ("--old", "--new", "--builds"):
        if flag in args:
            i = args.index(flag)
            setups[flag[2:]] = Path(args[i + 1])
            del args[i:i + 2]
    # --builds: a JSON file saying which build each installer is (version, workflow run, commit), for the report.
    builds_file = setups.pop("builds", None)
    phases = list(PHASES) if args == ["all"] else args
    if not phases or any(p not in PHASES + EXTRA_PHASES for p in phases):
        sys.exit(f"phases: {' '.join(PHASES + EXTRA_PHASES)} or all")
    LOGS.mkdir(parents=True, exist_ok=True)
    ssh_out(f"New-Item -ItemType Directory -Force -Path {WORK}\\driver | Out-Null")
    for name in ("real_machine_proof.py", "mvp_demo.py"):
        scp(HERE / name, f"{WORK}\\driver\\{name}")
    for which, setup in setups.items():
        scp(setup, f"{WORK}\\{which}-setup.exe")
    python = ssh_out(f"uv python find {VM_PYTHON}").splitlines()[-1].strip()
    names = [n for n in ssh_out("$env:USERNAME; Split-Path -Leaf $env:USERPROFILE; $env:COMPUTERNAME").splitlines()
             if n.strip()]
    builds = json.loads(builds_file.read_text(encoding="utf-8") if builds_file
                        else os.environ.get("REAL_MACHINE_PROOF_BUILDS") or "{}")
    for phase in phases:
        log = LOGS / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{phase}.log"
        print(f"== {phase} (log: {log})", flush=True)
        proof, stopped = None, False
        command =f"$env:PYTHONUTF8 = '1'; & '{python}' -I -B {WORK}\\driver\\real_machine_proof.py --in-vm {phase}"
        with log.open("w", encoding="utf-8", buffering=1) as out, subprocess.Popen(
                ssh_argv(command), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8",
                errors="replace") as run:
            for line in run.stdout:
                out.write(line)
                stopped = stopped or line.startswith(("STOPPED in", "Traceback"))
                if line.startswith(MARK):
                    proof = json.loads(line[len(MARK):])
                elif not any(n in line for n in ("post-quantum", "store now, decrypt later", "may need to be upgraded")):
                    print(scrub(line.rstrip(), names), flush=True)
        if proof is None:
            sys.exit(f"the VM sent no report for {phase} (ssh exited {run.returncode})")
        write_report(proof, names, builds)
        if stopped:
            print(f"{phase} stopped: see the report's run.stopped", flush=True)
            return 1
    print(f"wrote {REPORT.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
