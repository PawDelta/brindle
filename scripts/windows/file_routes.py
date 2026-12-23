"""Call the desktop app's file and attachment routes on a real daemon, on native Windows.

Usage (in the VM's checkout): uv run python scripts/windows/file_routes.py [--keep]
or from the Mac: python3 scripts/winvm_run.py <checkout> -- "uv run python scripts/windows/file_routes.py"

Each of these answered 500 on Windows (os has no O_DIRECTORY) until brindle.safe_dir: GET,
PUT and DELETE /v1/sessions/{root}/file, GET and PUT /v1/workspaces/{id}/file and POST
/v1/agents/{id}/attachments. This makes a temp BRINDLE_HOME, a git repo with a worker's
worktree, and a junction in each (``cmd /c mklink /J``) to a folder outside; writes a
session and its worker straight into brindle's database (no agent is started: nothing is
spent); starts the daemon as the app does; calls each route, expecting 2xx; and reads and
writes through the junction, expecting 400 with the outside folder untouched. Exits 0 only
when every call answered as expected. It stops only the daemon and psmux server it started.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class Run:
    def __init__(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="brindle-files-")).resolve()
        self.home, self.repo, self.wt, self.outside = (self.base / n for n in ("home", "repo", "wt", "outside"))
        self.bin = Path(sys.executable).parent
        self.server = f"files{os.getpid()}"
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith(("BRINDLE_", "TMUX", "PSMUX"))},
                    "BRINDLE_HOME": str(self.home), "BRINDLE_TMUX_SOCKET": self.server, "DO_NOT_TRACK": "1",
                    "BRINDLE_NO_ACTIVE_PING": "1",
                    "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}
        self.daemon: subprocess.Popen | None = None
        self.info: dict = {}
        self.results: list[tuple[str, int, int, str]] = []

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, encoding="utf-8").stdout.strip()

    def junction(self, link: Path) -> None:
        done = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(self.outside)], capture_output=True,
                              encoding="utf-8", errors="replace")
        if done.returncode:
            sys.exit(f"mklink /J failed: {done.stdout}{done.stderr}")

    def setup(self) -> None:
        self.home.mkdir()
        self.outside.mkdir()
        (self.outside / "secret.txt").write_bytes(b"outside\n")
        self.repo.mkdir()
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "config", "user.name", "brindle check")
        self.git(self.repo, "config", "user.email", "check@brindle.invalid")
        (self.repo / "a.txt").write_bytes(b"one\n")
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-qm", "a file")
        self.git(self.repo, "worktree", "add", "-q", "-b", "feat", str(self.wt), "main")
        for checkout in (self.repo, self.wt):
            self.junction(checkout / "linked")
        # The session and its worker as brindle would record them; no agent runs.
        os.environ["BRINDLE_HOME"] = str(self.home)
        os.environ["BRINDLE_NO_ACTIVE_PING"] = "1"
        from brindle import workspaces
        from brindle.db import DB, Agent, Workspace

        db = DB()
        root = workspaces.adopt_root(db, str(self.repo))
        now = time.time()
        db.add_agent(Agent("sup", root.id, "supervisor", "claude", None, "interactive", "idle", "", None, now))
        db.add_workspace(Workspace("w-1", root.repo_root, "feat", "worktree", "feat", "main", str(self.wt),
                                   None, "brindle-files", now))
        db.add_agent(Agent("wk", "w-1", "developer", "claude", "sup", "assign", "idle", "", None, now))
        db.conn.close()

    def start_daemon(self) -> None:
        with open(self.home / "daemon-stderr.log", "wb") as log:
            # As the desktop app starts it (app/src-tauri/src/native_engine.rs).
            self.daemon = subprocess.Popen([str(self.bin / "brindle.exe"), "daemon", "--idle-exit"], env=self.env,
                                           cwd=self.base, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                           stderr=log, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        ends, tick = time.monotonic() + 120, threading.Event()
        while time.monotonic() < ends:
            try:
                self.info = json.loads((self.home / "daemon.json").read_text(encoding="utf-8"))
                if self.ask("GET", "/v1/meta")[0] == 200:
                    return
            except (OSError, ValueError, KeyError):
                pass
            if self.daemon.poll() is not None:
                break
            tick.wait(0.5)
        sys.exit("the daemon didn't answer: " + (self.home / "daemon-stderr.log").read_text(errors="replace")[-2000:])

    def ask(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.info['port']}{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.info['token']}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request) as answer:
                return answer.status, json.load(answer)
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, {"raw": raw.decode(errors="replace")[:500]}

    def call(self, method: str, path: str, body: dict | None, expected: int) -> dict:
        status, answer = self.ask(method, path, body)
        detail = "" if status == expected else json.dumps(answer)[:600]
        self.results.append((f"{method} {path}", status, expected, detail))
        print(("ok   " if status == expected else "FAIL ") + f"{method} {path} -> {status} (expected {expected}) {detail}",
              flush=True)
        return answer

    def calls(self) -> None:
        q = urllib.parse.quote
        got = self.call("GET", "/v1/sessions/sup/file?path=a.txt", None, 200)
        self.call("PUT", "/v1/sessions/sup/file?path=a.txt", {"content": "one\ntwo\n", "base": got.get("base", "")}, 200)
        self.call("PUT", "/v1/sessions/sup/file", {"path": "new/n.txt", "content": "new\n"}, 200)
        made = self.call("GET", f"/v1/sessions/sup/file?path={q('new/n.txt')}", None, 200)
        self.call("DELETE", f"/v1/sessions/sup/file?path={q('new/n.txt')}", {"base": made.get("base", "")}, 200)
        got = self.call("GET", "/v1/workspaces/w-1/file?path=a.txt", None, 200)
        self.call("PUT", "/v1/workspaces/w-1/file", {"path": "a.txt", "content": "one\nthree\n",
                                                     "base": got.get("base", "")}, 200)
        self.call("POST", "/v1/agents/wk/attachments",
                  {"name": "note.png", "data_base64": base64.b64encode(b"png\n").decode()}, 200)
        # Through the mklink /J junction to the folder outside: refused, nothing read or written there.
        self.call("GET", f"/v1/sessions/sup/file?path={q('linked/secret.txt')}", None, 400)
        self.call("PUT", "/v1/sessions/sup/file", {"path": "linked/new.txt", "content": "x\n"}, 400)
        self.call("GET", f"/v1/workspaces/w-1/file?path={q('linked/secret.txt')}", None, 400)
        self.call("PUT", "/v1/workspaces/w-1/file", {"path": "linked/secret.txt", "content": "x\n",
                                                     "base": "0000000"}, 400)
        left = sorted(p.name for p in self.outside.iterdir())
        ok = left == ["secret.txt"] and (self.outside / "secret.txt").read_bytes() == b"outside\n"
        self.results.append(("the folder outside is untouched", int(ok), 1, "" if ok else str(left)))
        print(("ok   " if ok else "FAIL ") + f"the folder outside is untouched: {left}", flush=True)
        on_disk = [(self.repo / "a.txt").read_bytes(), (self.wt / "a.txt").read_bytes()]
        written = on_disk == [b"one\ntwo\n", b"one\nthree\n"]
        self.results.append(("the edits are on disk byte for byte", int(written), 1, "" if written else str(on_disk)))
        print(("ok   " if written else "FAIL ") + f"the edits are on disk byte for byte: {on_disk}", flush=True)

    def stop(self, keep: bool) -> None:
        if self.daemon is not None and self.daemon.poll() is None:
            subprocess.run([str(self.bin / "brindle.exe"), "daemon", "stop"], env=self.env, cwd=self.base,
                           capture_output=True)
        subprocess.run(["psmux", "-L", self.server, "kill-server"], env=self.env, capture_output=True)
        for log in sorted(self.home.glob("*.log")):
            text = log.read_text(encoding="utf-8", errors="replace")
            if "Traceback" in text:
                print(f"--- {log.name}\n" + "\n".join(text.splitlines()[-30:]))
        if keep:
            print(f"kept {self.base}")
            return
        for checkout in (self.repo, self.wt):
            if os.path.lexists(checkout / "linked"):
                os.rmdir(checkout / "linked")     # the junction alone, never what it points at
        shutil.rmtree(self.base, onexc=_writable)


def _writable(remove, path: str, error: Exception) -> None:
    """rmtree's second try: git's object files are read-only, which Windows doesn't delete."""
    try:
        os.chmod(path, 0o700)
        remove(path)
    except OSError:
        print(f"left {path}: {error}")


def main() -> int:
    run = Run()
    try:
        run.setup()
        run.start_daemon()
        run.calls()
    finally:
        run.stop("--keep" in sys.argv[1:])
    return 0 if run.results and all(status == expected for _, status, expected, _ in run.results) else 1


if __name__ == "__main__":
    sys.exit(main())
