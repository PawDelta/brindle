"""Prove brindle end to end on native Windows, in the VM, and write what happened to mvp-demo.json.

Usage (on the Mac): python3 scripts/windows/mvp_demo.py [--keep] [--app <the Windows app's setup.exe>] [--long-task]

--long-task runs only the step of a session whose first message is a 60,000-character task (past
Windows' command line), after the repo and the daemon, and writes mvp-demo-long-task.json instead.

Copies HEAD to the VM as scripts/winvm_run.py does (the same ssh config and folder),
installs brindle there from that copy, and runs this file's other half in the VM:
a clean BRINDLE_HOME, a fresh git repo, a private psmux server, the daemon as the app
starts it, one supervisor chat started through the daemon's API, one worker on Haiku, its
branch reviewed and merged by brindle's own pipeline, the app's reads of it all, the
session closed, and a practice run started and ended, with another psmux server beside. It
uses the Claude Code sign-in the VM has, for a few short turns. --keep leaves the demo's
folder in the VM. --app also installs the desktop app there, opens it on the VM's desktop,
looks for its connection to the daemon and uninstalls it.

Claude Code's first-run notes must have been accepted on the VM by the person whose
account it is: brindle refuses the session until then, and this script never accepts them.

Every fact in the report is read from the run: the daemon's API, brindle's database, git
and Windows' own record of the processes started. The one exception is blockers_fixed, the
list below of what was fixed in brindle for this. The report holds no account name, plan or
email: see redacted() and excerpt(). Exits 0 only when every step passed.
"""
from __future__ import annotations      # the Mac's own python3 may be 3.9

import json
import os
import platform
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path, PureWindowsPath

REPO = Path(__file__).resolve().parents[2]
REPORT = Path(__file__).resolve().with_name("mvp-demo.json")
LONG_REPORT = REPORT.with_name("mvp-demo-long-task.json")     # --long-task's: the full record stays whole
MARK = "MVP-DEMO-REPORT "
LINE = "hello from native Windows"
MINUTES = 25        # for the worker's task, its review and its merge together
TASK = (f"This is a tiny demo. Make exactly one assign call now, and do nothing else yourself: "
        f"agent_profile \"dev.claude-haiku\", weight \"light\", branch \"demo/add-line\", files [\"NOTES.md\"], "
        f"task \"Append one line to NOTES.md that says exactly: {LINE}. Commit it, then report.\", "
        f"done_when \"git grep -q native NOTES.md passes\". Don't edit any file, don't set a goal, "
        f"and don't review or merge: brindle reviews and merges the branch itself. Then stop.")

# What Claude Code asks before a session: a screen with any of it isn't a working session's.
FIRST_RUN = ("trust the files in this folder", "trust this folder", "Is this a project you created or one you trust",
             "Choose the text style", "Select login method", "Security notes:", "Press Enter to continue")
BANNER = re.compile(r"[▀-▟]|Claude Code v")     # a row of Claude Code's banner: its logo or version
# Fixed in brindle for native Windows. Each test fails without its fix, and is in tests/test_windows_agent_launch.py
# unless it names another file.
# "run": a real run on the VM failed there. "read": found by reading the code the demo's path leads through.
BLOCKERS = [{"where": where, "problem": problem, "found": found, "test": test} for where, problem, found, test in (
    ("active_ping._Waiter", "os.mkfifo: the delayed send's thread crashed", "run", "test_a_send_waits_without_fifos"),
    ("git.install_attribution_hook", "forwarded a repo's hooks by symlink, which takes a privilege", "read",
     "test_repository_hooks_are_forwarded_without_symlinks"),
    ("disk.retain", "os.getuid, os.fchmod, O_NOFOLLOW: no retention or log rotation", "read",
     "test_a_log_is_rotated_without_uids"),
    ("intent._slot", "O_NOFOLLOW: no intent check", "read", "test_an_intent_is_kept_without_nofollow"),
    ("procs.cwds", "os.getuid: raised AttributeError, now says it can't tell", "read",
     "test_processes_folders_are_unknown_not_none"),
    ("history.archive", "os.fchmod: nothing could be archived", "read",
     "test_a_finished_workspace_is_archived_without_fchmod"),
    ("signin_pause._save", "os.fchmod: a sign-in pause wasn't kept", "read",
     "test_a_signin_pause_is_kept_without_fchmod"),
    ("provider_homes._read", "O_NOFOLLOW: the person's instructions weren't copied", "read",
     "test_the_persons_instructions_are_copied_without_nofollow"),
    ("provider_homes._no_links", "a junction wasn't taken for a link", "read",
     "test_nothing_is_copied_through_a_junction"),
    ("agents._launch_deferred", "kept the answered request's stopped deadline, so a session in a repo with no remote "
     "never launched (on any platform)", "run", "tests/test_load_speed_new_session.py::"
     "test_start_answers_once_the_session_row_exists_and_launches_behind_it"),
    ("quota._when", "strftime's %-I, which Windows refuses: every assign failed once a limit's reset was known",
     "run", "test_a_limits_reset_time_is_told_without_glibcs_strftime"),
    ("procs.table", "ran ps: no agent could be stopped, no session closed and no practice run ended", "run",
     "tests/test_pidctl.py::test_closing_an_agent_on_windows_ends_its_panes_tree_and_nothing_else"),
    ("tmux.kill_window", "psmux closed the session's active window, not the stopped agent's", "run",
     "tests/test_mux_windows.py::test_a_panes_window_is_closed_not_the_sessions_active_one"),
    ("demo.discard", "read-only files, shell windows and psmux's spare server, which is in the folder, kept the practice "
     "repo from being removed", "run",
     "test_an_ended_practice_run_leaves_at_most_a_folder_psmux_is_in"),
    ("providers.ClaudeCode.command", "a repo's rule packs made the system prompt 37,596 characters, past Windows' "
     "32767-character command line: the pane's launcher couldn't start (WinError 206) and the session died", "run",
     "test_a_session_with_a_long_system_prompt_fits_windows_command_line"),
    ("agents.ended_at_launch", "a session whose CLI never started was paused 110 s later by the sweep, its pane "
     "closed: the app said only that it ended", "run",
     "tests/test_cull.py::test_a_session_whose_cli_ended_at_launch_is_failed_with_what_its_pane_said"),
    ("providers._ClaudeLock", "os.open on a directory: no folder was ever trusted and Claude Code's lock was left "
     "behind", "run", "tests/test_launch_health.py::test_a_folder_is_trusted_on_windows_where_no_directory_opens"),
    ("config._replace_json", "os.replace onto config.json a reader had open: PUT /v1/app/theme failed (WinError 5)",
     "run", "tests/test_config.py::test_a_setting_is_written_on_windows_while_a_reader_has_the_file_open"),
    ("providers.ClaudeCode.command", "the task was the last argument of Claude Code's command line: a task over about "
     "32,000 characters failed to launch (WinError 206)", "read",
     "test_a_task_of_any_length_reaches_claude_code_on_windows"),
)]
LONG_TASK = 60_000      # characters in the long task's step

# -- in the VM ------------------------------------------------------------------------------------


LISTING = ("$ErrorActionPreference='Stop'; Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,"
           "CommandLine,@{n='Began';e={if ($_.CreationDate) {$_.CreationDate.ToFileTimeUtc()}}} | ConvertTo-Json -Compress")


def processes() -> dict[tuple[int, int], dict]:
    """Every process by its pid and when it began, by Windows' own list (brindle's reading of it isn't used)."""
    done = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", LISTING], capture_output=True,
                          encoding="utf-8", errors="replace", check=True)
    return {(p["ProcessId"], p["Began"] or 0): p for p in json.loads(done.stdout)}


def under(pids: set[int], listed: dict[tuple[int, int], dict]) -> dict[tuple[int, int], str]:
    """``pids`` and what they started, each with its program's name."""
    found = {key: p["Name"] for key, p in listed.items() if key[0] in pids}
    look = list(found)
    while look:
        pid, began = look.pop()
        for key, p in listed.items():
            if p["ParentProcessId"] == pid and key[1] >= began and key not in found:
                found[key] = p["Name"]
                look.append(key)
    return found


def counted(names) -> str:
    names = sorted(names)
    return ", ".join(f"{name} ({names.count(name)})" for name in dict.fromkeys(names))


class Failed(Exception):
    """A step that didn't pass, with why."""


class Done(Exception):
    """Every step asked for has passed (--long-task runs only that one)."""


def powershell(command: str) -> str:
    done = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                          stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace")
    if done.returncode:
        raise Failed(f"PowerShell: {done.stderr.strip()[:800]}")
    return done.stdout.strip()


def plain(shown: bytes) -> str:
    """A terminal's bytes without their escapes, a row to a line."""
    text = re.sub(r"\x1b\[(\d+);1H", "\n", shown.decode("utf-8", "replace"))
    return re.sub(r"\x1b(\[[0-9;?<>=]*[ -/]*[@-~]|\][^\x07\x1b]*(\x07|\x1b\\)|.)", "", text)


def squeezed(text: str) -> str:
    """Without white space: a screen wraps its text, and may move the cursor instead of writing a space."""
    return "".join(text.split()).lower()


def own(text: str) -> bool:
    """Whether a screen shows this session's conversation: words only its task has."""
    return any(squeezed(words) in squeezed(text) for words in ("This is a tiny demo", "demo/add-line", LINE))


def redacted(value):
    """``value`` as it may be written down: in every string, the account's profile folder and
    name as <user>, and any email address as <email>."""
    if isinstance(value, dict):
        return {key: redacted(one) for key, one in value.items()}
    if isinstance(value, list):
        return [redacted(one) for one in value]
    if not isinstance(value, str):
        return value
    profile = os.environ.get("USERPROFILE", "")
    if profile:
        value = re.sub(re.escape(profile), "<user>", value, flags=re.I)
    for name in {PureWindowsPath(profile).name, os.environ.get("USERNAME", "")} - {""}:
        value = re.sub(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", "<user>", value, flags=re.I)
    return re.sub(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", "<email>", value)


def excerpt(screen: str) -> str:
    """The rows of a screen with words of this session's task, each once. Nothing else of it is
    written down: Claude Code's banner names the model and the account's plan."""
    rows = (line.strip() for line in screen.splitlines())
    return " | ".join(dict.fromkeys(row for row in rows if own(row) and not BANNER.search(row)))


class Demo:
    def __init__(self, commit: str) -> None:
        self.commit = commit
        self.steps: list[dict] = []
        self.base = Path(tempfile.mkdtemp(prefix="brindle-mvp-")).resolve()
        self.home, self.repo = self.base / "home", self.base / "repo"
        self.bin = Path(sys.executable).parent
        self.server = f"mvp{os.getpid()}"
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith(("BRINDLE_", "TMUX", "PSMUX"))},
                    "BRINDLE_HOME": str(self.home), "BRINDLE_TMUX_SOCKET": self.server,
                    "DO_NOT_TRACK": "1",        # a demo isn't someone using brindle
                    "BRINDLE_NO_ACTIVE_PING": "1",
                    "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}
        self.daemon: subprocess.Popen | None = None
        self.info: dict = {}
        self.root = ""

    def step(self, name: str, run) -> None:
        try:
            ok, detail = True, run()
        except Exception as e:  # noqa: BLE001 - a failed step is reported, whatever it was
            ok, detail = False, f"{type(e).__name__}: {e}"
        self.steps.append({"name": name, "ok": ok, "detail": detail})
        print(("ok   " if ok else "FAIL ") + name + ": " + str(detail), flush=True)
        if not ok:
            raise Failed(name)

    # What brindle says

    def call(self, path: str, body: dict | None = None, method: str | None = None):
        ask = urllib.request.Request(f"http://127.0.0.1:{self.info['port']}{path}",
                                     data=None if body is None else json.dumps(body).encode(), method=method,
                                     headers={"Authorization": f"Bearer {self.info['token']}",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(ask) as answer:
                return json.load(answer)
        except urllib.error.HTTPError as e:
            raise Failed(f"{path} answered {e.code}: {e.read().decode(errors='replace')[:1500]}") from None

    def rows(self, sql: str, *args) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(f"{(self.home / 'brindle.db').as_uri()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(sql, args).fetchall()

    def until(self, what: str, minutes: float, look):
        """``look``'s first true answer, or Failed when ``minutes`` have gone."""
        ends, tick = time.monotonic() + minutes * 60, threading.Event()
        while True:
            if found := look():
                return found
            if self.daemon is not None and self.daemon.poll() is not None:
                raise Failed(f"the daemon exited ({self.daemon.returncode}) while waiting for {what}")
            if time.monotonic() > ends:
                raise Failed(f"no {what} within {minutes} minutes. {self.state()}")
            tick.wait(1)

    def state(self) -> str:
        agents = [dict(row) for row in self.rows("SELECT id, profile, mode, status, pipeline, merge_failed, failed_why, "
                                                 "hooks_off FROM agents")]
        events = [tuple(row) for row in self.rows("SELECT * FROM events ORDER BY id DESC LIMIT 12")]
        return f"agents: {json.dumps(agents)}. Last events, newest first: {events}"

    def git(self, *args: str) -> str:
        done = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, encoding="utf-8",
                              errors="replace")
        if done.returncode:
            raise Failed(f"git {' '.join(args)}: {done.stderr.strip()}")
        return done.stdout.strip()

    # The steps

    def make_repo(self) -> str:
        (self.repo / ".brindle").mkdir(parents=True)
        (self.repo / "NOTES.md").write_text("# Notes\n", encoding="utf-8")
        (self.repo / ".brindle" / "config.json").write_text(json.dumps({
            "checks": ["git grep -q Notes -- NOTES.md"], "review": True, "review_profile": "review.claude-sonnet.low",
            "supervisor_profile": "dev.claude-haiku", "routing": {"light": ["dev.claude-haiku"]},
            "local_models": False, "fetch": False, "max_agents": 1,
            # The session is on main, as a repo's first is, where the pipeline merges only when told to (as brindle.demo does).
            "auto_merge_default_branch": True,
        }, indent=2) + "\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        self.git("config", "user.name", "brindle demo")
        self.git("config", "user.email", "demo@brindle.invalid")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "a file of notes")
        return f"{self.repo}, one commit {self.git('rev-parse', '--short', 'HEAD')}; BRINDLE_HOME {self.home} is new"

    def start_daemon(self) -> str:
        self.home.mkdir()
        exe = self.bin / "brindle.exe"
        with open(self.home / "app-daemon.log", "wb") as log:
            # As the desktop app starts it (app/src-tauri/src/native_engine.rs).
            self.daemon = subprocess.Popen([str(exe), "daemon", "--idle-exit"], env=self.env, cwd=self.base,
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                                           creationflags=subprocess.CREATE_NO_WINDOW)

        def answers():
            try:
                self.info = json.loads((self.home / "daemon.json").read_text(encoding="utf-8"))
                return self.call("/v1/meta")
            except (OSError, ValueError, KeyError):
                return None

        meta = self.until("answer from the daemon", 2, answers)
        if self.info.get("socket"):
            raise Failed(f"the daemon named a Unix socket: {self.info['socket']}")
        return f"{exe} daemon: pid {self.info['pid']}, 127.0.0.1:{self.info['port']}, api {meta.get('api_version')}"

    def start_session(self) -> str:
        # What the app posts.
        got = self.call("/v1/sessions", {"repo": str(self.repo), "prompt": TASK, "name": "mvp demo",
                                         "provider": "claude", "watch": False})
        if not got.get("id"):
            raise Failed(f"no session started: {json.dumps(got)[:1500]}")
        self.root = got["id"]

        def up():
            row = self.agent(self.root)
            if row["status"] == "failed":
                raise Failed(f"the supervisor failed: {row['failed_why']}")
            return row if row["tmux_window"] and row["session_ref"] else None

        row = self.until("supervisor running Claude Code", 4, up)
        return f"session {self.root}, Claude Code session {row['session_ref']}, psmux window {row['tmux_window']}"

    def agent(self, agent_id: str) -> sqlite3.Row:
        return self.rows("SELECT * FROM agents WHERE id = ?", agent_id)[0]

    def worker(self) -> sqlite3.Row | None:
        found = self.rows("SELECT a.*, w.branch, w.base_branch FROM agents a JOIN workspaces w ON w.id = a.workspace_id "
                          "WHERE a.parent_id = ? AND a.mode != 'review' ORDER BY a.created_at", self.root)
        return found[0] if found else None

    def assigned(self) -> str:
        row = self.until("worker", 8, self.worker)
        if row["profile"] != "dev.claude-haiku" or row["provider"] != "claude":
            raise Failed(f"the worker runs on {row['profile']} ({row['provider']})")
        return f"worker {row['id']} ({row['profile']}), branch {row['branch']} from {row['base_branch']}"

    def visible(self) -> str:
        """The app's own reads: the session list, the snapshot and the terminal's view."""
        ask = urllib.parse.urlencode({"repo": str(self.repo)})
        listed = [s for s in self.call(f"/v1/sessions?{ask}") if s["id"] == self.root]
        if not listed:
            raise Failed("GET /v1/sessions doesn't list the session")
        shown = [a for ws in self.call(f"/v1/snapshot?{ask}") for a in ws.get("agents", []) if a["id"] == self.root]
        if not shown or not shown[0].get("window"):
            raise Failed(f"GET /v1/snapshot shows no window for the session: {shown}")
        agent = shown[0]
        text = self.view(agent.get("tmux_server"), agent["window"])
        return (f"GET /v1/sessions lists {self.root} ({listed[0]['status']}); GET /v1/snapshot gives window "
                f"{agent['window']}; WS /v1/pty_view sent {len(text)} characters of the pane, among them the task's rows: "
                + redacted(excerpt(text))[:400])      # redacted before it is cut, so no name is left half

    def view(self, server: str | None, window: str) -> str:
        """What the app's terminal gets for ``window``, as text: the session's own conversation, not
        just any screen of Claude Code's."""
        import socket

        from wsproto import ConnectionType, WSConnection
        from wsproto.events import BytesMessage, CloseConnection, Request, TextMessage

        ws, shown, ends = WSConnection(ConnectionType.CLIENT), b"", time.monotonic() + 40
        with socket.create_connection(("127.0.0.1", self.info["port"])) as sock:
            sock.settimeout(1)
            sock.sendall(ws.send(Request(host=f"127.0.0.1:{self.info['port']}", target="/v1/pty_view")))
            asked = False
            while time.monotonic() < ends:
                try:
                    data = sock.recv(65536)
                except TimeoutError:
                    if own(plain(shown)):
                        break
                    continue
                ws.receive_data(data or None)
                for event in ws.events():
                    if not asked:       # the handshake's answer
                        asked = True
                        sock.sendall(ws.send(TextMessage(self.info["token"])))
                        sock.sendall(ws.send(TextMessage(json.dumps({"server": server, "target": window,
                                                                     "cols": 120, "rows": 36}))))
                    elif isinstance(event, BytesMessage):
                        shown += bytes(event.data)
                    elif isinstance(event, TextMessage) and "error" in event.data:
                        raise Failed(f"/v1/pty_view: {event.data}")
                    elif isinstance(event, CloseConnection):
                        raise Failed(f"/v1/pty_view closed ({event.code}) after {len(shown)} bytes")
                if not data:
                    break
        text = plain(shown)
        asks = [words for words in FIRST_RUN if squeezed(words) in squeezed(text)]
        if asks or not own(text):
            print(f"the view's last screen: {text[-600:]!r}")      # for whoever runs this: never the report's
            raise Failed(f"the view shows a trust or first-run prompt ({asks})" if asks else
                         "the view shows nothing of this session's own conversation")
        return text

    def reported(self) -> str:
        def look():
            row = self.worker()
            if row["status"] == "failed" or row["failed_why"]:
                raise Failed(f"the worker failed: {self.state()}")
            return row if row["result"] else None

        row = self.until("report from the worker", MINUTES, look)
        return f"worker {row['id']} reported: {redacted(row['result'])[:300]}"

    def reviewed(self) -> str:
        worker = self.worker()
        row = self.until("approval", MINUTES, lambda: next(iter(self.rows(
            "SELECT r.*, a.profile FROM reviews r LEFT JOIN agents a ON a.id = r.reviewer_id "
            "WHERE r.workspace_id = ? AND r.approved = 1 ORDER BY r.id DESC", worker["workspace_id"])), None))
        return (f"reviewer {row['reviewer_id']} ({row['profile']}) approved {row['sha'][:12]}: "
                f"{redacted(row['summary'] or '')[:300]}")

    def merged(self) -> str:
        worker = self.worker()
        row = self.until("merge", MINUTES, lambda: next(iter(self.rows(
            "SELECT * FROM merges WHERE workspace_id = ?", worker["workspace_id"])), None))
        self.merge_sha = row["sha"]
        return f"brindle merged {worker['branch']} at {row['sha'][:12]}"

    def on_branch(self) -> str:
        branch = self.rows("SELECT w.branch FROM workspaces w JOIN agents a ON a.workspace_id = w.id WHERE a.id = ?",
                           self.root)[0]["branch"]
        self.git("merge-base", "--is-ancestor", self.merge_sha, branch)
        notes = self.git("show", f"{branch}:NOTES.md")
        if LINE not in notes.splitlines():
            raise Failed(f"NOTES.md on {branch} has no such line: {notes!r}")
        return f"{self.merge_sha[:12]} is on {branch} ({self.git('rev-parse', '--short', branch)}), NOTES.md has {LINE!r}"

    def app(self, installer: Path) -> str:
        """The desktop app, installed, opened on the VM's signed-in desktop (a task of its own:
        ssh has no desktop) and seen connected to this daemon's port. Taken away again after."""
        folder = Path(os.environ["LOCALAPPDATA"]) / "brindle"
        if folder.exists():
            raise Failed(f"{folder} is already there: left as it is")
        task, script = f"brindle-{self.server}", self.base / "app.cmd"
        try:
            subprocess.run([str(installer), "/S"], check=True)
            exes = [exe for exe in folder.glob("*.exe") if "uninstall" not in exe.name.lower()]
            if len(exes) != 1:
                raise Failed(f"the installer left {[exe.name for exe in exes]} in {folder}")
            script.write_text(f'@set "BRINDLE_HOME={self.home}"\n@set "BRINDLE_ENGINE=native"\n'
                              '@set "BRINDLE_NO_ACTIVE_PING=1"\n'
                              f'@set "DO_NOT_TRACK=1"\n@set "BRINDLE_TMUX_SOCKET={self.server}"\n@set "BRINDLE_BIN={self.bin / "brindle.exe"}"\n'
                              f'@start "" "{exes[0]}"\n', encoding="utf-8")
            powershell(f"Register-ScheduledTask -TaskName '{task}' -Action (New-ScheduledTaskAction -Execute '{script}') "
                       "-Principal (New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive) | Out-Null; "
                       f"Start-ScheduledTask -TaskName '{task}'")
            look = (f"$all = Get-CimInstance Win32_Process; $app = @($all | Where-Object ExecutablePath -eq '{exes[0]}'); "
                    "$ids = @($app.ProcessId); $more = $ids; while ($more) { $more = @(($all | Where-Object { "
                    "$_.ParentProcessId -in $more -and $_.ProcessId -notin $ids }).ProcessId); $ids += $more }; "
                    f"Get-NetTCPConnection -State Established -RemotePort {self.info['port']} -ErrorAction SilentlyContinue | "
                    "Where-Object { $_.OwningProcess -in $ids } | Select-Object -First 1 | ForEach-Object { "
                    "\"$((Get-Process -Id $_.OwningProcess).ProcessName) $($_.OwningProcess) from port $($_.LocalPort), "
                    "app pid $($app[0].ProcessId) in desktop session $($app[0].SessionId)\" }; exit 0")      # no connection yet is no error
            seen = self.until("connection from the desktop app", 2, lambda: powershell(look))
            return f"{exes[0]} reached the daemon: {seen} to 127.0.0.1:{self.info['port']}"
        finally:
            powershell(f"Unregister-ScheduledTask -TaskName '{task}' -Confirm:$false -ErrorAction SilentlyContinue; "
                       f"Get-Process | Where-Object {{ $_.Path -like '{folder}\\*' }} | Stop-Process -Force; exit 0")
            if (folder / "uninstall.exe").exists():
                subprocess.run([str(folder / "uninstall.exe"), "/S"])

    # Closing

    def psmux(self, server: str, *args: str) -> str:
        return subprocess.run(["psmux", "-L", server, *args], env=self.env, capture_output=True, encoding="utf-8",
                              errors="replace").stdout

    def agents_processes(self) -> dict[tuple[int, int], str]:
        """What runs in the agents' panes of this run's own psmux server."""
        panes = {int(pid) for pid in self.psmux(self.server, "list-panes", "-a", "-F", "#{pane_pid}").split()}
        listed = processes()
        return under({pid for (pid, _), p in listed.items()
                      if pid in panes and "-m brindle.tmux" in (p["CommandLine"] or "")}, listed)

    def beside(self) -> dict[tuple[int, int], str]:
        """Another psmux server's processes, the server and its shell."""
        listed = processes()
        pane = {int(pid) for pid in self.psmux(self.server + "-beside", "list-panes", "-a", "-F", "#{pane_pid}").split()}
        return under({p["ParentProcessId"] for (pid, _), p in listed.items() if pid in pane}, listed)

    def gone(self, close) -> str:
        """Run ``close``: every process of the agents' panes goes, and another psmux server stays as it was."""
        mine, others = self.agents_processes(), self.beside()
        if "claude.exe" not in {name.lower() for name in mine.values()} or len(others) < 2:
            raise Failed(f"nothing to prove it by: the agents run {counted(mine.values())}; beside them "
                         f"{counted(others.values())}")
        close()
        self.until("end of the agents' processes", 0.5, lambda: not set(mine) & set(processes()))
        if lost := set(others) - set(processes()):
            raise Failed(f"processes of another psmux server ended too: {counted(others[key] for key in lost)}")
        return (f"all {len(mine)} processes of its panes are gone: {counted(mine.values())}. Another psmux server, "
                f"started beside it, still runs: {counted(others.values())}")

    def closed(self) -> str:
        self.psmux(self.server + "-beside", "new-session", "-d", "-s", "beside")

        def close() -> None:
            self.call(f"/v1/sessions/{self.root}/close", {})

        said = self.gone(close)
        if not self.agent(self.root)["dismissed_at"]:
            raise Failed("the session isn't closed in brindle's database")
        left = self.psmux(self.server, "list-panes", "-a", "-F", "#{session_name} #{pane_id} #{pane_start_command}")
        if f" {self.root} " in left:
            raise Failed(f"its window was left: {left}")
        return said

    def long_task(self) -> str:
        """A session whose first message is far past Windows' command line: it starts, its agent reads the
        whole task (its last line asks for a word drawn here) and answers, and it closes, its task file kept
        while it can be continued and gone once it is removed."""
        word = f"PINEAPPLE-{secrets.token_hex(4)}"
        filler = "".join(f'Line {i:05d}: filler for a length test, "quoted", 100% ^caret^ %PATH% naïve 日本語 ☃; '
                         "nothing to do here.\n" for i in range(LONG_TASK // 60))
        tail = f"That was all filler. Now reply with the single word {word}"
        task = filler[:LONG_TASK - len(tail)] + tail
        got = self.call("/v1/sessions", {"repo": str(self.repo), "prompt": task, "name": "long task",
                                         "provider": "claude", "watch": False})
        if not got.get("id"):
            raise Failed(f"no session started: {json.dumps(got)[:1500]}")
        self.root, held = got["id"], []

        def answered():
            row = self.agent(self.root)
            if row["status"] == "failed":
                raise Failed(f"the session failed: {row['failed_why']}")
            held[:] = held or list((self.home / "tasks").glob(f"{self.root}-*.md"))
            return row["session_ref"] and self.said(row["session_ref"], word)

        self.until(f"answer {word}", 6, answered)
        if not held:
            raise Failed(f"the {len(task)}-character task wasn't handed over in a task file")
        if not self.psmux(self.server + "-beside", "list-sessions"):
            self.psmux(self.server + "-beside", "new-session", "-d", "-s", "beside")
        said = self.gone(lambda: self.call(f"/v1/sessions/{self.root}/close", {}))
        # Closed unreported, the session is paused: continuing it reads the task from the file again.
        if gone := [p.name for p in held if not p.exists()]:
            raise Failed(f"its task file went when it closed, though it can be continued: {gone}")
        self.call(f"/v1/agents/{self.root}/kill", {})
        if left := [p.name for p in held if p.exists()]:
            raise Failed(f"its task file was left after it was removed for good: {left}")
        return (f"a {len(task)}-character task reached the agent through {held[0].name}, which it read; it answered "
                f"{word}. Closed: {said}. Its task file is kept while it can be continued, and removed with it")

    def said(self, session: str, word: str) -> bool:
        """Whether Claude Code's transcript of ``session`` has an answer of the agent's that starts with
        ``word``, drawn at random and found only at the task's end (a model may add a line saying why)."""
        for transcript in [*self.home.rglob(f"{session}.jsonl"),
                           *(Path.home() / ".claude" / "projects").glob(f"*/{session}.jsonl")]:
            for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
                entry = json.loads(line) if line.startswith("{") else {}
                content = (entry.get("message") or {}).get("content") if entry.get("type") == "assistant" else None
                texts = [c.get("text", "") for c in content if isinstance(c, dict)] if isinstance(content, list) else []
                if any(text.strip().split("\n", 1)[0].strip(".*`") == word for text in texts):
                    return True
        return False

    def practice(self) -> str:
        got = self.call("/v1/demo", {})
        if not got.get("id"):
            raise Failed(f"no practice run started: {json.dumps(got)[:1500]}")
        self.root = got["id"]
        self.until("practice run's supervisor", 4, lambda: any(
            name.lower() == "claude.exe" for name in self.agents_processes().values()))
        repos = list((self.home / "demo").glob("textkit-*"))

        def end() -> None:
            removed = self.call("/v1/demo", method="DELETE")["removed"]
            left = [f for _, _, files in os.walk(self.home / "demo") for f in files]
            if len(repos) != 1 or [Path(r) for r in removed] != repos or left:
                raise Failed(f"the practice repo wasn't removed: {removed}, left {left[:9]}")

        said = self.gone(end)
        return said + (". Its practice repo is emptied; psmux's spare server is in the folder" if repos[0].exists()
                       else ". Its practice repo is removed")

    # Cleaning up

    def stop(self) -> None:
        if self.daemon is not None and self.daemon.poll() is None:
            subprocess.run([str(self.bin / "brindle.exe"), "daemon", "stop"], env=self.env, cwd=self.base)
        # Only this run's own psmux servers, by their own names.
        self.psmux(self.server, "kill-server")
        self.psmux(self.server + "-beside", "kill-server")


TRACE = """
$ErrorActionPreference = 'Stop'
Register-CimIndicationEvent -ClassName Win32_ProcessStartTrace -SourceIdentifier started
[IO.File]::AppendAllText('{log}', "ready`n")
while ($true) {{
  $event = Wait-Event -SourceIdentifier started
  foreach ($one in @($event)) {{
    $new = $one.SourceEventArgs.NewEvent
    if ($new.ProcessName -match '^(wsl|vmmem|(bash|psmux|claude|git)\\.exe$)') {{
      $path = ''
      if ($new.ProcessName -eq 'bash.exe') {{ try {{ $path = (Get-Process -Id $new.ProcessID).Path }} catch {{ }} }}
      [IO.File]::AppendAllText('{log}', "$($new.ProcessName)`t$path`n")
    }}
    Remove-Event -EventIdentifier $one.EventIdentifier
  }}
}}
"""


class Starts:
    """The wsl*, vmmem* and bash.exe processes Windows started while this was open, by its own
    trace (needs an administrator), and psmux, claude and git, which show the trace was seeing
    this run. Nothing else the machine starts is written down."""

    def __init__(self, log: Path) -> None:
        self.log = log
        log.touch()
        self.proc = subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                                      TRACE.format(log=log)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE)
        ends, tick = time.monotonic() + 60, threading.Event()
        while "ready" not in log.read_text(encoding="utf-8"):
            if self.proc.poll() is not None or time.monotonic() > ends:
                self.proc.kill()
                raise Failed("the process trace didn't start: " + self.proc.stderr.read().decode(errors="replace")[:800])
            tick.wait(0.2)

    def seen(self) -> list[tuple[str, str]]:
        """Each one's name and, for a bash.exe still there to ask, its path."""
        lines = self.log.read_text(encoding="utf-8").splitlines()[1:]
        return [(name.lower(), path) for name, _, path in (line.partition("\t") for line in lines)]

    def wsl(self) -> list[str]:
        """Those that are WSL's. System32's bash.exe is its launcher, Git's is not: where Windows
        has the launcher, a bash.exe that was gone before it could be asked counts as it."""
        launcher = Path(os.environ["SystemRoot"]) / "System32" / "bash.exe"
        return [f"{name} {path}".strip() for name, path in self.seen()
                if name.startswith(("wsl", "vmmem"))
                or name == "bash.exe" and launcher.exists() and (not path or Path(path) == launcher)]

    def close(self) -> None:
        self.proc.kill()
        self.proc.wait()


def no_wsl(starts: Starts) -> str:
    names = [name for name, _ in starts.seen()]
    ours = {name: names.count(name) for name in ("psmux.exe", "claude.exe", "git.exe")}
    if unseen := [name for name, n in ours.items() if not n]:
        raise Failed(f"the trace missed processes this run started ({', '.join(unseen)}), so it proves nothing")
    if wsl := starts.wsl():
        raise Failed(f"WSL processes were started: {wsl}")
    # The trace is the whole machine's: its counts include what else runs there (another
    # brindle, the desktop app), so they show it was seeing, not how many this run started.
    return ("Windows' process trace saw no wsl*, vmmem* or System32\\bash.exe start, and did see, machine-wide "
            "with this run's among them, " + ", ".join(f"{name} ({n})" for name, n in ours.items()))


def versions(commit: str) -> dict:
    def say(*command: str) -> str:
        done = subprocess.run([shutil.which(command[0]) or command[0], *command[1:]], capture_output=True,
                              encoding="utf-8", errors="replace")
        return done.stdout.strip().splitlines()[-1]

    from brindle import __version__

    return {"windows": platform.platform(), "machine": os.environ.get("PROCESSOR_ARCHITEW6432") or platform.machine(),
            "python": f"{platform.python_version()} ({sysconfig.get_platform()})",      # its own build, not the machine's
            "psmux": say("psmux", "-V"), "claude": say("claude", "--version"), "git": say("git", "--version"),
            "brindle": __version__, "brindle_commit": commit}


def writable(remove, path: str, error: Exception) -> None:
    """rmtree's second try: git's object files are read-only, which Windows doesn't delete."""
    try:
        os.chmod(path, 0o700)
        remove(path)
    except OSError:
        print(f"left {path}: {error}")


def in_vm(commit: str, keep: bool, installer: Path | None, long_only: bool = False) -> int:
    demo = Demo(commit)
    starts, gui = None, "not driven"
    steps = 4 if long_only else 14
    try:
        starts = Starts(demo.base / "starts.log")
        demo.step("a clean BRINDLE_HOME and a fresh git repo", demo.make_repo)
        demo.step("the daemon runs natively", demo.start_daemon)
        if long_only:
            demo.step(f"a session given a {LONG_TASK}-character task answers it and closes", demo.long_task)
            demo.step("no WSL process was started", lambda: no_wsl(starts))
            raise Done
        if installer:
            try:
                gui = demo.app(installer)
            except Exception as e:  # noqa: BLE001 - an extra: said in the report, and `ok` rests on the steps
                gui = f"not driven: {type(e).__name__}: {e}"
            print("app  " + gui, flush=True)
        demo.step("a supervisor session starts", demo.start_session)
        demo.step("the app's endpoints show the session and its live terminal", demo.visible)
        demo.step("the supervisor assigns a Claude worker", demo.assigned)
        demo.step("the worker reports", demo.reported)
        demo.step("brindle's reviewer approves the branch", demo.reviewed)
        demo.step("brindle merges the branch", demo.merged)
        demo.step("the merged commit is on the session branch", demo.on_branch)
        demo.step("the session's terminal is still live after the merge", demo.visible)
        demo.step("the session closes", demo.closed)
        demo.step(f"a session given a {LONG_TASK}-character task answers it and closes", demo.long_task)
        demo.step("a practice run starts and ends", demo.practice)
        demo.step("no WSL process was started", lambda: no_wsl(starts))
    except Done:
        pass
    except Failed as e:
        if not demo.steps or demo.steps[-1]["ok"]:
            demo.steps.append({"name": "setup", "ok": False, "detail": str(e)})
        for log in sorted(demo.home.glob("*.log")):
            print(f"--- {log.name}\n" + "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]))
    finally:
        wsl = bool(starts.wsl()) if starts else None        # None: nothing was watching
        demo.stop()
        if starts:
            starts.close()
        if keep:
            print(f"kept {demo.base}")
        else:
            shutil.rmtree(demo.base, onexc=writable)
    print(MARK + json.dumps(redacted({
        "ok": all(s["ok"] for s in demo.steps) and len(demo.steps) == steps,
        "wsl": wsl, "app_gui": gui, "steps": demo.steps, "versions": versions(commit), "blockers_fixed": BLOCKERS})))
    return 0


# -- on the Mac -----------------------------------------------------------------------------------

def main() -> int:
    if sys.argv[1:2] == ["--in-vm"]:
        return in_vm(sys.argv[2], "--keep" in sys.argv, Path("app-setup.exe").resolve() if "--app" in sys.argv else None,
                     long_only="--long-task" in sys.argv)
    flags = sys.argv[1:]
    installer = flags.pop(flags.index("--app") + 1) if "--app" in flags else None
    sys.path.insert(0, str(REPO / "scripts"))
    import winvm_run

    written = LONG_REPORT if "--long-task" in flags else REPORT
    written.unlink(missing_ok=True)      # whatever happens, no earlier run's report is left as this one's
    dirty = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--", "src", "scripts", "pyproject.toml",
                            f":!{REPORT.relative_to(REPO)}", f":!{LONG_REPORT.relative_to(REPO)}"],
                           capture_output=True, text=True, check=True).stdout
    if dirty:
        sys.exit("commit these first: the VM gets HEAD, and the report names its commit\n" + dirty)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True,
                            check=True).stdout.strip()
    remote = winvm_run.remote_dir(REPO)
    winvm_run.sync(REPO, remote)
    if installer:
        target = remote.replace("\\", "/") + "/app-setup.exe"
        subprocess.run(["scp", "-F", winvm_run.CONFIG, "-q", installer, f"{winvm_run.HOST}:{target}"], check=True)
    command = (f"cd {remote}; uv sync --quiet --python {winvm_run.PYTHON}; "
               f"if ($LASTEXITCODE) {{ exit 1 }}; $env:PYTHONUTF8 = '1'; "
               f".venv\\Scripts\\python.exe scripts\\windows\\mvp_demo.py --in-vm {commit} {' '.join(flags)}; "
               "exit $LASTEXITCODE")
    report = None
    with subprocess.Popen(["ssh", "-F", winvm_run.CONFIG, winvm_run.HOST, command], stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, encoding="utf-8", errors="replace") as run:
        for line in run.stdout:
            if line.startswith(MARK):
                report = json.loads(line[len(MARK):])
            elif not any(noise in line for noise in winvm_run.NOISE):
                print(line.rstrip(), flush=True)
    if report is None:
        sys.exit(f"the VM sent no report (ssh exited {run.returncode})")
    written.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"ok: {report['ok']}. Wrote {written.relative_to(REPO)}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
